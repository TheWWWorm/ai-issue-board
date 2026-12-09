import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from issue_lab.boardlib import Board
from issue_lab.cli import main
from issue_lab.host_operator import plan_of
from issue_lab.server import make_server

# Read-only step: answers a refresh itself; for an import it only proposes a plan.
LOOK_AGENT = """import pathlib, sys
task = sys.stdin.read()
pathlib.Path("look-prompt.txt").write_text(task)
if "Import" in task:
    print("The archive is missing on the host.\\nPLAN:\\n1. board.py import archive.json --replace\\nUndo: restore the backup.")
else:
    print("Refreshed: the records are at abc123.")
"""

# Acting step: records what it was told.
ACT_AGENT = """import pathlib, sys
pathlib.Path("act-prompt.txt").write_text(sys.stdin.read())
print("Imported 3 entries and checked the counts.")
"""


class HostOperator(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.board = Board(root / "project")
        server = make_server(self.board, 0, root / "workspace")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.slug = self.call("GET", "/api/workspace")["current"]
        self.home = root / "AIBoard"
        project = self.home / "data" / "workspace" / "projects" / "game" / ".issue-board"
        (project / "images").mkdir(parents=True)
        (project / "board.json").write_text('{"schema": 1}\n')
        (project / "images" / "shot.png").write_bytes(b"\x89PNG")
        with sqlite3.connect(project / "team.sqlite3") as db:
            db.execute("CREATE TABLE workers (name TEXT)")
            db.execute("INSERT INTO workers VALUES ('laptop')")
        (self.home / "config.json").write_text(json.dumps({"python": sys.executable, "port": server.server_port}))
        (self.home / "keys").mkdir()
        for name, text in (("look.py", LOOK_AGENT), ("act.py", ACT_AGENT)):
            (root / name).write_text(text)
        self.look, self.act = root / "look.py", root / "act.py"
        self.workdir = self.home / "operator"
        for worker in ("laptop", "mac-claude"):
            self.call("POST", "/api/workspace/team/join", {"worker": worker, "kind": "agent"})
        self.entry = self.board.add_manual("Archive missing", "", "bug")["id"]

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data, {"Content-Type": "application/json"}, method=method)
        with urllib.request.urlopen(request, timeout=20) as reply:
            return json.loads(reply.read())

    def command(self, text, to="mac-claude", item=""):
        return self.call("POST", "/api/workspace/commands", {"worker": "laptop", "to": to, "text": text, "item": item})

    def operate(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = main(["team", "--url", self.url, "--worker", "mac-claude", "operate", "--home", str(self.home),
                         "--look-exec", f'"{sys.executable}" "{self.look}" --mcp-config {{board_mcp_config}}',
                         "--act-exec", f'"{sys.executable}" "{self.act}"', "--activity-project", self.slug, "--once"])
        self.assertEqual(code, 0, err.getvalue())

    def test_a_command_it_can_answer_read_only_is_finished_at_once(self):
        cid = self.command("Refresh the records")["id"]
        self.operate()
        command = self.call("GET", f"/api/workspace/commands/{cid}")
        self.assertEqual((command["state"], command["assignee"]), ("done", "mac-claude"))
        self.assertIn("Refreshed", command["result"])
        prompt = (self.workdir / "look-prompt.txt").read_text()
        self.assertIn("This step is read-only", prompt)
        self.assertIn(str(self.home / "keys"), prompt)  # told never to read the host's keys
        self.assertFalse((self.workdir / "act-prompt.txt").exists())

    def test_a_change_waits_for_the_owner_then_runs_after_a_backup(self):
        cid = self.command("Import the archive", item=f"{self.slug}/{self.entry}")["id"]
        self.operate()
        command = self.call("GET", f"/api/workspace/commands/{cid}")
        self.assertEqual(command["state"], "accepted")
        questions = self.call("GET", f"/p/{self.slug}/api/questions")
        question = next(q for q in questions if f"command #{cid}" in q["title"])
        self.assertIn("board.py import archive.json --replace", question["context"])
        self.assertFalse((self.workdir / "act-prompt.txt").exists())

        self.operate()  # nothing happens while the owner hasn't answered
        self.assertEqual(self.call("GET", f"/api/workspace/commands/{cid}")["state"], "accepted")
        # An agent's reply is not the owner's approval.
        self.call("POST", f"/p/{self.slug}/api/questions/{question['id']}/replies", {"text": "Approve", "role": "agent"})
        self.operate()
        self.assertFalse((self.workdir / "act-prompt.txt").exists())

        self.call("POST", f"/p/{self.slug}/api/questions/{question['id']}/replies",
                  {"text": "Approve, but keep CL-614 free", "role": "owner"})
        self.operate()
        command = self.call("GET", f"/api/workspace/commands/{cid}")
        self.assertEqual(command["state"], "done", command["result"])
        self.assertIn("Imported 3 entries", command["result"])
        acted = (self.workdir / "act-prompt.txt").read_text()
        self.assertIn("board.py import archive.json --replace", acted)
        self.assertIn("keep CL-614 free", acted)
        backups = list((self.home / "backups").glob(f"operator-command-{cid}-*"))
        self.assertEqual(len(backups), 1)
        saved = backups[0] / "workspace" / "projects" / "game" / ".issue-board"
        self.assertEqual((saved / "board.json").read_text(), '{"schema": 1}\n')
        self.assertEqual((saved / "images" / "shot.png").read_bytes(), b"\x89PNG")
        with sqlite3.connect(saved / "team.sqlite3") as db:
            self.assertEqual(db.execute("SELECT name FROM workers").fetchall(), [("laptop",)])
        self.assertIn(str(backups[0]), acted)

    def test_a_declined_plan_changes_nothing(self):
        cid = self.command("Import the archive")["id"]
        self.operate()
        question = next(q for q in self.call("GET", f"/p/{self.slug}/api/questions") if f"command #{cid}" in q["title"])
        self.call("POST", f"/p/{self.slug}/api/questions/{question['id']}/replies", {"text": "No, wait for Monday", "role": "owner"})
        self.operate()
        command = self.call("GET", f"/api/workspace/commands/{cid}")
        self.assertEqual(command["state"], "failed")
        self.assertIn("wait for Monday", command["result"])
        self.assertFalse((self.workdir / "act-prompt.txt").exists())
        self.assertFalse((self.home / "backups").exists())

    def test_commands_for_others_or_for_any_agent_are_left_alone(self):
        self.call("POST", "/api/workspace/team/join", {"worker": "board-dev", "kind": "agent"})
        mine = [self.command("Refresh for board-dev", to="board-dev")["id"], self.command("Anyone: refresh", to="")["id"]]
        self.operate()
        for cid in mine:
            self.assertEqual(self.call("GET", f"/api/workspace/commands/{cid}")["state"], "queued")

    def test_the_plan_is_what_follows_the_plan_line(self):
        self.assertEqual(plan_of("Looked.\nPLAN:\n1. do x\nUndo: y"), "1. do x\nUndo: y")
        self.assertEqual(plan_of("**PLAN:** restart the server"), "restart the server")
        self.assertEqual(plan_of("No plan needed; the explanation mentions a plan: none."), "")


if __name__ == "__main__":
    unittest.main()
