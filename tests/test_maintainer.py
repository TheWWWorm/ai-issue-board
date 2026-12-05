import contextlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from issue_lab.boardlib import Board
from issue_lab.cli import main
from issue_lab.server import make_server

AGENT = """import sys, pathlib
task = sys.stdin.read()
if "Do nothing" in task:
    print("Nothing to change: this needs the owner's decision")
else:
    pathlib.Path("CHANGELOG.md").write_text("fixed\\n")
    print("I changed CHANGELOG.md so the greeting reads correctly, and checked it.\\n\\nSubject: Fix the greeting")
"""

# Speaks Claude Code's stream-json format: steps, then a result carrying the summary.
STREAMING_AGENT = """import json, os, pathlib, sys
sys.stdin.read()
root = os.getcwd()
def emit(event):
    print(json.dumps(event), flush=True)
emit({"type": "system", "subtype": "init", "model": "test-model"})
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "Looking at the greeting."},
      {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": root + "/README.md"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "1\\thello\\n2\\t"}]}})
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "npm run lint"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t2", "is_error": True, "content": "not allowed\\nask first"}]}})
pathlib.Path("CHANGELOG.md").write_text("fixed\\n")
pathlib.Path("README.md").write_text("hello again\\n")
emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Edit",
      "input": {"file_path": root + "/CHANGELOG.md", "old_string": "old", "new_string": "fixed"}}]}})
emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "content": "ok"}]}})
emit({"type": "result", "subtype": "success", "num_turns": 3, "duration_ms": 65000, "result": "Changed CHANGELOG.md.\\n\\nSubject: Fix the greeting"})
"""


# Uses the board through the MCP connection the maintainer gives it, as Claude Code would with --mcp-config.
BOARD_AGENT = """import json, pathlib, sys, urllib.request
task = sys.stdin.read()
server = json.loads(pathlib.Path(sys.argv[sys.argv.index("--mcp-config") + 1]).read_text())["mcpServers"]["board"]
call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "create_issue", "arguments": {"project": "project", "title": "Translate the greeting"}}}
request = urllib.request.Request(server["url"], json.dumps(call).encode(), {"Content-Type": "application/json"})
assert not json.load(urllib.request.urlopen(request))["result"].get("isError")
pathlib.Path("CHANGELOG.md").write_text("fixed\\n")
seen = [word for word in ("create_issue", "send_message", "ai-issue-board", "at most 4") if word in task]
print("rules: " + " ".join(seen) + "\\nSubject: Fix the greeting")
"""

# Fixes the issue; asked to resolve a conflict, keeps both sides.
RESOLVING_AGENT = """import pathlib, sys
task = sys.stdin.read()
if "conflicts in" in task:
    assert "<<<<<<< " in pathlib.Path("CHANGELOG.md").read_text()
    pathlib.Path("CHANGELOG.md").write_text("from main\\nfixed\\n")
    print("Keep both changelog lines")
else:
    pathlib.Path("CHANGELOG.md").write_text("fixed\\n")
    print("Subject: Fix the greeting")
"""

PARALLEL_WORKER = """import pathlib, subprocess, sys
seed = pathlib.Path(sys.argv[1])
if not (seed / "CHANGELOG.md").exists():
    (seed / "CHANGELOG.md").write_text("from main\\n")
    for argv in (["add", "CHANGELOG.md"], ["commit", "-qm", "Parallel change"], ["push", "-q", "origin", "main"]):
        subprocess.run(["git", "-C", str(seed), *argv], check=True)
"""


