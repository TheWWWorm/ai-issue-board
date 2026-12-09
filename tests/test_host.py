import importlib.util
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if os.name == "nt":
    raise unittest.SkipTest("deploy/host.py manages macOS launchd hosts")

spec = importlib.util.spec_from_file_location("host", Path(__file__).parent.parent / "deploy" / "host.py")
host_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host_module)


def git(cwd, *argv):
    return subprocess.run(["git", "-C", str(cwd), *argv], check=True, capture_output=True, text=True).stdout.strip()


class SafeUpdates(unittest.TestCase):
    """The updater only moves forward, skips commits that failed, and rolls back unhealthy releases."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.origin = root / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        git(self.origin, "config", "user.email", "t@example.invalid")
        git(self.origin, "config", "user.name", "Test")
        self.first = self.commit("first")
        self.host = host_module.Host(root / "home")
        self.host.home.mkdir()
        self.host.save(self.host.config_path, {"repository": str(self.origin), "python": "python3", "node_bin": "/usr/bin"})
        git(root, "clone", "-q", str(self.origin), str(self.host.repo))
        self.prepared = []
        self.health = [True]

        def prepare(commit):
            self.prepared.append(commit)
            target = self.host.releases / commit
            (target / "deploy").mkdir(parents=True, exist_ok=True)
            (target / ".release-ok").write_text("ok")
            (target / "deploy" / "host.py").write_text(f"# updater from {commit}\n")
            return target

        for name, value in {"prepare": prepare, "restart": lambda whole=False: None,
                            "healthy": lambda seconds=45: self.health.pop(0) if self.health else True}.items():
            patcher = mock.patch.object(self.host, name, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def commit(self, name):
        (self.origin / name).write_text(name)
        git(self.origin, "add", name)
        git(self.origin, "commit", "-q", "-m", name)
        return git(self.origin, "rev-parse", "HEAD")

    def test_forward_update_switches_and_keeps_a_backup(self):
        (self.host.data / "workspace").mkdir(parents=True)
        (self.host.data / "workspace" / "note.txt").write_text("kept")
        self.assertEqual(self.host.update(), 0)
        self.assertEqual(self.host.running(), self.first)
        second = self.commit("second")
        self.assertEqual(self.host.update(), 0)
        self.assertEqual((self.host.running(), self.host.state()["previous"]), (second, self.first))
        self.assertTrue(any((b / "workspace" / "note.txt").exists() for b in self.host.backups.iterdir()))
        self.assertEqual(self.host.update(), 0)
        self.assertEqual(self.prepared, [self.first, second])

    def test_scheduled_backup_runs_without_a_release_and_includes_registered_projects(self):
        self.assertEqual(self.host.update(), 0)
        first = self.host.snapshots()[0]
        self.assertEqual(self.host.update(), 0)
        self.assertEqual(self.host.snapshots(), [first])
        os.utime(first, (0, 0))

        project = self.origin / ".issue-board"
        project.mkdir()
        (project / "board.json").write_text('{"schema": 1}')
        workspace = self.host.data / "workspace"
        workspace.mkdir(parents=True)
        with sqlite3.connect(workspace / "workspace.sqlite3") as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE projects (root TEXT)")
            db.execute("INSERT INTO projects VALUES (?)", (str(self.origin),))
            db.commit()
            self.assertEqual(self.host.update(), 0)
        daily = self.host.snapshots()[-1]
        self.assertTrue(daily.name.endswith("-daily"))
        self.assertEqual((daily / "projects" / "0-origin" / "board.json").read_text(), '{"schema": 1}')
        self.assertEqual(json.loads((daily / "projects" / "paths.json").read_text()), {"0-origin": str(project.resolve())})
        with sqlite3.connect(daily / "workspace" / "workspace.sqlite3") as db:
            self.assertEqual(db.execute("SELECT root FROM projects").fetchone()[0], str(self.origin))
        self.assertEqual(self.prepared, [self.first])

    def test_rewritten_history_is_refused(self):
        self.host.update()
        self.commit("second")
        self.host.update()
        git(self.origin, "reset", "-q", "--hard", self.first)
        self.commit("other")
        self.assertEqual(self.host.update(), 1)
        self.assertNotEqual(self.host.running(), git(self.origin, "rev-parse", "HEAD"))

    def test_unhealthy_release_rolls_back_and_is_not_retried(self):
        self.host.update()
        bad = self.commit("bad")
        self.health = [False, True]
        self.assertEqual(self.host.update(), 1)
        self.assertEqual(self.host.running(), self.first)
        self.assertIn(bad, self.host.state()["bad"])
        self.assertEqual(self.host.update(), 0)
        self.assertEqual(self.prepared.count(bad), 1)

    def test_failed_build_is_rejected_without_switching(self):
        self.host.update()
        broken = self.commit("broken")
        with mock.patch.object(self.host, "prepare", side_effect=RuntimeError("npm test failed")):
            self.assertEqual(self.host.update(), 1)
        self.assertEqual(self.host.running(), self.first)
        self.assertEqual(json.loads(self.host.state_path.read_text())["bad"], [broken])


if __name__ == "__main__":
    unittest.main()


class UpdaterRefresh(SafeUpdates):
    def test_healthy_release_brings_its_updater_and_broken_ones_do_not(self):
        self.host.update()
        updater = self.host.home / "bin" / "host.py"
        self.assertEqual(updater.read_text(), f"# updater from {self.first}\n")
        bad = self.commit("bad")
        self.health = [False, True]
        self.host.update()
        self.assertEqual(updater.read_text(), f"# updater from {self.first}\n")
        good = self.commit("good")
        self.host.update()
        self.assertEqual(updater.read_text(), f"# updater from {good}\n")
        self.assertEqual((self.host.home / "bin" / "host.py.prev").read_text(), f"# updater from {self.first}\n")
        self.assertNotEqual(bad, good)


class BootRestart(unittest.TestCase):
    """Without a login session the updater stops only its own server process."""

    def test_only_the_board_server_is_signalled(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(home, ignore_errors=True))
        host = host_module.Host(home)
        host.save(host.config_path, {"port": 8793, "python": "python3", "node_bin": "/usr/bin"})
        outputs = {
            "launchctl": (113, ""),
            "lsof": (0, "828\n4242\n"),
            ("ps", "828"): (0, "/System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow\n"),
            ("ps", "4242"): (0, f"/opt/homebrew/bin/python3.12 {host.home}/current/board.py --project {host.home}/data/hub serve --port 8793\n"),
        }

        def run(*argv, **kwargs):
            key = ("ps", argv[-1]) if argv[0] == "ps" else argv[0]
            code, out = outputs[key]
            if argv[0] == "lsof":
                self.assertIn("-a", argv)
            return subprocess.CompletedProcess(argv, code, out, "")

        signalled = []
        with mock.patch.object(host, "run", side_effect=run), \
                mock.patch.object(host_module.os, "kill", side_effect=lambda pid, sig: signalled.append((pid, sig)) if sig else None), \
                mock.patch.object(host, "alive", return_value=False):
            host.restart()
        self.assertEqual(signalled, [(4242, 15)])

    def test_switching_releases_leaves_the_supervisor_and_its_workers_running(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(home, ignore_errors=True))
        host = host_module.Host(home)
        host.save(host.config_path, {"port": 8793, "python": "python3", "node_bin": "/usr/bin"})
        supervisor = f"/opt/homebrew/bin/python3.12 {host.home}/bin/host.py --home {host.home} run\n"
        outputs = {
            "launchctl": (0, ""),
            "lsof": (0, "4242\n"),
            ("ps", "-p", "4242", "ppid="): (0, "4000\n"),
            ("ps", "-p", "4000", "ppid="): (0, "1\n"),
            ("ps", "-p", "4242", "command="): (0, f"python3 {host.home}/current/board.py serve --port 8793\n"),
            ("ps", "-p", "4000", "command="): (0, supervisor),
        }
        calls = []

        def run(*argv, **kwargs):
            calls.append(argv[0])
            key = ("ps", "-p", argv[-1], argv[2]) if argv[0] == "ps" else argv[0]
            code, out = outputs[key]
            return subprocess.CompletedProcess(argv, code, out, "")

        def restart(**kwargs):
            signalled, calls[:] = [], []
            with mock.patch.object(host, "run", side_effect=run), \
                    mock.patch.object(host_module.os, "kill", side_effect=lambda pid, sig: signalled.append(pid) if sig else None), \
                    mock.patch.object(host, "alive", return_value=False):
                host.restart(**kwargs)
            return signalled
        self.assertEqual(restart(), [4242])
        self.assertNotIn("launchctl", calls)  # a kickstart would restart the supervisor and stop its workers mid-task
        self.assertEqual(restart(whole=True), [])  # the login agent restarts as a whole through launchd
        outputs["launchctl"] = (113, "")
        self.assertEqual(sorted(restart(whole=True)), [4000, 4242])


class Supervisor(unittest.TestCase):
    """host.py run keeps the server and configured workers running, following config.json and the release."""

    FAKE = "import os, sys, time, pathlib\npathlib.Path(os.environ['TRACE']).open('a').write(pathlib.Path(os.path.realpath(__file__)).parent.name + ' ' + ' '.join(sys.argv[1:4]) + '\\n')\ntime.sleep(600)\n"

    def test_the_server_gets_its_own_secrets_and_starts_without_a_missing_one(self):
        import os
        import sys
        import time
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(home, ignore_errors=True))
        (home / "releases" / "one").mkdir(parents=True)
        (home / "releases" / "one" / "board.py").write_text(
            "import os, pathlib, time\npathlib.Path(os.environ['TRACE']).open('a').write("
            "os.environ.get('BOARD_RECORDS_GITHUB_TOKEN', '-') + ' ' + os.environ.get('OTHER', '-') + '\\n')\ntime.sleep(600)\n")
        (home / "current").symlink_to(home / "releases" / "one")
        trace, secret = home / "trace.txt", home / "records-token"
        secret.write_text("read-only\n")
        host = host_module.Host(home)
        host.save(host.config_path, {"python": sys.executable, "node_bin": str(Path(sys.executable).parent), "port": 1,
                                     "server_secrets": {"BOARD_RECORDS_GITHUB_TOKEN": str(secret),
                                                        "OTHER": str(home / "missing")}})
        proc = subprocess.Popen([sys.executable, str(Path(host_module.__file__)), "--home", str(home), "run"],
                                env={**os.environ, "TRACE": str(trace)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (trace.exists() and trace.read_text()):
            time.sleep(0.2)
        self.assertEqual(trace.read_text().splitlines(), ["read-only -"])
        proc.terminate()
        self.assertEqual(proc.wait(20), 0)

    def test_children_follow_config_and_release(self):
        import os
        import sys
        import time
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(home, ignore_errors=True))
        for release in ("one", "two"):
            (home / "releases" / release).mkdir(parents=True)
            (home / "releases" / release / "board.py").write_text(self.FAKE)
        (home / "current").symlink_to(home / "releases" / "one")
        trace = home / "trace.txt"
        config = {"python": sys.executable, "node_bin": str(Path(sys.executable).parent), "port": 1}
        host = host_module.Host(home)
        host.save(host.config_path, config)
        env = {**os.environ, "TRACE": str(trace)}
        proc = subprocess.Popen([sys.executable, str(Path(host_module.__file__)), "--home", str(home), "run"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())

        def lines(count):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                found = trace.read_text().splitlines() if trace.exists() else []
                if len(found) >= count:
                    return found
                time.sleep(0.2)
            self.fail(f"expected {count} starts, saw {trace.read_text() if trace.exists() else 'none'}")

        self.assertEqual(lines(1), ["one --project " + str(host.home / "data" / "hub") + " serve"])
        host.save(host.config_path, {**config, "workers": [{"worker": "board-dev", "args": ["maintain", "--once"]}]})
        self.assertEqual(lines(2)[1], "one team --url http://127.0.0.1:1")
        secret = home / "secret.txt"
        host.save(host.config_path, {**config, "workers": [
            {"worker": "board-dev", "args": ["maintain", "--once"]},
            {"worker": "needs-key", "args": ["listen"], "secrets": {"TRACE_SECRET": str(secret)}}]})
        time.sleep(2)
        self.assertEqual(len(trace.read_text().splitlines()), 2)  # waits for its secret file
        secret.write_text("value\n")
        self.assertEqual(lines(3)[2], "one team --url http://127.0.0.1:1")
        host.save(host.config_path, {**config, "workers": [{"worker": "board-dev", "args": ["maintain", "--once"]}]})
        link = home / "current.tmp"
        link.symlink_to(home / "releases" / "two")
        os.replace(link, home / "current")
        # Only the server follows the release at once; workers restart themselves between tasks.
        self.assertEqual(lines(4)[3].split()[:2], ["two", "--project"])
        time.sleep(2)
        self.assertEqual(len(trace.read_text().splitlines()), 4)
        proc.terminate()
        self.assertEqual(proc.wait(20), 0)
