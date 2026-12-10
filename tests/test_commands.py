import base64
import io
import json
import subprocess
import shutil
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import contextlib
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from issue_lab.boardlib import STATUSES, Board, BoardError
from issue_lab.cli import main
from issue_lab.server import make_server

TOKEN = "lan-token-for-tests-0123456789"


class Host(unittest.TestCase):
    token = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board = Board(self.root / "Hub")
        self.board.add_manual("Port the renderer")
        server = make_server(self.board, 0, self.root / "workspace", token=self.token)
        self.port = server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def call(self, path, body=None, headers=None, method=None):
        req = Request(self.url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urlopen(req, timeout=20) as res:
                kind = res.headers.get("Content-Type", "")
                return res.status, json.load(res) if "json" in kind else res.read()
        except HTTPError as err:
            with err:
                kind = err.headers.get("Content-Type", "")
                return err.code, json.load(err) if "json" in kind else err.read()


class CommandQueue(Host):
    def setUp(self):
        super().setUp()
        for name in ("mac-claude", "win-codex", "linux-codex"):
            self.call("/api/workspace/team/join", {"worker": name})

    def send(self, **body):
        return self.call("/api/workspace/commands", {"worker": "mac-claude", **body})

    def test_lifecycle_is_recorded_and_announced(self):
        code, command = self.send(to="win-codex", text="Run the Windows browser suite", item="hub/TASK-1",
                                  request_id="suite-1")
        self.assertEqual((code, command["state"], command["target"]), (200, "queued", "win-codex"))
        self.assertEqual(self.send(to="win-codex", text="Run the Windows browser suite", item="hub/TASK-1",
                                   request_id="suite-1")[1]["id"], command["id"])
        self.assertEqual(self.send(to="win-codex", text="Something else", request_id="suite-1")[0], 409)
        base = f"/api/workspace/commands/{command['id']}"
        self.assertEqual(self.call(base + "/accept", {"worker": "linux-codex"})[0], 409)
        self.assertEqual(self.call(base + "/finish", {"worker": "win-codex", "result": "early"})[0], 409)
        self.assertEqual(self.call(base + "/accept", {"worker": "win-codex"})[1]["state"], "accepted")
        self.assertEqual(self.call(base + "/accept", {"worker": "win-codex"})[0], 200)
        self.call(base + "/progress", {"worker": "win-codex", "text": "12 of 20 tests"})
        done = self.call(base + "/finish", {"worker": "win-codex", "ok": True, "result": "All 20 passed"})[1]
        self.assertEqual((done["state"], done["result"]), ("done", "All 20 passed"))
        self.assertEqual([e["kind"] for e in done["events"]], ["queued", "accepted", "progress", "done"])
        self.assertEqual(self.call(base + "/cancel", {"worker": "mac-claude"})[0], 409)
        chat = [m["text"] for m in self.call("/api/workspace/team/messages?after=0")[1]]
        self.assertEqual(chat[0], f"Command #{command['id']} for @win-codex: Run the Windows browser suite")
        self.assertEqual(chat[-1], f"Command #{command['id']} done: All 20 passed")
        self.assertEqual(self.call("/api/workspace/commands?state=done&from=mac-claude")[1][0]["id"], command["id"])

    def test_open_commands_go_to_the_first_agent_that_accepts(self):
        command = self.send(text="Whoever is free: profile startup")[1]
        self.assertEqual(self.call("/api/workspace/commands?to=linux-codex")[1][0]["id"], command["id"])
        base = f"/api/workspace/commands/{command['id']}"
        results = []
        threads = [threading.Thread(target=lambda n=n: results.append(self.call(base + "/accept", {"worker": n})[0]))
                   for n in ("win-codex", "linux-codex")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), [200, 409])

    def test_validation_and_cancel(self):
        self.assertEqual(self.send(to="nobody", text="x")[0], 400)
        self.assertEqual(self.send(text="   ")[0], 400)
        self.assertEqual(self.send(text="x", item="hub/NOPE-9")[0], 400)
        self.assertEqual(self.call("/api/workspace/commands", {"worker": "stranger", "text": "x"})[0], 400)
        command = self.send(to="win-codex", text="Bisect the crash")[1]
        base = f"/api/workspace/commands/{command['id']}"
        self.assertEqual(self.call(base + "/cancel", {"worker": "win-codex"})[0], 409)
        self.assertEqual(self.call(base + "/cancel", {"worker": "mac-claude"})[1]["state"], "cancelled")
        self.assertEqual(self.call(base + "/accept", {"worker": "win-codex"})[0], 409)

    def test_wait_returns_when_a_command_arrives(self):
        started = time.monotonic()
        threading.Timer(0.5, lambda: self.send(to="win-codex", text="Wake up")).start()
        found = self.call("/api/workspace/commands/wait?to=win-codex&timeout=10")[1]
        self.assertEqual(found[0]["text"], "Wake up")
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(self.call("/api/workspace/commands/wait?to=linux-codex&timeout=0.2&after=" + str(found[0]["id"]))[1], [])

    def cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch("sys.stdin", io.StringIO(stdin)):
            code = main(["team", "--url", self.url, *argv])
        return code, out.getvalue(), err.getvalue()

    def test_listener_joins_the_workspace_so_it_can_be_addressed(self):
        program = f'"{sys.executable}" -c "import sys; print(sys.stdin.read()[-5:])"'
        threading.Timer(1.5, lambda: self.send(to="new-listener", text="hello")).start()
        code, _, err = self.cli("--worker", "new-listener", "listen", "--exec", program, "--allow-from", "mac-claude", "--once")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.call("/api/workspace/commands?state=done")[1][0]["target"], "new-listener")

    def test_listener_runs_allowed_commands_and_leaves_others(self):
        self.call("/api/workspace/team/join", {"worker": "intruder"})
        self.call("/api/workspace/commands", {"worker": "intruder", "to": "linux-codex", "text": "rm -rf"})
        code, out, _ = self.cli("--worker", "mac-claude", "command", "--to", "linux-codex", "Say hello")
        wanted = json.loads(out)["id"]
        program = f'"{sys.executable}" -c "import sys; print(sys.stdin.read().upper())"'
        code, out, err = self.cli("--worker", "linux-codex", "listen", "--exec", program,
                                  "--allow-from", "mac-claude", "--once", "--timeout", "30")
        self.assertEqual(code, 0, err)
        self.assertIn("not in --allow-from", err)
        result = self.call(f"/api/workspace/commands/{wanted}")[1]
        self.assertEqual(result["state"], "done")
        self.assertIn("SAY HELLO", result["result"])
        self.assertEqual(self.call("/api/workspace/commands?state=queued")[1][0]["author"], "intruder")
        code, out, _ = self.cli("--worker", "linux-codex", "inbox")
        self.assertEqual([c["author"] for c in json.loads(out)], ["intruder"])