def git(cwd, *argv):
    return subprocess.run(["git", "-C", str(cwd), *argv], check=True, capture_output=True, text=True).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self):
        # Git marks object files read-only, which Windows refuses to delete.
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.origin = root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        seed = root / "seed"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(seed)], check=True, capture_output=True)
        for key, value in (("user.email", "t@example.invalid"), ("user.name", "Test")):
            git(seed, "config", key, value)
        (seed / "README.md").write_text("hello\n")
        git(seed, "add", "README.md")
        git(seed, "commit", "-q", "-m", "start")
        git(seed, "push", "-q", "origin", "main")
        self.seed = seed
        self.board = Board(root / "project")
        server = make_server(self.board, 0, root / "workspace")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.agent = root / "agent.py"
        self.agent.write_text(AGENT)
        self.clone = root / "work" / "clone"
        self.env_patch = unittest.mock.patch.dict("os.environ", {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                                                                 "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def maintain(self, *extra):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = main(["team", "--url", self.url, "--worker", "board-dev", "maintain", "--project", "project",
                         "--repo", str(self.origin), "--clone", str(self.clone), "--exec", f'"{sys.executable}" "{self.agent}"',
                         "--once", *extra])
        return code, err.getvalue()


class MaintainerWorker(Fixture):
    def test_passing_change_is_published_and_the_issue_marked_fixed(self):
        ident = self.board.add_manual("Greeting is wrong", "Fix it", "bug")["id"]
        code, err = self.maintain("--publish", "main", "--check", f'"{sys.executable}" -c "pass"')
        self.assertEqual(code, 0, err)
        item = self.board.item(ident)
        self.assertEqual(item["status"], "fixed")
        self.assertFalse(item.get("worker"))
        self.assertIn("pushed", item["notes"][-2]["text"])
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", "main"), "Fix the greeting")

    def test_failing_check_publishes_nothing(self):
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        before = git(self.origin, "rev-parse", "main")
        self.maintain("--publish", "main", "--check", f'"{sys.executable}" -c "raise SystemExit(1)"')
        self.assertEqual(git(self.origin, "rev-parse", "main"), before)
        item = self.board.item(ident)
        self.assertEqual(item["status"], "new")
        self.assertTrue(any("nothing was published" in n["text"] for n in item["notes"]))

    def test_no_change_is_not_retried_until_someone_responds(self):
        ident = self.board.add_manual("Do nothing yet", "", "feature")["id"]
        self.maintain()
        attempts = sum("Working on this" in n["text"] for n in self.board.item(ident)["notes"])
        self.maintain()
        self.assertEqual(sum("Working on this" in n["text"] for n in self.board.item(ident)["notes"]), attempts)
        self.board.add_note(ident, "Go ahead with option A", "owner")
        self.maintain()
        self.assertEqual(sum("Working on this" in n["text"] for n in self.board.item(ident)["notes"]), attempts + 1)

    def test_push_url_and_key_are_applied_to_the_clone(self):
        key = self.clone.parent.parent / "keys" / "board-dev"
        key.parent.mkdir(parents=True)
        key.write_text("not a real key")
        (key.parent / "known_hosts").write_text("")
        self.board.add_manual("Do nothing yet", "", "feature")
        self.maintain("--push-url", str(self.origin), "--ssh-key", str(key))
        self.assertEqual(git(self.clone, "config", "remote.origin.pushurl"), str(self.origin))
        command = git(self.clone, "config", "core.sshCommand")
        self.assertIn("IdentitiesOnly=yes", command)
        self.assertIn("StrictHostKeyChecking=yes", command)

    def test_edits_left_by_an_interrupted_attempt_do_not_block_the_next(self):
        self.board.add_manual("Do nothing yet", "", "feature")
        self.maintain()
        (self.clone / "README.md").write_text("half-finished edit\n")
        # Meanwhile main changes the same file, so carrying the edit over to the new branch is impossible.
        (self.seed / "README.md").write_text("hello from main\n")
        git(self.seed, "commit", "-q", "-am", "Update README")
        git(self.seed, "push", "-q", "origin", "main")
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        code, err = self.maintain("--publish", "main")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.board.item(ident)["status"], "fixed", self.board.item(ident)["notes"][-2]["text"])
        self.assertEqual(git(self.origin, "show", "main:README.md"), "hello from main")

    def test_a_change_containing_a_secret_is_never_published(self):
        secret = "sk-test-0123456789abcdef0123"
        self.agent.write_text("import os, pathlib, sys\nsys.stdin.read()\n"
                              "pathlib.Path('leak.txt').write_text(os.environ['TRACE_TOKEN'])\nprint('Add notes')\n")
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        before = git(self.origin, "rev-parse", "main")
        with unittest.mock.patch.dict("os.environ", {"TRACE_TOKEN": secret}):
            self.maintain("--publish", "main")
        self.assertEqual(git(self.origin, "rev-parse", "main"), before)
        note = self.board.item(ident)["notes"][-2]["text"]
        self.assertIn("Refused to publish", note)
        self.assertIn("TRACE_TOKEN", note)
        self.assertNotIn(secret, note)

    def test_an_agent_commit_is_recommitted_through_the_checks(self):
        self.agent.write_text("import pathlib, subprocess, sys\nsys.stdin.read()\n"
                              "pathlib.Path('CHANGELOG.md').write_text('fixed\\n')\n"
                              "subprocess.run(['git', 'add', '-A'], check=True)\n"
                              "subprocess.run(['git', 'commit', '-qm', 'agent commit'], check=True)\n"
                              "print('**Subject:** `Fix the greeting`')\n")
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        code, err = self.maintain("--publish", "main", "--check", f'"{sys.executable}" -c "pass"')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.board.item(ident)["status"], "fixed")
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", "main"), "Fix the greeting")
        self.assertEqual(git(self.origin, "show", "main:CHANGELOG.md"), "fixed")

    def test_without_a_subject_line_the_commit_is_named_after_the_issue(self):
        self.agent.write_text("import pathlib, sys\nsys.stdin.read()\npathlib.Path('CHANGELOG.md').write_text('fixed')\n"
                              "print('I added an author filter to MCP list_issues, to GET /api/items and the CLI list')\n")
        self.board.add_manual("Greeting is wrong", "", "bug")
        self.maintain("--publish", "main")
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", "main"), "Greeting is wrong")

    def test_notes_are_added_to_the_agent_rules(self):
        self.agent.write_text("import sys\nprint('Nothing to change: ' + ('SANDBOX-HINT' in sys.stdin.read()) * 'saw the note')\n")
        ident = self.board.add_manual("Do nothing yet", "", "feature")["id"]
        self.maintain("--note", "SANDBOX-HINT: run browser tests without pipes")
        self.assertIn("saw the note", self.board.item(ident)["notes"][-2]["text"])

    def test_the_agent_gets_its_own_board_connection_and_rules_for_working_with_others(self):
        self.agent.write_text(BOARD_AGENT)
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        code, err = self.main_with_board()
        self.assertEqual(code, 0, err)
        notes = self.board.item(ident)["notes"][-2]["text"]
        self.assertIn("rules: create_issue send_message ai-issue-board at most 4", notes)
        follow_up = next(i for i in self.board.select() if i["title"] == "Translate the greeting")
        self.assertEqual(follow_up["author"], "board-dev")
        config = self.clone.parent / f".{self.clone.name}.board-mcp.json"
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertIn("filing_limit=4", config.read_text())

    def main_with_board(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = main(["team", "--url", self.url, "--worker", "board-dev", "maintain", "--project", "project",
                         "--repo", str(self.origin), "--clone", str(self.clone), "--once", "--max-filed", "4",
                         "--exec", f'"{sys.executable}" "{self.agent}" --mcp-config {{board_mcp_config}}'])
        return code, err.getvalue()

    def moving_main(self):
        """A check that, the first time it runs, publishes a conflicting change to main as another worker would."""
        check = self.clone.parent.parent / "parallel.py"
        check.write_text(PARALLEL_WORKER)
        return f'"{sys.executable}" "{check}" "{self.seed}"'

    def test_a_conflict_with_a_parallel_change_is_resolved_by_the_agent(self):
        self.agent.write_text(RESOLVING_AGENT)
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        code, err = self.maintain("--publish", "main", "--check", self.moving_main())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.board.item(ident)["status"], "fixed", self.board.item(ident)["notes"][-2]["text"])
        self.assertEqual(git(self.origin, "show", "main:CHANGELOG.md"), "from main\nfixed")
        self.assertEqual(git(self.origin, "log", "-2", "--format=%s", "main").splitlines(), ["Fix the greeting", "Parallel change"])

    def test_an_unresolved_conflict_publishes_nothing(self):
        self.agent.write_text(RESOLVING_AGENT.replace('pathlib.Path("CHANGELOG.md").write_text("from main\\nfixed\\n")', "pass"))
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        self.maintain("--publish", "main", "--check", self.moving_main())
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", "main"), "Parallel change")
        item = self.board.item(ident)
        self.assertEqual(item["status"], "new")
        self.assertIn("conflict markers are left in CHANGELOG.md", item["notes"][-2]["text"])
        self.assertFalse((self.clone / ".git" / "rebase-merge").exists())

    def test_the_env_file_reaches_only_the_agent_and_its_secrets_are_never_published(self):
        env = self.clone.parent.parent / "worker.env"
        env.write_text("# the worker's own setup\nCLAUDE_CONFIG_DIR=/tmp/worker-home\nCLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-abcdefghijklmnop\n")
        self.agent.write_text("import os, pathlib, sys\nsys.stdin.read()\n"
                              "pathlib.Path('CHANGELOG.md').write_text(os.environ['CLAUDE_CONFIG_DIR'] + ' ' + os.environ['CLAUDE_CODE_OAUTH_TOKEN'])\n"
                              "print('Subject: Record the setup')\n")
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        before = git(self.origin, "rev-parse", "main")
        self.assertNotIn("CLAUDE_CONFIG_DIR", os.environ)
        self.maintain("--publish", "main", "--env-file", str(env))
        self.assertEqual(git(self.origin, "rev-parse", "main"), before)
        note = self.board.item(ident)["notes"][-2]["text"]
        self.assertIn("Refused to publish", note)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", note)
        self.assertNotIn("abcdefghijklmnop", note)

    def test_a_worker_on_another_machine_exits_when_the_host_changes_release(self):
        versions = iter(["v1", "v2"])
        with unittest.mock.patch("issue_lab.server.cli_version", lambda: next(versions, "v2")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = main(["team", "--url", self.url, "--worker", "board-dev", "maintain", "--project", "project",
                             "--repo", str(self.origin), "--clone", str(self.clone), "--exec", "unused", "--follow-host"])
        self.assertEqual(code, 0)
        self.assertIn("a new release is live", err.getvalue())

    def test_local_publish_keeps_commits_in_the_clone(self):
        self.board.add_manual("Greeting is wrong", "", "bug")
        before = git(self.origin, "rev-parse", "main")
        self.maintain()
        self.assertEqual(git(self.origin, "rev-parse", "main"), before)
        self.assertEqual(git(self.clone, "log", "-1", "--format=%s"), "Fix the greeting")


class LiveActivity(Fixture):
    def activity(self):
        import json
        import urllib.request
        with urllib.request.urlopen(self.url + "/p/project/api/team/activity?worker=board-dev") as response:
            return json.load(response)

    def test_streamed_agent_steps_and_checks_reach_the_activity_log(self):
        self.agent.write_text(STREAMING_AGENT)
        ident = self.board.add_manual("Greeting is wrong", "", "bug")["id"]
        code, err = self.maintain("--publish", "main", "--check", f'"{sys.executable}" -c "pass"')
        self.assertEqual(code, 0, err)
        lines = self.activity()
        texts = [line["text"] for line in lines]
        entries = [(line["kind"], line["text"], line["body"]) for line in lines]
        for expected in (("step", f"Picked up {ident}: Greeting is wrong", ""), ("step", "Agent started (test-model)", ""),
                         ("text", "Looking at the greeting.", ""), ("tool", "Read(README.md)", ""),
                         ("result", "Read 2 lines", ""), ("tool", "Bash(npm run lint)", ""),
                         ("error", "not allowed", "ask first"), ("tool", "Update(CHANGELOG.md)", ""),
                         ("result", "Updated CHANGELOG.md with 1 addition and 1 removal", "-old\n+fixed"),
                         ("step", "Agent finished after 3 turns, 1 min 5 s", ""), ("result", "Passed in 0 s", ""),
                         ("step", "All checks passed", ""), ("step", "Committing 2 changed file(s): README.md, CHANGELOG.md", "")):
            self.assertIn(expected, entries)
        self.assertTrue(any(t.startswith(f"{ident}: Done: pushed") for t in texts), texts)
        self.assertTrue(all(line["item"] == ident for line in lines if line["text"] != "Waiting for new issues or commands"))
        # The summary comes from the result event, not from the raw JSON.
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s", "main"), "Fix the greeting")
        self.assertIn("Changed CHANGELOG.md.", self.board.item(ident)["notes"][-2]["text"])

    def test_failing_check_output_is_reported(self):
        self.board.add_manual("Greeting is wrong", "", "bug")
        self.maintain("--publish", "main", "--check", f'"{sys.executable}" -c "print(\'2 tests failed\'); raise SystemExit(1)"')
        failed = [line for line in self.activity() if line["kind"] == "error"]
        self.assertIn("Failed with exit 1", failed[0]["text"])
        self.assertIn("2 tests failed", failed[0]["body"])


class StoppingSafely(Fixture):
    def test_leftover_claims_are_released_on_start(self):
        ident = self.board.add_manual("Do nothing yet", "", "feature")["id"]
        self.board.assign(ident, "board-dev")
        self.maintain()
        item = self.board.item(ident)
        self.assertFalse(item.get("worker"))
        self.assertTrue(any("cut off" in n["text"] for n in item["notes"]))

    def test_stopping_while_the_host_is_away_exits_cleanly(self):
        from types import SimpleNamespace
        from issue_lab.boardlib import BoardError
        from issue_lab.maintainer import Interrupted, Maintainer
        args = SimpleNamespace(project="project", clone=str(self.clone), program="agent", check=[], allow_from="",
                               worker="board-dev", once=False, publish="none", poll=60)
        calls = []

        def request(method, path, body=None):
            calls.append(path)
            if len(calls) > 2:  # joined and released leftovers; then the host goes away
                raise BoardError("Cannot reach board host")
            return {"items": []} if path.endswith("/board") else {}
        worker = Maintainer(args, request)
        with unittest.mock.patch("issue_lab.maintainer.time.sleep", side_effect=Interrupted), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(worker.loop(), 0)

    @unittest.skipIf(os.name == "nt", "Windows cannot deliver a catchable SIGTERM")
    def test_stopping_mid_task_releases_the_claim(self):
        import os
        import signal
        import time
        slow = self.agent.parent / "slow.py"
        slow.write_text("import time; time.sleep(60)")
        ident = self.board.add_manual("Slow work", "", "bug")["id"]
        proc = subprocess.Popen([sys.executable, str(Path(__file__).parent.parent / "board.py"), "team", "--url", self.url,
                                 "--worker", "board-dev", "maintain", "--project", "project", "--repo", str(self.origin),
                                 "--clone", str(self.clone), "--exec", f'"{sys.executable}" "{slow}"'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=os.environ)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not any("Working on this" in n["text"] for n in self.board.item(ident)["notes"]):
            time.sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(20), 0, proc.stderr.read())
        item = self.board.item(ident)
        self.assertFalse(item.get("worker"))
        self.assertIn("Interrupted", item["notes"][-2]["text"])
        self.assertEqual(item["status"], "new")


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
