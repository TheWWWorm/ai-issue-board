import json
import tempfile
import threading
import unittest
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

    def call(self,path,body=None):
        req = Request(self.url + path,data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type":"application/json"})
        try:
            with urlopen(req,timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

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
