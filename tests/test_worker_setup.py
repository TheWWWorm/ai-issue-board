import contextlib
import hashlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from issue_lab.boardlib import Board
from issue_lab.cli import main
from issue_lab.server import make_server

RECIPE = {"repo": "https://github.com/example/game.git", "publish": "main", "setup": ["npm ci"],
          "checks": ["python tools/check_project.py smoke", "npm test"], "requires": "Godot 4.7.2 on PATH as `godot`.",
          "push_checks": ["python tools/check_project.py quick"],
          "notes": ["Run the smoke suite before the combat suite."], "sandbox_domains": ["registry.npmjs.org"]}


class Host(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board = Board(self.root / "Game")
        server = make_server(self.board, 0, self.root / "workspace")
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.slug = json.loads(self.get("/api/workspace"))["current"]

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=20) as reply:
            return reply.read().decode("utf-8") if not path.endswith(".zip") else reply.read()

    def send(self, method, path, body):
        request = urllib.request.Request(self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json"},
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def tool(self, name, **arguments):
        status, answer = self.send("POST", "/mcp?worker=office-pc-claude", {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
        self.assertEqual(status, 200)
        return answer["result"]


class WorkerRecipe(Host):
    def test_recipe_is_stored_validated_and_turned_into_setup_steps(self):
        steps = self.get(f"/p/{self.slug}/worker-setup.md")
        self.assertIn("No worker recipe", steps)
        status, saved = self.send("PATCH", f"/p/{self.slug}/api/worker", RECIPE)
        self.assertEqual(status, 200, saved)
        self.assertEqual(json.loads(self.get(f"/p/{self.slug}/api/worker"))["checks"], RECIPE["checks"])
        steps = self.get(f"/p/{self.slug}/worker-setup.md")
        self.assertIn("--check\npython tools/check_project.py smoke\n--check\nnpm test", steps)
        self.assertIn("Godot 4.7.2 on PATH", steps)
        self.assertIn('"allowedDomains": ["registry.npmjs.org"]', steps)
        self.assertIn('"Bash(npm test*)"', steps)  # Windows: no sandbox, only the checks may run
        self.assertIn(f"{self.url}/board-cli.zip", steps)
        self.assertIn("--follow-host", steps)
        for bad, reason in (({**RECIPE, "repo": "file:///etc"}, "repo"), ({**RECIPE, "publish": "everywhere"}, "publish"),
                            ({**RECIPE, "checks": ["npm test\nrm -rf /"]}, "single line"),
                            ({**RECIPE, "push_checks": "npm test"}, "push_checks"), ({**RECIPE, "shell": "x"}, "unknown"),
                            ({**RECIPE, "sandbox_domains": ["https://x.com/"]}, "host names")):
            status, answer = self.send("PATCH", f"/p/{self.slug}/api/worker", bad)
            self.assertEqual(status, 400)
            self.assertIn(reason, answer["error"])

    def test_agents_read_and_store_recipes_and_setup_steps_through_tools(self):
        self.assertIn("No worker recipe", self.tool("worker_setup", project=self.slug)["structuredContent"]["steps"])
        self.tool("set_worker_recipe", project=self.slug, **RECIPE)
        recipe = self.tool("worker_recipe", project=self.slug)["structuredContent"]
        self.assertEqual((recipe["repo"], recipe["push_checks"]), (RECIPE["repo"], RECIPE["push_checks"]))
        steps = self.tool("worker_setup", project=self.slug)["structuredContent"]["steps"]
        self.assertIn(f"--project\n{self.slug}\n", steps)
        self.assertTrue(self.tool("set_worker_recipe", project=self.slug, repo="ftp://nope").get("isError"))

    def test_the_cli_download_is_versioned_and_holds_the_worker(self):
        data = self.get("/board-cli.zip")
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        self.assertIn("board.py", names)
        self.assertIn("issue_lab/maintainer.py", names)
        self.assertFalse(any("__pycache__" in name for name in names))
        version = json.loads(self.get("/api/cli-version"))["version"]
        self.assertEqual(version, hashlib.sha256(data).hexdigest()[:16])
        self.assertEqual(self.get("/board-cli.zip"), data)  # deterministic, so the version only changes with the code


class ArgumentFiles(unittest.TestCase):
    def test_arguments_can_come_from_a_file_one_per_line(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp) / "Game"
            Board(project).add_manual("Port the renderer")
            args = Path(temp) / "worker.args"
            args.write_text(f"--project\n{project}\nlist\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main([f"@{args}"]), 0)
            self.assertIn("Port the renderer", out.getvalue())
