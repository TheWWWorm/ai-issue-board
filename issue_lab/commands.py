"""Workspace command queue: one worker asks another (or any agent) to do something.

A command moves queued -> accepted -> done | failed, or queued/accepted -> cancelled.
The target accepts it, may post progress, and finishes it with a result. Every
transition is stored in the workspace database and announced in workspace chat,
so people following the board see the same hand-offs the agents do.
"""
from __future__ import annotations

import threading
import time

from .boardlib import BoardError, Conflict, utc_now
from .team import handle

STATES = ("queued", "accepted", "done", "failed", "cancelled")
OPEN = ("queued", "accepted")
MAX_TEXT = 20000
MAX_RESULT = 60000
MAX_WAIT = 55


class Commands:
    def __init__(self, workspace):
        self.workspace = workspace
        self.chat = workspace.chat
        self.changed = threading.Condition()
        with self.chat.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS commands (
                    id INTEGER PRIMARY KEY, author TEXT NOT NULL, target TEXT NOT NULL,
                    text TEXT NOT NULL, item TEXT NOT NULL, state TEXT NOT NULL,
                    assignee TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
                    created TEXT NOT NULL, updated TEXT NOT NULL, request_id TEXT,
                    UNIQUE(author, request_id)
                );
                CREATE TABLE IF NOT EXISTS command_events (
                    id INTEGER PRIMARY KEY, command INTEGER NOT NULL, worker TEXT NOT NULL,
                    kind TEXT NOT NULL, text TEXT NOT NULL, at TEXT NOT NULL
                );
            """)

    # -- reading -------------------------------------------------------------
    @staticmethod
    def shape(row, events=None):
        command = dict(row)
        if events is not None:
            command["events"] = [dict(e) for e in events]
        return command

    def get(self, ident, db=None):
        if db is None:
            with self.chat.connection() as db:
                return self.get(ident, db)
        row = db.execute("SELECT * FROM commands WHERE id=?", (int(ident),)).fetchone()
        if not row:
            raise LookupError("no such command")
        events = db.execute("SELECT * FROM command_events WHERE command=? ORDER BY id", (row["id"],))
        return self.shape(row, events)

    def list(self, query):
        clauses, values = ["id > ?"], [int(query.get("after", ["0"])[0] or 0)]
        target = query.get("to", [""])[0]
        if target:
            # A worker's inbox includes commands any agent may take.
            clauses.append("(target = ? OR target = '')")
            values.append(handle(target))
        if query.get("from", [""])[0]:
            clauses.append("author = ?")
            values.append(handle(query["from"][0]))
        states = [s for s in query.get("state", [""])[0].split(",") if s]
        if states:
            if any(s not in STATES for s in states):
                raise BoardError("state must be one of " + ", ".join(STATES))
            clauses.append("state IN (%s)" % ",".join("?" * len(states)))
            values += states
        with self.chat.connection() as db:
            rows = db.execute("SELECT * FROM commands WHERE " + " AND ".join(clauses) + " ORDER BY id LIMIT 200", values)
            return [self.shape(row) for row in rows]

    def newest(self):
        """The highest command id so far, 0 without any."""
        with self.chat.connection() as db:
            return db.execute("SELECT coalesce(max(id), 0) FROM commands").fetchone()[0]

    def wait(self, query):
        """Long poll: return as soon as the inbox query has something, or [] after the timeout."""
        timeout = min(max(float(query.get("timeout", ["25"])[0]), 0), MAX_WAIT)
        deadline = time.monotonic() + timeout
        query = {**query, "state": query.get("state", ["queued"])}
        while True:
            with self.changed:
                found = self.list(query)
                left = deadline - time.monotonic()
                if found or left <= 0:
                    return found
                self.changed.wait(min(left, 5))

    # -- writing -------------------------------------------------------------
    def member(self, db, worker):
        if not db.execute("UPDATE workers SET seen=? WHERE name=?", (utc_now(), worker)).rowcount:
            raise BoardError("Join the workspace with a worker handle first")

    def event(self, db, command, worker, kind, text=""):
        db.execute("INSERT INTO command_events(command, worker, kind, text, at) VALUES(?,?,?,?,?)",
                   (command, worker, kind, text, utc_now()))

    def announce(self, db, author, command, text, recipient=""):
        """Mirror the hand-off into workspace chat; retry-safe through the request id."""
        self.chat.post(db, author, {"text": text[:10000], "recipient": recipient,
                                    "request_id": f"command-{command['id']}-{command['state']}"})

    def notify(self):
        with self.changed:
            self.changed.notify_all()

    def create(self, body):
        author = handle(body.get("worker"))
        target = handle(body["to"]) if body.get("to") else ""
        text = body.get("text", "")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            raise BoardError(f"A command needs text of up to {MAX_TEXT:,} characters")
        text = text.strip()
        item = body.get("item", "") or ""
        if item:
            self.workspace.item(item)
        key = body.get("request_id") or None
        if key is not None and (not isinstance(key, str) or len(key) > 100):
            raise BoardError("Invalid command request_id")
        with self.chat.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.member(db, author)
            if target and not db.execute("SELECT 1 FROM workers WHERE name=?", (target,)).fetchone():
                raise BoardError("Target has not joined the workspace")
            if key:
                row = db.execute("SELECT * FROM commands WHERE author=? AND request_id=?", (author, key)).fetchone()
                if row:
                    if (row["target"], row["text"], row["item"]) != (target, text, item):
                        raise Conflict("request_id already belongs to a different command")
                    return self.get(row["id"], db)
            now = utc_now()
            cursor = db.execute("""INSERT INTO commands(author, target, text, item, state, created, updated, request_id)
                                   VALUES(?,?,?,?,?,?,?,?)""", (author, target, text, item, "queued", now, now, key))
            command = self.get(cursor.lastrowid, db)
            self.event(db, command["id"], author, "queued")
            who = "@" + target if target else "any agent"
            self.announce(db, author, command, f"Command #{command['id']} for {who}: {text}", target)
        self.notify()
        return self.get(command["id"])

    def transition(self, ident, body, action):
        worker = handle(body.get("worker"))
        note = body.get("text", body.get("result", "")) or ""
        if not isinstance(note, str) or len(note) > MAX_RESULT:
            raise BoardError(f"Text is limited to {MAX_RESULT:,} characters")
        with self.chat.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.member(db, worker)
            command = self.get(ident, db)
            state = command["state"]
            if action == "accept":
                if command["target"] and command["target"] != worker:
                    raise Conflict(f"Command #{command['id']} is addressed to {command['target']}")
                if state == "accepted" and command["assignee"] == worker:
                    return command
                if state != "queued":
                    raise Conflict(f"Command #{command['id']} is {state}" + (f" by {command['assignee']}" if command["assignee"] else ""))
                db.execute("UPDATE commands SET state='accepted', assignee=?, updated=? WHERE id=?", (worker, utc_now(), command["id"]))
                self.event(db, command["id"], worker, "accepted", note)
            elif action == "progress":
                if state != "accepted" or command["assignee"] != worker:
                    raise Conflict("Only the worker who accepted an open command can report progress")
                if not note.strip():
                    raise BoardError("Progress needs text")
                db.execute("UPDATE commands SET updated=? WHERE id=?", (utc_now(), command["id"]))
                self.event(db, command["id"], worker, "progress", note.strip())
            elif action == "finish":
                done = "done" if body.get("ok", True) else "failed"
                if state == done and command["assignee"] == worker and command["result"] == note:
                    return command
                if state != "accepted" or command["assignee"] != worker:
                    raise Conflict("Accept the command before finishing it")
                db.execute("UPDATE commands SET state=?, result=?, updated=? WHERE id=?", (done, note, utc_now(), command["id"]))
                self.event(db, command["id"], worker, done, note[:2000])
            elif action == "cancel":
                if state == "cancelled":
                    return command
                if worker != command["author"]:
                    raise Conflict("Only the author can cancel a command")
                if state not in OPEN:
                    raise Conflict(f"Command #{command['id']} is already {state}")
                db.execute("UPDATE commands SET state='cancelled', updated=? WHERE id=?", (utc_now(), command["id"]))
                self.event(db, command["id"], worker, "cancelled", note)
            else:
                raise BoardError("Unknown command operation")
            command = self.get(command["id"], db)
            if action in ("finish", "cancel"):
                summary = note.strip().splitlines()[-1][:300] if note.strip() else ""
                self.announce(db, worker, command, f"Command #{command['id']} {command['state']}" + (f": {summary}" if summary else ""),
                              command["author"] if action == "finish" else command["assignee"])
            elif action == "accept":
                self.announce(db, worker, command, f"Command #{command['id']} accepted by {worker}")
        self.notify()
        return self.get(command["id"])

    def route(self, method, parts, query, payload):
        if method == "GET" and not parts:
            return self.list(query)
        if method == "GET" and parts == ["wait"]:
            return self.wait(query)
        if method == "POST" and not parts:
            return self.create(payload())
        if method == "GET" and len(parts) == 1:
            return self.get(parts[0])
        if method == "POST" and len(parts) == 2 and parts[1] in ("accept", "progress", "finish", "cancel"):
            return self.transition(parts[0], payload(), parts[1])
        raise BoardError("Unknown command operation")
