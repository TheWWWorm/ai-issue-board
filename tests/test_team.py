import contextlib
import io
import json
import tempfile
import threading
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from issue_lab.boardlib import Board, BoardError, dump_overlay
from issue_lab.cli import main
from issue_lab.server import make_server
from issue_lab.team import Team


class SharedHost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Issue Lab ")
        self.addCleanup(temp.cleanup)
        self.board = Board(Path(temp.name))
        self.item = self.board.add_manual("Review an article")["id"]
        server = make_server(self.board, 0)
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for name in ("editor", "agent"):
            self.call("team/join", {"worker":name})

    def call(self, path, body=None, method=None):
        req = Request(self.url + "/api/" + path, method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type":"application/json","X-Board-Worker":"editor"})
        try:
            with urlopen(req,timeout=15) as res:
                return res.status, json.load(res)
        except HTTPError as err:
            with err:
                return err.code, json.load(err)

    def test_existing_chat_is_migrated_without_losing_messages(self):
        import sqlite3
        path = self.board.root / "old.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE messages (id INTEGER PRIMARY KEY, author TEXT, recipient TEXT, item TEXT,
                    text TEXT, at TEXT, request_id TEXT, UNIQUE(author, request_id));
                INSERT INTO messages VALUES(1, 'alex', '', '', 'Earlier handoff', '2026-01-01', 'old');
            """)
        team = Team(self.board, path)
        self.assertEqual(team.snapshot()["messages"][0]["images"], [])
        self.assertEqual(Team(self.board, path).messages({})[0]["text"], "Earlier handoff")

    def test_worker_activity_is_logged_paged_and_shown_as_current_step(self):
        status, added = self.call("team/activity", {"worker": "agent", "item": self.item,
                                                     "lines": ["Read README.md", "", "Ran npm test: passed"]})
        self.assertEqual((status, added["added"]), (200, 2))
        self.call("team/activity", {"worker": "editor", "text": "Reviewing"})
        status, lines = self.call("team/activity?worker=agent")
        self.assertEqual([line["text"] for line in lines], ["Read README.md", "Ran npm test: passed"])
        self.assertEqual(lines[0]["item"], self.item)
        status, newer = self.call(f"team/activity?worker=agent&after={lines[0]['id']}")
        self.assertEqual([line["text"] for line in newer], ["Ran npm test: passed"])
        doing = {w["name"]: w["doing"] for w in self.call("team")[1]["workers"]}
        self.assertEqual(doing["agent"]["text"], "Ran npm test: passed")
        self.call("team/activity", {"worker": "agent", "lines": ["Run: npm run build", "  ↳ passed in 9 s"]})
        doing = {w["name"]: w["doing"] for w in self.call("team")[1]["workers"]}
        self.assertEqual(doing["agent"]["text"], "Run: npm run build ↳ passed in 9 s")
        self.assertEqual(doing["editor"]["text"], "Reviewing")
        self.assertEqual(self.call("team/activity", {"worker": "agent", "item": "NOPE-1", "text": "x"})[0], 400)
        self.assertEqual(self.call("team/activity", {"worker": "agent", "lines": "not a list"})[0], 400)
        self.assertEqual(self.call("team/activity", {"worker": "agent", "lines": [{"kind": "shout", "text": "x"}]})[0], 400)

    def test_activity_lines_carry_a_kind_and_attached_output(self):
        self.call("team/activity", {"worker": "agent", "lines": [
            {"kind": "tool", "text": "Update(src/a.css)"},
            {"kind": "result", "text": "Updated src/a.css with 1 addition and 1 removal", "body": "- a\n+ b"}]})
        lines = self.call("team/activity?worker=agent")[1]
        self.assertEqual([(l["kind"], l["body"]) for l in lines], [("tool", ""), ("result", "- a\n+ b")])
        doing = {w["name"]: w["doing"] for w in self.call("team")[1]["workers"]}
        self.assertEqual(doing["agent"]["text"], "Update(src/a.css) Updated src/a.css with 1 addition and 1 removal")

    def test_activity_keeps_only_the_latest_lines(self):
        import issue_lab.team as team_module
        with unittest.mock.patch.object(team_module, "ACTIVITY_KEEP", 3):
            self.call("team/activity", {"worker": "agent", "lines": [f"step {n}" for n in range(5)]})
        self.assertEqual([line["text"] for line in self.call("team/activity?worker=agent")[1]], ["step 2", "step 3", "step 4"])

    def test_two_workers_cannot_claim_the_same_issue(self):
        def claim(name):
            return self.call("team/claim", {"worker":name,"item":self.item})
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(claim, ["editor","agent"]))
        self.assertEqual(sorted(code for code, _ in answers), [200,409])
        owner = self.board.item(self.item)["worker"]
        other = "editor" if owner == "agent" else "agent"
        self.assertEqual(self.call("team/release", {"worker":other,"item":self.item})[0],409)
        self.assertEqual(claim(owner)[0],200)
        self.assertEqual(len(self.board.item(self.item)["notes"]),1)
        self.assertEqual(self.call("team/release", {"worker":owner,"item":self.item})[0],200)
        self.assertEqual(claim(other)[0],200)

    def test_claim_limit_counts_bundles_and_serializes_competing_claims(self):
        bundle = self.board.add_bundle("Related articles")["id"]
        bundled = [self.board.add_manual(title, bundle=bundle)["id"] for title in ("Draft", "Proof")]
        extra = [self.board.add_manual(title)["id"] for title in ("One", "Two", "Three")]

        def claim(item):
            return self.call("team/claim", {"worker": "agent", "item": item})[0]

        for item in bundled:
            self.assertEqual(claim(item), 200)
        with ThreadPoolExecutor(3) as pool:
            self.assertEqual(sorted(pool.map(claim, extra)), [200, 200, 409])
        self.assertEqual(claim(bundled[0]), 200)
        self.assertEqual(self.call("items/" + bundled[0], {"bundle": None}, "PATCH")[0], 409)
        self.assertEqual(self.call("bundles/" + bundle, method="DELETE")[0], 409)
        refused = next(item for item in extra if not self.board.item(item)["worker"])
        self.assertEqual(self.call("team/release", {"worker": "agent", "item": bundled[0]})[0], 200)
        self.assertEqual(claim(refused), 409)
        self.assertEqual(self.call("team/release", {"worker": "agent", "item": bundled[1]})[0], 200)
        self.assertEqual(claim(refused), 200)
        self.board.config_path.write_text('{"claim_limit": 4}', encoding="utf-8")
        self.assertEqual(claim(bundled[0]), 200)

    def test_stale_release_checks_activity_and_claim_identity_and_preserves_fixed(self):
        team = Team(self.board)
        claim = {"worker": "agent", "item": self.item}
        self.call("team/claim", claim)
        self.board.set_item(self.item, status="fixed")
        old = "2026-01-01T00:00:00Z"
        with self.board._edit() as overlay:
            decided = overlay["items"][self.item]
            decided.pop("claimed_at")  # Legacy claims keep their age in the original claim note.
            decided["notes"][-1]["at"] = old
        body = {"worker": "editor", "item": self.item, "owner": "agent", "claimed_at": old}

        self.assertEqual(self.call("team/release-stale", body)[0], 409)
        with team.connection() as db:
            db.execute("UPDATE workers SET seen=? WHERE name='agent'", (old,))
        self.assertEqual(self.call("team/release-stale", {**body, "owner": "editor"})[0], 409)
        code, released = self.call("team/release-stale", body)
        self.assertEqual((code, released["worker"], released["status"]), (200, "", "fixed"))
        self.assertEqual(self.board.item(self.item)["notes"][-1]["text"], "Released stale claim")
        self.assertEqual(self.call("team/claim", claim)[0], 200)
        self.assertEqual(self.call("team/release-stale", body)[0], 409)
        self.assertEqual(self.call("team/release", claim)[1]["status"], "fixed")

    def test_message_retry_cursor_recipient_and_restart(self):
        body = {"worker":"editor","recipient":"agent","item":self.item,"text":"Check the latest draft","request_id":"retry-key"}
        first = self.call("team/messages", body)
        self.assertEqual(first, self.call("team/messages",body))
        self.assertEqual(self.call("team/messages",{**body,"text":"Different"})[0],409)
        self.assertEqual(self.call("team/messages?recipient=agent")[1],[first[1]])
        self.assertEqual(self.call("team/messages?after=" + str(first[1]["id"]))[1],[])
        self.assertEqual(Team(Board(self.board.root)).snapshot()["messages"],[first[1]])
        self.assertEqual(self.call("team/messages",{**body,"worker":"unknown"})[0],400)
        self.assertEqual(self.call("team/messages",{**body,"item":"UNKNOWN"})[0],400)

    def test_status_history_and_unmodified_generic_titles(self):
        self.assertTrue(self.item.startswith("TASK-"))
        path = "items/" + self.item
        code, refusal = self.call(path, {"status": "verified"}, "PATCH")
        self.assertEqual(code, 400)
        self.assertIn("package SHA-256", refusal["error"])
        self.assertEqual(self.call(path)[1]["status"], "new")
        self.assertEqual(self.call(path, {"status": "resolved"}, "PATCH")[1]["status"], "fixed")
        for digest in ("a" * 63, "a" * 65):
            self.assertEqual(self.call(path + "/notes", {"text": "Package SHA-256 " + digest})[0], 200)
            self.assertEqual(self.call(path, {"status": "verified"}, "PATCH")[0], 400)
        self.assertEqual(self.call(path + "/notes", {"text": "Passed on package SHA-256 " + "ab" * 32})[0], 200)
        self.assertEqual(self.call(path, {"status": "verified"}, "PATCH")[1]["status"], "verified")
        self.assertTrue(any(e["actor"] == "editor" and e["text"] == "fixed → verified"
                            for e in self.call("activity")[1]))
        self.assertEqual(self.call(path, {"status": "auto"}, "PATCH")[1]["status"], "new")
        self.assertEqual(self.board.overlay()["activity"][0]["item"],self.item)

    def test_project_can_explicitly_allow_verification_without_a_package(self):
        self.board.config_path.write_text('{"require_package_digest": false}', encoding="utf-8")
        code, issue = self.call("items/" + self.item, {"status": "verified"}, "PATCH")
        self.assertEqual(code, 200)
        self.assertEqual(issue["status"], "verified")

    def test_project_isolation_and_legacy_roundtrip(self):
        root = self.board.root / "Separate engine"
        folder = root / "tools/issue_board"
        folder.mkdir(parents=True)
        (folder/"sources.json").write_text("{}",encoding="utf-8")
        other = Board(root)
        entry = other.add_manual("Legacy task")
        self.assertEqual(entry["id"],"CL-1")
        with self.assertRaisesRegex(BoardError,"SHA-256"):
            other.set_item(entry["id"],status="verified")
        self.assertEqual(other.data.read_text(encoding="utf-8"), dump_overlay(other.overlay()))
        self.assertEqual(Team(other).snapshot(), {"workers":[],"messages":[]})
        self.assertNotIn(entry["id"],self.board.items())

    def test_staging_keeps_the_original_independent(self):
        from issue_lab.staging import stage
        self.call("team/messages", {"worker":"editor","text":"Ready to review"})
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "trial"
            stage(self.board, target)
            other = Board(target)
            self.assertEqual(Team(other).snapshot()["messages"][0]["text"], "Ready to review")
            other.set_item(self.item, area="Trial only")
            self.assertEqual(self.board.item(self.item)["area"], "")
            with self.assertRaises(BoardError):
                stage(self.board, target)

    def test_deletion_does_not_recycle_a_discussed_issue_id(self):
        self.board.delete_item(self.item)
        self.assertNotEqual(self.board.add_manual("A different case")["id"],self.item)

    def test_agent_cli_uses_host(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = main(["team","--url",self.url,"--worker","agent","send","Finished editing","--to","editor"])
        self.assertEqual(code,0)
        self.assertEqual(json.loads(stream.getvalue())["recipient"],"editor")

    def test_agent_sends_picture_to_either_room_and_adds_image_note(self):
        shot = self.board.root / "screen capture.png"
        shot.write_bytes(b"\x89PNG\r\n\x1a\ncli-shot")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["note", self.item, "--image", str(shot)], board=self.board), 0)
        stored = self.board.item(self.item)["notes"][0]["images"][0]
        for scope in ([], ["--workspace"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["team", "--url", self.url, "--worker", "agent", *scope, "send", "--image", str(shot)])
            self.assertEqual(code, 0)
            prefix = self.call("workspace")[1]["current"] + "/" if scope else ""
            self.assertEqual(json.loads(out.getvalue())["images"], [prefix + stored])

    def test_invalid_create_never_leaves_a_partial_issue(self):
        self.assertEqual(self.call("items",{"title":"Invalid","bundle":"missing"})[0],400)
        self.assertEqual(list(self.board.items()),[self.item])