class NetworkAccess(Host):
    token = TOKEN
    remote = {"Host": "board-host.lan:1"}  # a name that is neither loopback, an IP nor .local

    def test_requests_from_another_name_need_the_token(self):
        self.assertEqual(self.call("/api/board", headers=self.remote)[0], 401)
        self.assertEqual(self.call("/api/board", headers={**self.remote, "Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.call("/api/board", headers={**self.remote, "Authorization": "Bearer " + TOKEN})[0], 200)
        self.assertEqual(self.call("/api/board", headers={**self.remote, "Cookie": "board_token=" + TOKEN})[0], 200)
        # Loopback with a loopback host name keeps working for agents on the host itself.
        self.assertEqual(self.call("/api/board")[0], 200)

    def test_pages_redirect_to_login_and_login_sets_cookie(self):
        req = Request(self.url + "/", headers=self.remote)
        opener = __import__("urllib.request").request.build_opener(NoRedirect)
        with self.assertRaises(HTTPError) as caught:
            opener.open(req, timeout=10)
        self.assertEqual(caught.exception.code, 303)
        self.assertTrue(caught.exception.headers["Location"].startswith("/login"))
        self.assertEqual(self.call("/login", headers=self.remote)[0], 200)
        self.assertEqual(self.call("/api/login", {"token": "nope"}, headers=self.remote)[0], 401)
        req = Request(self.url + "/api/login", data=json.dumps({"token": TOKEN}).encode(),
                      headers={"Content-Type": "application/json", **self.remote})
        with urlopen(req, timeout=10) as res:
            self.assertIn("HttpOnly", res.headers["Set-Cookie"])

    def test_cross_site_writes_are_refused_even_with_the_token(self):
        headers = {**self.remote, "Authorization": "Bearer " + TOKEN, "Origin": "http://evil.example"}
        self.assertEqual(self.call("/api/items", {"title": "x"}, headers=headers)[0], 403)
        same = {**headers, "Origin": "http://" + self.remote["Host"]}
        self.assertEqual(self.call("/api/items", {"title": "x"}, headers=same)[0], 200)

    def test_network_binding_requires_a_token(self):
        with self.assertRaises(BoardError):
            make_server(self.board, 0, self.root / "workspace", host="0.0.0.0")
        with self.assertRaises(BoardError):
            make_server(self.board, 0, self.root / "workspace", host="0.0.0.0", token="short")

    def test_cli_sends_the_token(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["team", "--url", f"http://localhost:{self.port}", "--token", TOKEN, "api", "GET", "/api/rev"])
        self.assertEqual(code, 0)


class LoopbackOnly(Host):
    def test_unknown_host_names_are_refused_without_a_token(self):
        self.assertEqual(self.call("/api/board", headers={"Host": "attacker.example:1"})[0], 403)


import urllib.request  # noqa: E402
import unittest.mock  # noqa: E402,F401


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


if __name__ == "__main__":
    unittest.main()


class McpEndpoint(Host):
    token = TOKEN

    def rpc(self, method, params=None, worker="win-codex", ident=1, headers=None):
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if ident is not None:
            body["id"] = ident
        headers = {"Accept": "application/json, text/event-stream", **(headers or {})}
        return self.call(f"/mcp?worker={worker}", body, headers=headers)

    def tool(self, tool_name, worker="win-codex", **arguments):
        code, answer = self.rpc("tools/call", {"name": tool_name, "arguments": arguments}, worker)
        self.assertEqual(code, 200)
        return answer["result"]

    def test_handshake_and_tool_list(self):
        code, answer = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "test", "version": "0"}})
        self.assertEqual((code, answer["result"]["protocolVersion"]), (200, "2025-06-18"))
        self.assertEqual(self.rpc("notifications/initialized", ident=None)[0], 202)
        names = {t["name"] for t in self.rpc("tools/list")[1]["result"]["tools"]}
        self.assertTrue({"send_command", "wait_for_command", "finish_command", "list_issues", "stats"} <= names)
        self.assertTrue({"add_issue_link", "remove_issue_link", "upload_attachment", "fetch_attachment",
                         "attach_issue_files"} <= names)
        self.assertTrue({"similar_issues", "list_bundles", "create_bundle", "edit_bundle", "delete_bundle"} <= names)
        self.assertTrue({"ask_question", "list_questions", "get_question", "wait_for_answer", "reply_question", "note_question",
                         "close_question", "reopen_question", "attach_question", "detach_question"} <= names)
        self.assertEqual(self.call("/mcp")[0], 405)

    def test_sync_tool_refreshes_github_issues_read_only(self):
        self.assertTrue(self.tool("sync", project="hub")["isError"])  # no repository configured
        self.board.save_github("example/hub")
        self.board.fetch = lambda repo: ([{
            "number": 3, "title": "Crash", "state": "closed", "state_reason": "completed", "labels": [],
            "created": "", "updated": "", "closed": "", "url": f"https://github.com/{repo}/issues/3",
            "author": "", "body": "", "comments": 0, "thread": []}], "test")
        synced = self.tool("sync", project="hub")["structuredContent"]
        self.assertEqual((synced["issues"], synced["via"], synced["repo"]), (1, "test", "example/hub"))
        self.assertEqual(self.tool("get_issue", project="hub", id="GH-3")["structuredContent"]["status"], "closed")

    def test_list_issues_filters_and_stats(self):
        project = "hub"
        bundle = self.board.add_bundle("Renderer work")["id"]
        second = self.board.add_manual("Fix the renderer", kind="bug", area="Graphics",
                                       priority=2, bundle=bundle, by="mac-claude")["id"]
        self.board.set_item(second, tags=["regression"], status="active")
        self.tool("claim_issue", worker="mac-claude", project=project, id=second)
        closed = self.board.add_manual("Retire the renderer")["id"]
        self.board.set_item(closed, status="closed")
        self.board.cache_dir.mkdir(parents=True, exist_ok=True)
        issue = {"number": 7, "state": "open", "url": "https://example.test/issues/7",
                 "title": "Imported issue", "created": "", "updated": "", "closed": "",
                 "author": "owner", "comments": 0, "state_reason": "", "labels": [], "body": "", "thread": []}
        (self.board.cache_dir / "github.json").write_text(json.dumps({"issues": [issue]}), encoding="utf-8")

        for filters, expected in [
            ({"source": "GITHUB"}, {"GH-7"}),
            ({"type": "bug"}, {second}),
            ({"area": "graphic"}, {second}),
            ({"priority": 2}, {second}),
            ({"bundle": bundle}, {second}),
            ({"claimed_by": "mac-claude"}, {second}),
            ({"tag": "regression"}, {second}),
            ({"tag": "regress"}, set()),
            ({"author": "mac-claude"}, {second}),
            ({"author": "owner"}, {"GH-7"}),
            ({"author": "mac"}, set()),
            ({"priority": 0}, {"GH-7", "TASK-1", closed}),
            ({"bundle": "-"}, {"GH-7", "TASK-1", closed}),
            ({"claimed_by": "-"}, {"GH-7", "TASK-1", closed}),
            ({"source": "manual", "priority": 0, "bundle": "-", "claimed_by": "-",
              "search": "renderer", "open_only": True}, {"TASK-1"}),
        ]:
            with self.subTest(filters=filters):
                result = self.tool("list_issues", project=project, **filters)["structuredContent"]
                self.assertEqual({row["id"] for row in result["issues"]}, expected)
                self.assertEqual(result["total"], len(expected))
        limited = self.tool("list_issues", project=project, source="manual", limit=1)["structuredContent"]
        self.assertEqual(([row["id"] for row in limited["issues"]], limited["total"]), ([second], 3))

        empty = dict.fromkeys(STATUSES, 0)
        stats = self.tool("stats", project=project)["structuredContent"]
        self.assertEqual(stats["counts"], {
            "Board entries": {**empty, "new": 1, "active": 1, "closed": 1},
            "GitHub issues": {**empty, "new": 1},
        })

    def test_agents_hand_off_work_through_tools(self):
        self.tool("workers", worker="mac-claude")  # reading does not register
        self.tool("send_message", worker="win-codex", text="online")
        sent = self.tool("send_command", worker="mac-claude", to="win-codex", text="Run tests", item="hub/TASK-1")["structuredContent"]
        inbox = self.tool("wait_for_command", timeout=2)["structuredContent"]["commands"]
        self.assertEqual(inbox[0]["id"], sent["id"])
        self.tool("accept_command", id=sent["id"])
        self.tool("report_progress", id=sent["id"], text="halfway")
        done = self.tool("finish_command", id=sent["id"], result="green")["structuredContent"]
        self.assertEqual((done["state"], done["result"]), ("done", "green"))
        refused = self.tool("accept_command", worker="mac-claude", id=sent["id"])
        self.assertTrue(refused["isError"])
        issues = self.tool("list_issues", project="hub")["structuredContent"]["issues"]
        self.assertEqual(issues[0]["id"], "TASK-1")
        self.tool("claim_issue", project="hub", id="TASK-1")
        self.assertEqual(self.board.item("TASK-1")["worker"], "win-codex")
        self.assertTrue(self.tool("claim_issue", worker="mac-claude", project="hub", id="TASK-1")["isError"])

    def test_an_agent_connection_can_only_file_a_limited_number_of_open_issues(self):
        def file(title, worker="board-dev"):
            code, answer = self.call(f"/mcp?worker={worker}&filing_limit=2", {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "create_issue", "arguments": {"project": "hub", "title": title}}})
            self.assertEqual(code, 200)
            return answer["result"]
        first = file("Split the renderer")["structuredContent"]["id"]
        self.assertEqual(self.board.item(first)["author"], "board-dev")
        file("Cache the shaders")
        refused = file("Profile the loader")
        self.assertTrue(refused["isError"])
        self.assertIn("limit", refused["content"][0]["text"])
        self.assertFalse(file("Profile the loader", worker="game-dev").get("isError"))  # each agent has its own limit
        self.board.set_item(first, status="fixed")
        self.assertFalse(file("Profile the loader").get("isError"))  # only open issues count
        self.assertIsNone(self.tool("create_issue", worker="board-dev", project="hub", title="Without a limit").get("isError"))
        self.assertEqual(self.call("/mcp?worker=x&filing_limit=lots", {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 400)

    def test_remote_clients_need_the_token(self):
        remote = {"Host": "board-host.lan:1"}  # a name that is neither loopback, an IP nor .local
        self.assertEqual(self.rpc("ping", headers=remote)[0], 401)
        self.assertEqual(self.rpc("ping", headers={**remote, "Authorization": "Bearer " + TOKEN})[0], 200)

    def test_working_an_issue_needs_its_claim_and_others_are_sent_to_its_owner(self):
        started = self.tool("update_issue", project="hub", id="TASK-1", status="active")
        self.assertFalse(started.get("isError"), started)
        self.assertEqual(self.tool("get_issue", project="hub", id="TASK-1")["structuredContent"]["worker"], "win-codex")
        refused = self.tool("update_issue", worker="mac-claude", project="hub", id="TASK-1", status="fixed")
        self.assertTrue(refused["isError"])
        self.assertIn("claimed by win-codex", refused["content"][0]["text"])
        self.assertIn("send_message", refused["content"][0]["text"])
        self.assertTrue(self.tool("update_issue", worker="mac-claude", project="hub", id="TASK-1", title="Port it")["isError"])
        # Notes and triage stay open to everyone.
        self.assertFalse(self.tool("add_note", worker="mac-claude", project="hub", id="TASK-1", text="Seen it too").get("isError"))
        self.assertFalse(self.tool("update_issue", worker="mac-claude", project="hub", id="TASK-1", priority=2).get("isError"))
        self.tool("release_issue", project="hub", id="TASK-1")
        done = self.tool("update_issue", worker="mac-claude", project="hub", id="TASK-1", status="fixed")
        self.assertFalse(done.get("isError"), done)

    def test_claiming_starts_new_work_and_releasing_hands_it_back(self):
        issue = lambda: self.tool("get_issue", project="hub", id="TASK-1")["structuredContent"]
        self.assertEqual(issue()["status"], "new")
        claimed = self.tool("claim_issue", project="hub", id="TASK-1")
        self.assertEqual(claimed["structuredContent"]["status"], "active")
        self.assertEqual((issue()["status"], issue()["worker"]), ("active", "win-codex"))
        released = self.tool("release_issue", project="hub", id="TASK-1")
        self.assertEqual(released["structuredContent"]["status"], "new")
        self.assertEqual((issue()["status"], issue()["worker"]), ("new", ""))
        # Work further along keeps its stage when it is claimed or released.
        self.tool("update_issue", project="hub", id="TASK-1", status="fixed")
        self.tool("claim_issue", project="hub", id="TASK-1")
        self.tool("release_issue", project="hub", id="TASK-1")
        self.assertEqual(issue()["status"], "fixed")

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("bash", "curl", "grep")), "needs bash, curl and grep")
    def test_the_inbox_watch_command_exits_when_a_command_arrives(self):
        self.tool("inbox")  # joins
        self.tool("send_command", worker="mac-claude", to="win-codex", text="An older request")
        inbox = self.tool("inbox")["structuredContent"]
        self.assertEqual(len(inbox["commands"]), 1)
        self.assertNotIn("watch", self.tool("inbox", sent=True)["structuredContent"])
        watcher = subprocess.Popen(["bash", "-c", inbox["watch"]], stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            with self.assertRaises(subprocess.TimeoutExpired):  # what the inbox listed does not end it, nor do others' commands
                self.tool("send_command", to="mac-claude", text="For someone else")
                watcher.wait(1.5)
            sent = self.tool("send_command", worker="mac-claude", to="win-codex", text="Run the tests")["structuredContent"]
            out, _ = watcher.communicate(timeout=8)
        finally:
            if watcher.poll() is None:
                os.killpg(watcher.pid, 9)
                watcher.communicate()
        self.assertEqual((watcher.returncode, out.split()), (0, ['"id":', str(sent["id"])]))

    def test_changed_instructions_reach_connected_agents_once(self):
        def extra(worker):
            return [c["text"] for c in self.tool("stats", worker=worker, project="hub")["content"][1:]]

        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}, worker="mac-claude")
        self.assertEqual(extra("mac-claude"), [])  # it got them when it connected
        # An agent connected before the instructions changed gets them in its next result, once.
        first = extra("win-codex")
        self.assertEqual(len(first), 1)
        self.assertIn("instructions changed", first[0])
        self.assertIn("Claim an issue with claim_issue", first[0])
        self.assertIn("run the project's push_checks", first[0])
        self.assertEqual(extra("win-codex"), [])
        with patch("issue_lab.mcp.RULES_VERSION", "next"):
            self.assertIn("instructions changed", extra("win-codex")[0])
            self.assertEqual(extra("win-codex"), [])

    def test_agents_are_told_when_messages_or_commands_wait_for_them(self):
        def notice(worker="win-codex"):
            content = self.tool("list_issues", worker=worker, project="hub")["content"]
            return next((c["text"] for c in content[1:] if c["text"].startswith("Waiting")), "")

        self.tool("send_message", text="win-codex here")
        self.assertEqual(notice(), "")
        self.tool("send_message", worker="mac-claude", text="I'm changing the renderer setup", to="win-codex", item="hub/TASK-1")
        self.tool("send_message", worker="linux-claude", text="@win-codex the build script moved")
        self.tool("send_message", worker="linux-claude", text="Pushed the shader fix")  # for everyone: no notice
        self.assertIn("2 unread messages for you from mac-claude, linux-claude: call read_messages", notice())
        self.assertEqual(notice("mac-claude"), "")  # its own message is not news to it

        unread = self.tool("read_messages")["structuredContent"]["messages"]
        self.assertEqual([m["text"] for m in unread][-3:], ["I'm changing the renderer setup", "@win-codex the build script moved",
                                                             "Pushed the shader fix"])
        self.assertEqual(notice(), "")
        self.assertEqual(self.tool("read_messages")["structuredContent"]["messages"], [])  # nothing new since
        self.assertEqual(len(self.tool("read_messages", after=0)["structuredContent"]["messages"]), 4)

        self.tool("send_command", worker="mac-claude", text="Run the smoke tests on Windows", to="win-codex")
        self.assertIn("1 queued command for you: call inbox", notice())
        command = self.tool("inbox")["structuredContent"]["commands"][0]
        self.tool("accept_command", id=command["id"])
        self.assertEqual(notice(), "")

    def test_update_issue_requires_package_evidence_to_verify(self):
        tools = self.rpc("tools/list")[1]["result"]["tools"]
        update = next(tool for tool in tools if tool["name"] == "update_issue")
        self.assertIn("resolved", update["inputSchema"]["properties"]["status"]["enum"])

        def set_status(status, **extra):
            return self.tool("update_issue", project="hub", id="TASK-1", status=status, **extra)

        self.assertEqual(set_status("resolved")["structuredContent"]["status"], "fixed")
        refused = set_status("verified", priority=1)
        self.assertTrue(refused["isError"])
        self.assertIn("package SHA-256", refused["content"][0]["text"])
        self.assertEqual(self.board.item("TASK-1")["status"], "fixed")
        self.assertIsNone(self.board.item("TASK-1")["priority"])
        checked = self.tool("create_issue", project="hub", title="Check packaged renderer")["structuredContent"]["id"]
        self.tool("add_note", project="hub", id=checked, text="Passed on package SHA-256 " + "cd" * 32)
        results = self.tool("update_issue", project="hub", ids=["TASK-1", checked],
                            status="verified")["structuredContent"]["results"]
        self.assertIn("package SHA-256", results[0]["error"])
        self.assertEqual(results[1]["status"], "verified")
        self.assertEqual(set_status("auto")["structuredContent"]["status"], "new")

    def test_update_issue_reports_each_batch_result_and_keeps_single_issue_shape(self):
        second = self.board.add_manual("Another issue")["id"]
        bundle = self.board.add_bundle("Renderer")["id"]
        self.board.set_item("TASK-1", tags=["old"])

        updated = self.tool("update_issue", project="hub", ids=["TASK-1", "TASK-999", second],
                            title="Renderer bug", body="New details", type="bug", area="Graphics",
                            tags=[" keep ", "drop"], add_tags=["also", "also"],
                            remove_tags=[" drop "], bundle=bundle, status="active", priority=2)
        first, missing, last = updated["structuredContent"]["results"]
        self.assertEqual([row["id"] for row in (first, missing, last)], ["TASK-1", "TASK-999", second])
        self.assertIn("no entry TASK-999", missing["error"])
        expected = {"title": "Renderer bug", "body": "New details", "type": "bug", "area": "Graphics",
                    "tags": ["also", "keep"], "bundle": bundle, "status": "active", "priority": 2}
        for row in (first, last):
            # Asking for active claims the issue first, and the claim itself moves it to active.
            self.assertEqual({key: row["changed"][key]["after"] for key in expected if key != "status"},
                             {key: value for key, value in expected.items() if key != "status"})
            saved = self.tool("get_issue", worker="mac-codex", project="hub", id=row["id"])["structuredContent"]
            self.assertEqual({key: saved[key] for key in expected}, expected)
        self.assertEqual(first["changed"]["tags"]["before"], ["old"])

        single = self.tool("update_issue", project="hub", id="TASK-1", priority=0)["structuredContent"]
        self.assertEqual((single["id"], single["priority"]), ("TASK-1", None))
        cleared = self.tool("update_issue", project="hub", id="TASK-1", bundle=None,
                            remove_tags=["also"], status="auto")["structuredContent"]
        self.assertEqual((cleared["bundle"], cleared["tags"], cleared["status"]), (None, ["keep"], "new"))
        repeated = self.tool("update_issue", project="hub", ids=["TASK-1", "TASK-1"],
                             remove_tags=["also"])["structuredContent"]["results"]
        self.assertEqual([row["changed"] for row in repeated], [{}])

    def test_update_issue_refuses_all_edits_for_an_issue_when_any_field_is_invalid(self):
        result = self.tool("update_issue", project="hub", ids=["TASK-1"], status="closed",
                           title="Should roll back", bundle="missing")["structuredContent"]["results"][0]
        self.assertEqual(result, {"id": "TASK-1", "error": "no bundle missing"})
        saved = self.tool("get_issue", worker="mac-codex", project="hub", id="TASK-1")["structuredContent"]
        self.assertEqual((saved["title"], saved["status"]), ("Port the renderer", "new"))
        self.assertTrue(self.tool("update_issue", project="hub", id="TASK-1", ids=["TASK-1"])["isError"])

    def test_similar_issues_and_bundle_lifecycle_through_mcp(self):
        def call(tool_name, worker="win-codex", **args):
            result = self.tool(tool_name, worker=worker, project="hub", **args)
            self.assertFalse(result.get("isError"), result)
            return result["structuredContent"]

        title = "Port the renderer"
        candidates = call("similar_issues", title=title)["issues"]
        self.assertEqual([(i["id"], i["title"], i["score"]) for i in candidates], [("TASK-1", title, 1.0)])
        self.assertEqual(call("similar_issues", id="TASK-1")["issues"], [])
        for args in ({}, {"id": "TASK-1", "title": title}, {"title": " "}, {"id": "TASK-999"}):
            self.assertTrue(self.tool("similar_issues", project="hub", **args)["isError"])

        bundle = call("create_bundle", title="Renderer", description="Porting work")["id"]
        edited = call("edit_bundle", id=bundle, description="Renderer port reports")
        self.assertEqual(edited["description"], "Renderer port reports")
        empty, = call("list_bundles", worker="mac-codex")["bundles"]
        self.assertEqual((empty["addressed"], empty["total"]), (0, 0))

        call("update_issue", id="TASK-1", bundle=bundle, status="fixed")
        duplicate = call("create_issue", title=title, bundle=bundle)
        self.assertEqual(duplicate["bundle"], bundle)
        self.assertEqual([(i["id"], i["bundle"]) for i in duplicate["similar"]], [("TASK-1", bundle)])
        self.assertEqual(call("similar_issues", id="TASK-1")["issues"][0]["id"], duplicate["id"])
        listed, = call("list_bundles", worker="mac-codex")["bundles"]
        self.assertEqual((listed["id"], listed["addressed"], listed["total"]), (bundle, 1, 2))
        filtered = call("list_issues", bundle=bundle, status="fixed")
        self.assertEqual([i["id"] for i in filtered["issues"]], ["TASK-1"])
        self.assertEqual(filtered["total"], 1)

        call("update_issue", id=duplicate["id"], bundle=None)
        self.assertEqual(call("list_issues", bundle=bundle)["total"], 1)
        call("delete_bundle", id=bundle)
        self.assertEqual(call("list_bundles", worker="mac-codex")["bundles"], [])
        self.assertIsNone(call("get_issue", id="TASK-1")["bundle"])
        self.assertEqual(call("list_issues")["total"], 2)

    def test_manage_issue_links_through_mcp(self):
        project, ident = "hub", "TASK-1"
        api = f"/p/{project}/api/items/{ident}"
        path, title = "tools/tests/regression.py", "Packaged regression"
        link = {"url": path, "title": title}
        added = self.tool("add_issue_link", project=project, id=ident, url=path, title=title)
        self.assertEqual(added["structuredContent"]["links"], [link])
        self.assertEqual(self.call(api)[1]["links"], [link])

        other = {"url": "https://example.com/commit", "title": "Commit"}
        self.assertEqual(self.call(f"{api}/links", other)[0], 200)
        removed = self.tool("remove_issue_link", project=project, id=ident, url=path, worker="mac-codex")
        self.assertEqual(removed["structuredContent"]["links"], [other])
        self.assertEqual(self.call(api)[1]["links"], [other])
        self.assertTrue(self.tool("remove_issue_link", project=project, id=ident, url=path)["isError"])
        self.assertTrue(self.tool("add_issue_link", project=project, id=ident, url="../outside")["isError"])

    def test_upload_and_attach_pictures_and_files_through_mcp(self):
        def call(tool_name, **args):
            result = self.tool(tool_name, project="hub", **args)
            self.assertFalse(result.get("isError"), result)
            return result["structuredContent"]

        log = "fixture crash log •"
        uploaded = call("upload_attachment", name="crash #1.log", data=base64.b64encode(log.encode()).decode())
        self.assertEqual(self.call(uploaded["url"]), (200, log.encode()))
        picture = b"\x89PNG\r\n\x1a\n" + b"fixture"
        uploaded_picture = call("upload_attachment", name="editor.png", data=base64.b64encode(picture).decode())
        self.assertEqual(self.call(uploaded_picture["url"]), (200, picture))
        files = [uploaded["file"], uploaded_picture["file"]]
        issue = call("create_issue", title="Crash", attachments=files)["id"]
        saved = call("get_issue", id=issue)
        self.assertEqual([attachment["file"] for attachment in saved["images"]], files)
        self.assertEqual([attachment["url"] for attachment in saved["images"]],
                         [uploaded["url"], uploaded_picture["url"]])
        attached = call("attach_issue_files", id="TASK-1", attachments=files)
        self.assertEqual([attachment["file"] for attachment in attached["images"]], files)
        call("add_note", id=issue, attachments=files)
        self.assertEqual(call("get_issue", id=issue)["notes"][0]["images"], files)
        self.assertEqual(call("get_issue", id=issue)["notes"][0]["attachments"], [uploaded, uploaded_picture])

        question = call("ask_question", title="What caused the crash?", attachments=files)
        self.assertEqual(question["images"], files)
        self.assertEqual(question["attachments"], [uploaded, uploaded_picture])
        reply = call("reply_question", id=question["id"], attachments=files)["replies"][-1]
        note = call("note_question", id=question["id"], attachments=files)["replies"][-1]
        self.assertEqual((reply["images"], note["images"], note["asks"]), (files, files, False))

        def fetch(file):
            return self.tool("fetch_attachment", worker="mac-claude", project="hub", file=file)

        self.assertEqual(fetch(uploaded["file"])["content"], [{"type": "text", "text": log}])
        self.assertEqual(fetch(uploaded_picture["file"])["content"], [
            {"type": "image", "mimeType": "image/png", "data": base64.b64encode(picture).decode()},
        ])
        binary = b"\x00\xff"
        download = call("upload_attachment", name="crash dump.bin", data=base64.b64encode(binary).decode())
        self.assertEqual(fetch(download["file"])["structuredContent"],
                         {**download, "mimeType": "application/octet-stream"})
        self.assertEqual(self.call(download["url"]), (200, binary))
        legacy = "archive/old log.txt"
        path = self.board.files_dir / legacy
        path.parent.mkdir()
        path.write_text("legacy attachment", encoding="utf-8")
        with self.board._edit() as overlay:
            overlay["items"][issue]["files"] = [{"file": legacy}]
        legacy_file, = call("get_issue", id=issue)["files"]
        self.assertEqual(legacy_file["file"], legacy)
        self.assertEqual(self.call(legacy_file["url"]), (200, b"legacy attachment"))
        self.assertEqual(fetch(legacy_file["ref"])["content"], [{"type": "text", "text": "legacy attachment"}])
        for invalid in ("files/../board.json", "files/missing.txt", "https://example.com/image.png"):
            self.assertTrue(fetch(invalid)["isError"])

    def test_agents_can_wait_for_owner_answers_and_resume_from_reply_history(self):
        project = "hub"
        question = self.tool("ask_question", project=project, title="Which renderer?")["structuredContent"]
        ident = question["id"]
        replies = f"/p/{project}/api/questions/{ident}/replies"

        def wait(worker, **args):
            return self.tool("wait_for_answer", worker=worker, project=project, id=ident,
                             **args)["structuredContent"]["question"]

        self.tool("note_question", project=project, id=ident, text="Preparing the prototype")
        self.assertIsNone(wait("win-codex", timeout=0))
        post = threading.Timer(0.25, self.call, args=(replies, {"text": "Use SVG"}))
        post.start()
        try:
            answer = wait("mac-claude", timeout=3)
        finally:
            post.join()
        self.assertIsNotNone(answer)
        self.assertEqual(answer["asked_by"], "win-codex")
        self.assertEqual(answer["replies"][-1]["text"], "Use SVG")
        self.assertEqual(wait("win-codex", timeout=0), answer)

        after = len(answer["replies"])
        self.tool("reply_question", project=project, id=ident, text="Which SVG library?")
        self.assertIsNone(wait("mac-claude", after=after, timeout=0.1))
        code, answered = self.call(replies, {"text": "Use native SVG"})
        self.assertEqual(code, 200)
        self.assertEqual(wait("mac-claude", after=after, timeout=0), answered)

    def test_owner_questions_round_trip_between_mcp_and_the_page(self):
        project = "hub"
        api = f"/p/{project}/api"
        image = b"\x89PNG\r\n\x1a\n" + b"fixture"
        code, uploaded = self.call(f"{api}/images", {"data": base64.b64encode(image).decode()})
        self.assertEqual(code, 200)
        filename = uploaded["file"]
        second = self.board.add_manual("Another entry")["id"]

        def question_tool(name, **args):
            return self.tool(name, project=project, **args)["structuredContent"]

        question = question_tool("ask_question", title="Which renderer for TASK-1?", context=f"Related to {second}",
                                 items=["TASK-1"], links=["docs/rendering.md"], options=["Canvas", "SVG"],
                                 images=[filename])
        ident = question["id"]
        self.assertEqual(question["items"], ["TASK-1", second])
        self.assertEqual(question["asked_by"], "win-codex")
        self.assertEqual(question["images"], [filename])
        self.assertEqual(question["links"][0]["url"], "docs/rendering.md")
        self.assertEqual(question["options"], ["Canvas", "SVG"])
        self.assertTrue(question["asked_at"])
        self.assertEqual(question_tool("list_questions", state="open")["questions"], [question])
        self.assertEqual(self.tool("projects")["structuredContent"]["projects"][0]["waiting"], 1)

        code, answered = self.call(f"{api}/questions/{ident}/replies", {"text": "Use SVG", "images": [filename]})
        self.assertEqual(code, 200)
        received = question_tool("get_question", id=ident)
        reply, = received["replies"]
        attachment = {"file": filename, "url": f"/p/{project}/images/{filename}"}
        self.assertEqual(received, {**answered, "attachments": [attachment],
                                   "replies": [{**answered["replies"][0], "attachments": [attachment]}]})
        waited = question_tool("wait_for_answer", id=ident, timeout=0)
        self.assertEqual(waited["question"], received)
        fetched = self.tool("fetch_attachment", worker="mac-claude", project=project,
                            file=reply["attachments"][0]["file"])
        self.assertEqual(base64.b64decode(fetched["content"][0]["data"]), image)
        self.assertEqual((reply["role"], reply["text"], reply["images"]), ("owner", "Use SVG", [filename]))
        self.assertTrue(reply["at"])
        self.assertEqual(received["answered_at"], reply["at"])
        self.assertEqual(self.call(f"/p/{project}/images/{filename}"), (200, image))
        self.assertEqual(question_tool("list_questions", state="answered")["questions"], [received])
        self.assertEqual(self.tool("projects")["structuredContent"]["projects"][0]["waiting"], 0)

        noted = question_tool("note_question", id=ident, text="Working on it")
        self.assertEqual(noted["state"], "answered")
        self.assertFalse(noted["replies"][-1]["asks"])
        self.assertTrue(question_tool("close_question", id=ident)["closed"])
        self.assertEqual(question_tool("note_question", id=ident, text="Prototype ready")["state"], "closed")
        self.assertEqual(question_tool("list_questions")["questions"], [])
        self.assertEqual(question_tool("list_questions", all=True), question_tool("list_questions", state="closed"))
        self.assertEqual(question_tool("reopen_question", id=ident)["state"], "answered")
        question_tool("close_question", id=ident)
        followed = question_tool("reply_question", id=ident, text="Which SVG library?", images=[filename])
        self.assertEqual(followed["state"], "open")
        self.assertEqual(followed["replies"][-1]["images"], [filename])
        self.assertEqual(question_tool("detach_question", id=ident, items=[second])["items"], ["TASK-1"])
        self.assertEqual(question_tool("attach_question", id=ident, items=[f"TASK-1,{second}"])["items"],
                         ["TASK-1", second])
        self.assertTrue(self.tool("get_question", project=project, id="Q-999")["isError"])


