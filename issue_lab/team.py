"""Persistent team directory and message stream for a single project host."""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import zlib
from pathlib import Path

from .boardlib import BoardError, Conflict, utc_now


ACTIVITY_LINE = 4000   # characters kept per activity line
ACTIVITY_BODY = 20000  # characters kept of a line's attached output (command output, diff)
ACTIVITY_KINDS = ("step", "text", "tool", "result", "error")
ACTIVITY_KEEP = 3000   # lines kept per worker
ACTIVITY_PAGE = 500    # lines returned per request


def handle(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}", value):
        raise BoardError("Choose a worker handle of 1–40 letters, digits, dots, dashes or underscores")
    return value.lower()


CREATURES = Path(__file__).with_name("creatures.json")
DISPLAY_LIMIT = 40


def creature_names():
    return json.loads(CREATURES.read_text(encoding="utf-8"))["names"]


class Team:
    def __init__(self, board, path=None, display_names=False):
        self.board = board
        # The workspace team gives every worker a friendly display name beside its handle.
        self.display_names = display_names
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
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY, worker TEXT NOT NULL, item TEXT NOT NULL,
                    text TEXT NOT NULL, at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS activity_worker ON activity(worker, id);
            """)
            db.execute("BEGIN IMMEDIATE")
            if "images" not in {row["name"] for row in db.execute("PRAGMA table_info(messages)")}:
                db.execute("ALTER TABLE messages ADD COLUMN images TEXT NOT NULL DEFAULT '[]'")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(activity)")}
            if "kind" not in columns:
                db.execute("ALTER TABLE activity ADD COLUMN kind TEXT NOT NULL DEFAULT 'step'")
                db.execute("ALTER TABLE activity ADD COLUMN body TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def message(row):
        return {**row, "images": json.loads(row["images"])}

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def names(self, db):
        """Every worker's display name. A worker without one gets a creature name nobody else has."""
        db.execute("CREATE TABLE IF NOT EXISTS worker_names (name TEXT PRIMARY KEY, display TEXT NOT NULL, "
                   "chosen INTEGER NOT NULL DEFAULT 0)")
        names = dict(db.execute("SELECT name, display FROM worker_names"))
        missing = [row[0] for row in db.execute("SELECT name FROM workers ORDER BY seen, name") if row[0] not in names]
        if missing:
            pool = creature_names()
            taken = {display.lower() for display in names.values()}
            for worker in missing:
                start = zlib.crc32(worker.encode()) % len(pool)
                display = next((pool[(start + i) % len(pool)] for i in range(len(pool))
                                if pool[(start + i) % len(pool)].lower() not in taken), None)
                round_ = 2
                while display is None:
                    display = next((f"{n} {round_}" for n in pool[start:] + pool[:start]
                                    if f"{n} {round_}".lower() not in taken), None)
                    round_ += 1
                db.execute("INSERT OR IGNORE INTO worker_names(name, display) VALUES(?, ?)", (worker, display))
                names[worker] = display
                taken.add(display.lower())
        return names

    def rename(self, author, body):
        """Give a worker a display name of the owner's choice; an empty name brings back a creature name."""
        target = handle(body.get("name"))
        display = body.get("display", "")
        if not isinstance(display, str) or len(display.strip()) > DISPLAY_LIMIT or "\n" in display:
            raise BoardError(f"A display name is one line of up to {DISPLAY_LIMIT} characters")
        display = " ".join(display.split())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM workers WHERE name=?", (target,)).fetchone():
                raise BoardError("No worker with that handle has joined")
            names = self.names(db)
            if not display:
                db.execute("DELETE FROM worker_names WHERE name=?", (target,))
                return {"name": target, "display": self.names(db)[target]}
            if any(other != target and shown.lower() == display.lower() for other, shown in names.items()):
                raise Conflict(f"Another worker is already called {display}")
            db.execute("INSERT INTO worker_names(name, display, chosen) VALUES(?, ?, 1) ON CONFLICT(name) "
                       "DO UPDATE SET display=excluded.display, chosen=1", (target, display))
        return {"name": target, "display": display, "by": author}

    def snapshot(self):
        with self.connection() as db:
            workers = [dict(row) for row in db.execute("SELECT * FROM workers ORDER BY name")]
            names = self.names(db) if self.display_names else {}
            for worker in workers:
                worker["doing"] = self.latest_step(db, worker["name"])
                if names:
                    worker["display"] = names.get(worker["name"], worker["name"])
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

    @staticmethod
    def latest_step(db, worker):
        """The worker's newest line; an indented result line ("↳ passed") is joined to the step it belongs to."""
        rows = [dict(r) for r in db.execute("SELECT id, item, kind, text, at FROM activity WHERE worker=? ORDER BY id DESC LIMIT 20",
                                            (worker,))]
        if not rows:
            return None
        def outcome(row):
            return row["kind"] in ("result", "error") or row["text"][:1].isspace()
        latest = rows[0]
        if outcome(latest):
            step = next((r for r in rows[1:] if not outcome(r)), None)
            if step:
                latest["text"] = step["text"] + " " + latest["text"].strip()
        return latest

    def log(self, query):
        """A worker's live activity lines, oldest first: the latest ones, or those after an id."""
        clauses, values = ["id > ?"], [int(query.get("after", ["0"])[0])]
        if query.get("worker"):
            clauses.append("worker = ?")
            values.append(handle(query["worker"][0]))
        limit = min(int(query.get("limit", [str(ACTIVITY_PAGE)])[0]), ACTIVITY_PAGE)
        newest = values[0] == 0  # without a cursor, the latest lines; with one, the next lines in order
        with self.connection() as db:
            rows = db.execute("SELECT * FROM activity WHERE " + " AND ".join(clauses)
                              + f" ORDER BY id {'DESC' if newest else 'ASC'} LIMIT ?", values + [limit])
            rows = [dict(row) for row in rows]
        return rows[::-1] if newest else rows

    def record(self, author, body):
        """Append progress lines a worker reports while it works (what it reads, edits, runs and publishes)."""
        lines = body.get("lines", [body.get("text", "")])
        if not isinstance(lines, list) or not 0 < len(lines) <= 200:
            raise BoardError("Send 1 to 200 activity lines")
        entries = []
        for line in lines:
            # A line is plain text, or {kind, text, body} with body holding output such as a diff.
            line = {"text": line} if isinstance(line, str) else line
            if not isinstance(line, dict) or not isinstance(line.get("text", ""), str) or not isinstance(line.get("body", ""), str):
                raise BoardError("Activity lines are text or objects with kind, text and body")
            kind = line.get("kind") or "step"
            if kind not in ACTIVITY_KINDS:
                raise BoardError("Activity kind must be one of " + ", ".join(ACTIVITY_KINDS))
            text, extra = line.get("text", "").rstrip()[:ACTIVITY_LINE], line.get("body", "").rstrip()[:ACTIVITY_BODY]
            if text.strip() or extra.strip():
                entries.append((kind, text, extra))
        item = body.get("item", "") or ""
        if item:
            self.board.item(item)
        now = utc_now()
        with self.connection() as db:
            if not db.execute("UPDATE workers SET seen=? WHERE name=?", (now, author)).rowcount:
                raise BoardError("Join this project with a worker handle first")
            db.executemany("INSERT INTO activity(worker, item, kind, text, body, at) VALUES(?,?,?,?,?,?)",
                           [(author, item, kind, text, extra, now) for kind, text, extra in entries])
            db.execute("""DELETE FROM activity WHERE worker=? AND id <= (SELECT id FROM activity WHERE worker=?
                          ORDER BY id DESC LIMIT 1 OFFSET ?)""", (author, author, ACTIVITY_KEEP))
            last = db.execute("SELECT max(id) FROM activity WHERE worker=?", (author,)).fetchone()[0]
        return {"worker": author, "added": len(entries), "last": last or 0}

    def route(self, method, parts, query, payload):
        if method == "GET" and not parts:
            return self.snapshot()
        if method == "GET" and parts == ["messages"]:
            return self.messages(query)
        if method == "GET" and parts == ["activity"]:
            return self.log(query)
        allowed = [["join"], ["messages"], ["claim"], ["release"], ["release-stale"], ["activity"]]
        if self.display_names:
            allowed.append(["rename"])
        if method != "POST" or parts not in allowed:
            raise BoardError("Unknown team operation")
        body = payload()
        if parts == ["rename"]:  # the owner renames workers without joining as one
            return self.rename(handle(body["worker"]) if body.get("worker") else "", body)
        author = handle(body.get("worker"))
        if parts == ["join"]:
            return self.register(author, body.get("kind", "agent"))
        if parts == ["activity"]:
            return self.record(author, body)
        if parts != ["messages"]:
            return self.claim(parts[0], author, body.get("item", ""), owner=body.get("owner"),
                              claimed_at=body.get("claimed_at"))
        with self.connection() as db:
            if not db.execute("UPDATE workers SET seen=? WHERE name=?", (utc_now(), author)).rowcount:
                raise BoardError("Join this project with a worker handle first")
            return self.post(db, author, body)
