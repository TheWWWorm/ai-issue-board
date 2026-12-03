"""Private host permissions exercised through independent HTTP clients."""
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from issue_lab.boardlib import Board, BoardError
from issue_lab.server import make_server


class PrivateHost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        main = Board(root / "main")
        main.add_manual("Private issue")
        side = Board(root / "side")
        side.add_manual("Shared issue")
        (main.root / "private.txt").write_text("Private crash log")
        self.access = {
            "alice": {"token": "test-alice_" * 4, "kind": "human", "projects": {"side": "write"}},
            "reader": {"token": "test-reader_" * 4, "kind": "agent", "projects": {"side": "read"}},
        }
        self.server = make_server(main, 0, additional=[side.root], host="0.0.0.0", access=self.access)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def request(self, path, *, worker=None, method="GET", body=None, headers=None):
        headers = dict(headers or {})
        if worker:
            headers["Authorization"] = "Bearer " + self.access[worker]["token"]
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(method, path, body, headers)
            response = client.getresponse()
            raw = response.read()
            data = json.loads(raw) if response.getheader("Content-Type", "").startswith("application/json") else raw
            return response.status, data, dict(response.getheaders())
        finally:
            client.close()

    def mcp(self, tool, args=None, worker=None, url="/mcp"):
        return self.request(url, method="POST", worker=worker, headers={"X-Board-Worker": "spoof"},
                            body={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": tool, "arguments": args or {}}})

    def test_project_reads_and_writes(self):
        self.assertEqual(self.request("/api/board")[0], 401)
        self.assertEqual(self.request("/p/side/api/items?token=" + self.access["reader"]["token"])[0], 401)
        self.assertEqual(self.request("/p/main/file?path=private.txt", worker="reader")[0], 403)
        self.assertEqual(self.request("/p/main/files/save.bin", worker="reader")[0], 403)
        self.assertEqual(self.request("/p/main/api/sources", worker="reader")[0], 403)
        self.assertEqual(self.request("/p/side/api/export")[0], 401)
        self.assertEqual(self.request("/p/main/api/export?activity=true", worker="reader")[0], 403)
        self.assertEqual(self.request("/p/side/api/export", worker="reader")[1]["board"]["schema"], 1)
        self.assertEqual(self.request("/p/side/api/items", worker="reader")[0], 200)
        self.assertEqual(self.request("/p/side/api/items", worker="reader", method="POST", body={"title": "Denied"})[0], 403)
        self.assertEqual(self.request("/p/side/api/workspace/commands", worker="alice")[0], 403)
        self.assertEqual(self.request("/p/side/api/workspace/projects", worker="alice", method="POST",
                                      body={"name": "Denied"})[0], 403)
        status, directory, _ = self.request("/api/workspace", worker="reader")
        self.assertEqual(status, 200)
        self.assertEqual(directory["current"], "side")
        self.assertEqual([p["slug"] for p in directory["projects"]], ["side"])
        status, _, headers = self.request("/", worker="reader")
        self.assertEqual((status, headers["Location"]), (303, "/p/side/"))

    def test_browser_cookie_and_attribution(self):
        status, _, response_headers = self.request("/api/login", method="POST",
                                                   body={"token": self.access["alice"]["token"]},
                                                   headers={"Origin": self.origin})
        self.assertEqual(status, 200)
        cookie = response_headers["Set-Cookie"]
        self.assertIn("HttpOnly; SameSite=Strict", cookie)
        headers = {"Cookie": cookie.split(";", 1)[0], "X-Board-Worker": "spoof"}
        issue = "/p/side/api/items/TASK-1"
        self.assertEqual(self.request(issue, headers=headers)[0], 200)
        self.assertEqual(self.request(issue, method="PATCH", body={"status": "resolved"}, headers=headers)[0], 403)
        for origin in ("null", "http://another.example", self.origin.replace("http:", "https:")):
            denied = {**headers, "Origin": origin}
            self.assertEqual(self.request(issue, method="PATCH", body={"status": "resolved"}, headers=denied)[0], 403)
        headers["Origin"] = self.origin
        status, item, _ = self.request(issue + "/notes", method="POST", headers=headers,
                                       body={"text": "Test note", "by": "spoof"})
        self.assertEqual(status, 200)
        self.assertEqual(item["notes"][-1]["by"], "alice")
        self.assertEqual(self.request(issue, method="PATCH", headers=headers,
                                      body={"status": "resolved", "actor": "spoof"})[0], 200)
        activity = self.request("/p/side/api/activity", headers=headers)[1]
        self.assertTrue(any(event["actor"] == "alice" and event["text"] == "new → fixed" for event in activity))

    def test_mcp_scope_and_identity(self):
        self.assertEqual(self.mcp("projects")[0], 401)
        projects = self.mcp("projects", worker="reader")[1]["result"]["structuredContent"]["projects"]
        self.assertEqual([p["slug"] for p in projects], ["side"])
        stats = self.mcp("stats", {"project": "side"}, worker="reader")[1]["result"]
        self.assertIn("counts", stats["structuredContent"])
        for tool, args in [
            ("get_issue", {"project": "main", "id": "TASK-1"}),
            ("stats", {"project": "main"}),
            ("update_issue", {"project": "side", "id": "TASK-1", "status": "resolved"}),
            ("read_messages", {}),
        ]:
            self.assertTrue(self.mcp(tool, args, worker="reader")[1]["result"]["isError"])
        url = "/mcp?worker=spoof&token=" + self.access["alice"]["token"]
        status, result, _ = self.mcp("add_note", {
            "project": "side", "id": "TASK-1", "text": "Via MCP", "worker": "spoof",
        }, url=url)
        self.assertEqual(status, 200)
        self.assertFalse(result["result"].get("isError", False))
        item = self.request("/p/side/api/items/TASK-1", worker="reader")[1]
        self.assertEqual(item["notes"][-1]["by"], "alice")

    def test_attachment_fetch_requires_project_read_access(self):
        uploaded = self.mcp("upload_attachment", {"project": "side", "name": "crash.log",
                                                  "data": "Y3Jhc2g="}, worker="alice")[1]
        attachment = uploaded["result"]["structuredContent"]
        args = {"project": "side", "file": attachment["file"]}
        self.assertEqual(self.mcp("fetch_attachment", args)[0], 401)
        result = self.mcp("fetch_attachment", args, worker="reader")[1]["result"]
        self.assertEqual(result["content"], [{"type": "text", "text": "crash"}])
        denied = self.mcp("fetch_attachment", {**args, "project": "main"}, worker="reader")[1]["result"]
        self.assertTrue(denied["isError"])
        self.assertEqual(denied["content"][0]["text"], "Project access denied")
        self.assertEqual(self.request(attachment["url"], worker="reader")[:2], (200, b"crash"))

    def test_rejects_mixed_access_modes(self):
        board = self.server.RequestHandlerClass.workspace.resolve("main")[0]
        with self.assertRaises(BoardError):
            make_server(board, 0, networks=["127.0.0.0/8"], access=self.access)
