"""Persistent team directory and message stream for a single project host."""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3

from .boardlib import BoardError, Conflict, utc_now


def handle(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}", value):
        raise BoardError("Choose a worker handle of 1–40 letters, digits, dots, dashes or underscores")
    return value.lower()


class Team:
    def __init__(self, board, path=None):
        self.board = board
        self.path = path or board.data.parent / "team.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS workers (
                    name TEXT PRIMARY KEY, kind TEXT NOT NULL, seen TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, author TEXT NOT NULL, recipient TEXT NOT NULL,
                    item TEXT NOT NULL, text TEXT NOT NULL, at TEXT NOT NULL,
                    request_id TEXT, UNIQUE(author, request_id)
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            if "images" not in {row["name"] for row in db.execute("PRAGMA table_info(messages)")}:
                db.execute("ALTER TABLE messages ADD COLUMN images TEXT NOT NULL DEFAULT '[]'")

    @staticmethod
    def message(row):
        return {**row, "images": json.loads(row["images"])}

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def snapshot(self):
        with self.connection() as db:
            workers = [dict(row) for row in db.execute("SELECT * FROM workers ORDER BY name")]
            recent = [self.message(row) for row in db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 100")]
        return {"workers": workers, "messages": recent[::-1]}

    def activity(self, *, full=False):
        overlay = self.board.overlay()
        events = list(overlay.get("activity", []))
        for key, fields in overlay["items"].items():
            for note in fields.get("notes", []):
                events.append({"at": note["at"], "actor": note["by"], "text": note["text"], "item": key})
        for item in overlay["manual"]:
            events.append({"at": item["created"], "actor": "board", "text": "Opened " + item["title"], "item": item["id"]})
        for q in self.board.questions():
            events.append({"at": q["asked_at"], "actor": q["asked_by"], "text": q["id"] + " · " + q["title"], "item": ""})
            for reply in q["replies"]:
                events.append({"at": reply["at"], "actor": reply["by"], "text": q["id"] + " · " + reply["text"], "item": ""})
        if full:
            with self.connection() as db:
                messages = list(db.execute("SELECT at, author, text, item FROM messages ORDER BY id"))
        else:
            messages = self.snapshot()["messages"]
        for m in messages:
            events.append({"at": m["at"], "actor": m["author"], "text": m["text"], "item": m["item"]})
        ordered = sorted(reversed(events), key=lambda e: e["at"], reverse=True)
        return ordered if full else ordered[:200]

    def register(self, author, kind):
        if kind not in ("human", "agent"):
            raise BoardError("Worker kind must be human or agent")
        with self.connection() as db:
            db.execute("""INSERT INTO workers VALUES(?, ?, ?) ON CONFLICT(name)
                          DO UPDATE SET kind=excluded.kind, seen=excluded.seen""", (author, kind, utc_now()))
        return {"name": author, "kind": kind}

    def touch(self, author):
        with self.connection() as db:
            return db.execute("UPDATE workers SET seen=? WHERE name=?", (utc_now(), author)).rowcount

    def last_activity(self, author):
        with self.connection() as db:
            row = db.execute("SELECT seen FROM workers WHERE name=?", (author,)).fetchone()
        return row["seen"] if row else ""

    def claim(self, action, author, item, *, owner=None, claimed_at=None):
        if not self.touch(author):
            raise BoardError("Join this project with a worker handle first")
        stale = (handle(owner), claimed_at, self.last_activity) if action == "release-stale" else None
        return self.board.assign(item, author, release=action != "claim", stale=stale)

    def messages(self, query):
        after = int(query.get("after", ["0"])[0])
        clauses, values = ["id > ?"], [after]
        before = int(query.get("before", ["0"])[0])
        if before:
            clauses.append("id < ?")
            values.append(before)
        for key in ("recipient", "item"):
            if query.get(key):
                clauses.append(key + " = ?")
                values.append(query[key][0])
        with self.connection() as db:
            order = "DESC" if before else "ASC"
            rows = db.execute("SELECT * FROM messages WHERE " + " AND ".join(clauses) + f" ORDER BY id {order} LIMIT 200", values)
            messages = [self.message(row) for row in rows]
            return messages[::-1] if before else messages

    def post(self, db, author, body):
        text = body.get("text", "")
        images = self.board.validate_images(body.get("images", []))
        if not isinstance(text, str) or len(text.strip()) > 10000 or (not text.strip() and not images):
            raise BoardError("A message needs text or a picture, with up to 10,000 characters")
        text = text.strip()
        recipient = handle(body["recipient"]) if body.get("recipient") else ""
        item = body.get("item", "")
        if item:
            self.board.item(item)
        if recipient and not db.execute("SELECT 1 FROM workers WHERE name=?", (recipient,)).fetchone():
            raise BoardError("Recipient has not joined this project")
        key = body.get("request_id") or None
        if key is not None and (not isinstance(key, str) or len(key) > 100):
            raise BoardError("Invalid message request_id")
        db.execute("""INSERT INTO messages(author, recipient, item, text, at, request_id, images) VALUES(?,?,?,?,?,?,?)
                      ON CONFLICT(author, request_id) DO NOTHING""", (author, recipient, item, text, utc_now(), key, json.dumps(images)))
        if key:
            row = db.execute("SELECT * FROM messages WHERE author=? AND request_id=?", (author, key)).fetchone()
            if (row["recipient"], row["item"], row["text"], json.loads(row["images"])) != (recipient, item, text, images):
                raise Conflict("request_id already belongs to a different message")
        else:
            row = db.execute("SELECT * FROM messages WHERE id=last_insert_rowid()").fetchone()
        return self.message(row)

    def route(self, method, parts, query, payload):
        if method == "GET" and not parts:
            return self.snapshot()
        if method == "GET" and parts == ["messages"]:
            return self.messages(query)
        if method != "POST" or parts not in (["join"], ["messages"], ["claim"], ["release"], ["release-stale"]):
            raise BoardError("Unknown team operation")
        body = payload()
        author = handle(body.get("worker"))
        if parts == ["join"]:
            return self.register(author, body.get("kind", "agent"))
        if parts != ["messages"]:
            return self.claim(parts[0], author, body.get("item", ""), owner=body.get("owner"),
                              claimed_at=body.get("claimed_at"))
        with self.connection() as db:
            if not db.execute("UPDATE workers SET seen=? WHERE name=?", (utc_now(), author)).rowcount:
                raise BoardError("Join this project with a worker handle first")
            return self.post(db, author, body)