class TrustedNetwork(Host):
    """Tests connect from 127.0.0.1, so trusting 127.0.0.0/8 stands in for the LAN."""
    token = TOKEN

    def setUp(self):
        super().setUp()
        self.server_networks = make_server(self.board, 0, self.root / "workspace2", token=None, networks=["127.0.0.0/8"])
        threading.Thread(target=self.server_networks.serve_forever, daemon=True).start()
        self.addCleanup(self.server_networks.server_close)
        self.addCleanup(self.server_networks.shutdown)
        self.url = f"http://127.0.0.1:{self.server_networks.server_port}"

    def test_ip_and_local_names_need_no_token(self):
        for name in ("deniss-mac-mini.local:8793", "192.168.0.133:8793", "[fe80::1]:8793"):
            self.assertEqual(self.call("/api/board", headers={"Host": name})[0], 200, name)
        self.assertEqual(self.call("/mcp?worker=lan", {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                   headers={"Host": "deniss-mac-mini.local:8793"})[0], 200)

    def test_rebound_domain_names_are_refused(self):
        self.assertEqual(self.call("/api/board", headers={"Host": "rebind.attacker.example:8793"})[0], 401)
        self.assertEqual(self.call("/api/items", {"title": "x"}, headers={"Host": "192.168.0.133:8793",
                                                                          "Origin": "http://rebind.attacker.example:8793"})[0], 403)

    def test_networks_are_validated(self):
        with self.assertRaises(BoardError):
            make_server(self.board, 0, self.root / "w3", host="0.0.0.0", networks=["0.0.0.0/0"])
        with self.assertRaises(BoardError):
            make_server(self.board, 0, self.root / "w3", host="0.0.0.0", networks=["not-a-network"])


class HostOwnName(Host):
    token = TOKEN

    def test_this_machine_may_use_its_local_name_without_the_token(self):
        # On the host, Deniss-Mac-mini.local resolves to 127.0.0.1.
        self.assertEqual(self.call("/api/board", headers={"Host": "deniss-mac-mini.local:8793"})[0], 200)
        self.assertEqual(self.call("/api/board", headers={"Host": "rebind.attacker.example:8793"})[0], 401)


class SetupPages(Host):
    token = TOKEN

    def test_steps_adapt_to_the_visitor_and_never_include_the_token(self):
        code, steps = self.call("/setup.md", headers={"Host": "board-host.lan:1"})
        self.assertEqual(code, 200)
        text = steps.decode()
        self.assertIn("BOARD_TOKEN", text)
        self.assertIn("/mcp?worker=HANDLE", text)
        self.assertNotIn(TOKEN, text)
        local = self.call("/setup.md")[1].decode()
        self.assertIn(f'aiboard "http://127.0.0.1:{self.port}/mcp?worker=HANDLE"', local)
        self.assertNotIn("Authorization", local)
        code, page = self.call("/connect", headers={"Host": "board-host.lan:1"})
        self.assertEqual(code, 200)
        self.assertNotIn(TOKEN, page.decode())
        self.assertIn("/connect", self.call("/login", headers={"Host": "board-host.lan:1"})[1].decode())


class MCPRelay(Host):
    def relay_call(self, primary, backup=None):
        import os
        import subprocess

        worker = "/mcp?worker=relay-agent"
        args = [sys.executable, "-m", "issue_lab.mcp_relay", primary + worker]
        if backup:
            args += ["--backup", backup + worker]
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "add_note", "arguments": {
                    "project": "hub", "id": "TASK-1", "text": "From the relay"}}}
        run = subprocess.run(args, input=json.dumps(call) + "\n", text=True, capture_output=True,
                             env={**os.environ, "BOARD_TOKEN": "", "BOARD_TOKEN_FILE": ""},
                             timeout=20, check=True)
        return json.loads(run.stdout)["result"]

    def test_unreachable_host_and_successful_backup(self):
        import socket

        with socket.socket() as offline:
            offline.bind(("127.0.0.1", 0))
            primary = f"http://127.0.0.1:{offline.getsockname()[1]}"
            failure = self.relay_call(primary)
            self.assertTrue(failure["isError"])
            self.assertIn(primary, failure["content"][0]["text"])
            self.assertNotIn("relay-agent", failure["content"][0]["text"])
            success = self.relay_call(primary, self.url)
        self.assertEqual(success["structuredContent"]["id"], "TASK-1")
        self.assertEqual([note["text"] for note in self.board.item("TASK-1")["notes"]], ["From the relay"])

    def test_http_failure_does_not_send_a_second_write(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Unavailable(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(503)
                self.end_headers()

            def log_message(self, *_):
                pass

        with HTTPServer(("127.0.0.1", 0), Unavailable) as server:
            server.timeout = 5
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            primary = f"http://127.0.0.1:{server.server_port}"
            failure = self.relay_call(primary, self.url)
            thread.join(5)
        self.assertTrue(failure["isError"])
        self.assertIn(primary, failure["content"][0]["text"])
        self.assertEqual(self.board.item("TASK-1")["notes"], [])
