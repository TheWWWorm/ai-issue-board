import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from issue_lab.boardlib import Board
from issue_lab.server import make_server
from issue_lab.workspace import Workspace


class WorkspaceHost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.board = Board(path / "Cursed Lands")
        self.board.add_manual("First campaign issue")
        self.folder = path / "workspace"
        server = make_server(self.board, 0, self.folder)
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.call("/api/workspace/projects", {"name":"Demiurges","prefix":"TASK"})
        self.call("/p/demiurges/api/items", {"title":"First Demiurges issue"})

    def call(self,path,body=None,method=None):
        req = Request(self.url + path,data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type":"application/json"}, method=method)
        try:
            with urlopen(req,timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def test_packaged_checks_over_http_and_remote_cli(self):
        project_url = self.url + "/p/demiurges"
        items = "/p/demiurges/api/items"
        issue = items + "/TASK-1"
        evidence = "tools/tests/test_example.py"
        self.assertEqual(self.call(issue + "/links", {"url": evidence})[0], 200)
        self.assertEqual(self.call(issue, {"status": "tested"}, "PATCH")[0], 200)
        status, candidates = self.call(items + "?status=tested")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in candidates], ["TASK-1"])
        self.assertEqual(candidates[0]["links"][0]["url"], evidence)
        self.assertEqual(self.call(items + "?status=bogus")[0], 400)
        self.assertEqual(self.call(issue, {"status": "verified"}, "PATCH")[0], 400)
        self.assertEqual(self.call(issue)[1]["status"], "tested")

        def cli(*args):
            return subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] / "board.py"), "--url", project_url, *args],
                env={**os.environ, "BOARD_AUTHOR": "packaged_checks", "BOARD_TOKEN": "", "BOARD_TOKEN_FILE": ""},
                cwd=self.folder, capture_output=True, text=True, timeout=10,
            )

        listed = cli("list", "--status", "tested", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual([item["id"] for item in json.loads(listed.stdout)], ["TASK-1"])
        shown = cli("show", "TASK-1", "--json")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["links"][0]["url"], evidence)
        note = "Passed on package SHA-256 " + "a" * 64
        noted = cli("note", "TASK-1", note, "--by", "packaged_checks")
        self.assertEqual(noted.returncode, 0, noted.stderr)
        verified = cli("set", "TASK-1", "--status", "verified")
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(self.call(items + "?status=tested"), (200, []))
        detail = self.call(items + "?status=verified")[1][0]
        self.assertEqual((detail["notes"][-1]["by"], detail["notes"][-1]["text"]), ("packaged_checks", note))
        self.assertEqual(self.call("/api/items/TASK-1")[1]["status"], "new")

    def test_issues_filter_by_author_over_http_and_remote_cli(self):
        items = "/p/demiurges/api/items"
        status, filed = self.call(items, {"title": "Profile the loader", "by": "board-dev"}, "POST")
        self.assertEqual(status, 200)
        self.assertEqual([item["id"] for item in self.call(items + "?author=board-dev")[1]], [filed["id"]])
        self.assertEqual(self.call(items + "?author=board")[1], [])
        listed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "board.py"), "--url", self.url + "/p/demiurges",
             "list", "--author", "board-dev", "--json"],
            env={**os.environ, "BOARD_TOKEN": "", "BOARD_TOKEN_FILE": ""}, cwd=self.folder, capture_output=True, text=True, timeout=10)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual([item["id"] for item in json.loads(listed.stdout)], [filed["id"]])

    def test_export_copies_scoped_board_attachments_and_full_activity(self):
        from base64 import b64encode
        from issue_lab.team import Team

        png = b"\x89PNG\r\n\x1a\nboard-export"
        source = Board(self.folder / "projects" / "demiurges")
        project = "/p/demiurges/api"
        image = self.call(project + "/images", {"data": b64encode(png).decode()})[1]["file"]
        self.call(project + "/items/TASK-1/notes", {"text": "Release evidence", "images": [image]})
        attachment = source.store_attachment("evidence.txt", b64encode(b"proof").decode())
        with Team(source).connection() as db:
            db.executemany("INSERT INTO messages(author, recipient, item, text, at) VALUES(?,?,?,?,?)",
                           [("tester", "", "TASK-1", f"message {i}", "2020-01-01") for i in range(220)])

        checkout = Board(self.folder / "checkout")
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / "board.py"),
                   "--project", str(checkout.root), "--url", self.url + "/p/demiurges", "export", "--activity"]

        def export():
            return subprocess.run(command, env={**os.environ, "BOARD_TOKEN": "", "BOARD_TOKEN_FILE": ""},
                                  capture_output=True, text=True, timeout=10)

        result = export()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(checkout.overlay(), source.overlay())
        self.assertEqual(checkout.item("TASK-1")["title"], "First Demiurges issue")
        self.assertEqual((checkout.images_dir / image).read_bytes(), png)
        file = checkout.data.parent / attachment
        self.assertEqual(file.read_bytes(), b"proof")
        history = json.loads(checkout.data.with_name("activity.json").read_text(encoding="utf-8"))
        self.assertEqual(len([event for event in history if event["actor"] == "tester"]), 220)
        self.assertIn("Release evidence", {event["text"] for event in history})
        repeated = export()
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertFalse(json.loads(repeated.stdout)["board_changed"])

        file.write_bytes(b"checkout version")
        source.add_manual("Later issue")
        failed = export()
        self.assertEqual(failed.returncode, 1)
        self.assertIn("Attachment conflicts", failed.stderr)
        self.assertEqual(len(checkout.overlay()["manual"]), 1)
        self.assertEqual(file.read_bytes(), b"checkout version")

    def test_same_issue_id_isolated_projects_and_restart(self):
        for slug,title in (("demiurges","First Demiurges issue"),("cursed-lands","First campaign issue")):
            self.assertEqual(self.call(f"/p/{slug}/api/items/TASK-1")[1]["title"],title)
        self.assertEqual(self.call("/p/no-such-project/api/items",{"title":"Do not misroute"})[0],400)
        self.assertEqual(self.call("/api/workspace/projects",{"name":"Demiurges","prefix":"TASK"})[0],409)
        self.call("/p/demiurges/api/questions",{"title":"Confirm design","items":["TASK-1"]})
        restarted = Workspace(self.board,self.folder)
        self.assertEqual({p["slug"]:p["waiting"] for p in restarted.catalog()},{"cursed-lands":0,"demiurges":1})

    def test_scoped_images_and_classic_source_links(self):
        from base64 import b64encode
        png = b"\x89PNG\r\n\x1a\nboard-test"
        status, uploaded = self.call("/p/demiurges/api/images", {"data":b64encode(png).decode()})
        self.assertEqual(status,200)
        self.assertTrue(uploaded["url"].startswith("/p/demiurges/images/"))
        with urlopen(self.url + uploaded["url"]) as image:
            self.assertEqual(image.read(),png)
        self.assertEqual(self.call("/p/cursed-lands/images/" + uploaded["file"])[0],400)
        registry = Workspace(self.board,self.folder)
        for slug in ("cursed-lands","demiurges"):
            project = registry.resolve(slug)[0]
            (project.root/"readme.md").write_text(slug,encoding="utf-8")
            with urlopen(self.url + f"/p/{slug}/file?path=readme.md") as page:
                self.assertIn(f"<span>{slug}</span>",page.read().decode())

    def test_pictures_survive_retries_reload_and_project_switch(self):
        first = "/p/cursed-lands/api/"
        second = "/p/demiurges/api/"
        file = self.board.store_image(b"\x89PNG\r\n\x1a\nexample")
        self.call(first + "team/join", {"worker": "sam"})
        self.assertEqual(self.call(first + "items", {"title": "Broken upload", "images": ["missing"]})[0], 400)
        self.assertEqual(len(self.board.items()), 1)
        status, item = self.call(first + "items", {"title": "Screenshot", "images": [file, file], "by": "sam"})
        self.assertEqual((status, item["images_count"]), (200, 1))
        path = first + "items/" + item["id"] + "/notes"
        self.assertEqual(self.call(path, {"images": ["missing"]})[0], 400)
        detail = self.call(path, {"images": [file], "by": "sam"})[1]
        self.assertEqual([note["images"] for note in detail["notes"]], [[file]])
        self.assertEqual([pic["file"] for pic in detail["images"]], [file])
        for room, ref in (("team", file), ("workspace/team", "cursed-lands/" + file)):
            body = {"worker": "sam", "images": [ref], "request_id": "shot"}
            path = first + room + "/messages"
            status, sent = self.call(path, body)
            self.assertEqual((status, sent["images"]), (200, [ref]))
            self.assertEqual(self.call(path, body)[1], sent)
            self.assertEqual(self.call(path, {**body, "images": [], "text": "changed"})[0], 409)
            self.assertEqual(self.call(path + "?before=100")[1], [sent])
            self.assertEqual(self.call(first + room)[1]["messages"], [sent])
        self.assertEqual(self.call(second + "workspace/team/messages")[1][0]["images"], ["cursed-lands/" + file])
        self.assertEqual(self.call(second + "team/messages")[1], [])
        self.assertEqual(self.call(second + "workspace/team/messages", {"worker": "sam", "images": ["demiurges/" + file]})[0], 400)

    def test_workers_get_distinct_creature_names_the_owner_can_change(self):
        creatures = json.loads((Path(__file__).parents[1] / "issue_lab" / "creatures.json").read_text())["names"]
        for worker in ("desktop-6d9mf31-claude", "laptop-bidqof64-claude", "mac-claude"):
            self.call("/api/workspace/team/join", {"worker": worker, "kind": "agent"})
        names = lambda: {w["name"]: w["display"] for w in self.call("/api/workspace/team")[1]["workers"]}
        given = names()
        self.assertEqual(len(set(given.values())), 3)
        self.assertTrue(set(given.values()) <= set(creatures))
        self.assertEqual(names(), given)  # assigned once, then kept

        renamed = self.call("/api/workspace/team/rename", {"name": "mac-claude", "display": "  The   Host "})
        self.assertEqual(renamed, (200, {"name": "mac-claude", "display": "The Host", "by": ""}))
        self.assertEqual(names()["mac-claude"], "The Host")
        clash = self.call("/api/workspace/team/rename", {"name": "laptop-bidqof64-claude", "display": "the host"})
        self.assertEqual(clash[0], 409)
        for bad in ({"name": "nobody", "display": "Ghost"}, {"name": "mac-claude", "display": "x" * 41},
                    {"name": "mac-claude", "display": "two\nlines"}):
            self.assertEqual(self.call("/api/workspace/team/rename", bad)[0], 400, bad)
        self.call("/api/workspace/team/rename", {"name": "mac-claude", "display": ""})
        self.assertEqual(names()["mac-claude"], given["mac-claude"])

    def test_creature_names_run_on_with_numbers_when_the_list_is_used_up(self):
        from issue_lab import team
        with patch.object(team, "creature_names", lambda: ["Griffon", "Kraken"]):
            for worker in ("a1", "b2", "c3", "d4", "e5"):
                self.call("/api/workspace/team/join", {"worker": worker, "kind": "agent"})
            shown = sorted(w["display"] for w in self.call("/api/workspace/team")[1]["workers"])
        self.assertEqual(len(set(shown)), 5)
        self.assertEqual(sum(name in ("Griffon", "Kraken") for name in shown), 2)
        self.assertTrue(all(name.split()[-1] in ("2", "3") for name in shown if " " in name), shown)

    def test_global_handoff_project_rooms_and_claims(self):
        first,second="/p/cursed-lands/api/","/p/demiurges/api/"
        self.call(first+"team/join",{"worker":"sam"})
        msg={"worker":"sam","text":"Review @demiurges","item":"demiurges/TASK-1","request_id":"once"}
        sent=self.call(first+"workspace/team/messages",msg)
        self.assertEqual(sent[0],200)
        self.assertEqual(sent[1]["mentions"],["demiurges"])
        self.assertEqual(sent,self.call(second+"workspace/team/messages",msg))
        self.assertEqual(self.call(second+"workspace/team/messages")[1],[sent[1]])
        self.assertEqual(self.call(second+"workspace/team/messages",{**msg,"item":"unknown/TASK-1"})[0],400)
        self.assertEqual(self.call(second+"team/claim",{"worker":"sam","item":"TASK-1"})[0],200)
        self.assertEqual(self.call(first+"items/TASK-1")[1]["worker"],"")
        self.call(second+"team/messages",{"worker":"sam","text":"Project room"})
        self.assertEqual(self.call(first+"team/messages")[1],[])
        self.assertEqual(self.call(second+"team/messages")[1][0]["text"],"Project room")
        self.assertEqual(Workspace(self.board,self.folder).conversation("GET",[],{},None)["messages"],[sent[1]])
