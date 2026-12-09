#!/usr/bin/env python3
"""Run AI Issue Board as a always-on macOS host that updates itself safely from GitHub.

Layout under the host home (default ~/AIBoard):

  repo/                 clone of the GitHub repository; releases are worktrees of it
  releases/<commit>/    one built and tested checkout per deployed commit
  current -> releases/<commit>   what the service runs
  data/hub/             startup project      data/workspace/  shared workspace, chat, commands
  token                 shared access token for other machines (mode 600)
  backups/              daily and pre-switch data snapshots
  logs/                 service and updater logs
  state.json            current, previous and rejected commits
  bin/host.py           the copy of this script that launchd runs

An update only moves forward: the new commit must descend from the running one.
It is built and tested in its own directory before the service switches to it,
and the previous release is restored if the restarted host does not answer.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import plistlib
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

LABEL = "com.ai-issue-board"
HOST_LABEL, UPDATE_LABEL, AGENT_LABEL, BONJOUR_LABEL = (LABEL + ".host", LABEL + ".update", LABEL + ".agent",
                                                       LABEL + ".bonjour")
SERVICES = (HOST_LABEL, UPDATE_LABEL, BONJOUR_LABEL)
LAUNCH = Path.home() / "Library" / "LaunchAgents"
DAEMONS = Path("/Library/LaunchDaemons")
DEFAULTS = {"repository": "https://github.com/TheWWWorm/ai-issue-board.git", "branch": "main", "port": 8793,
            "listen": "0.0.0.0", "interval_minutes": 10, "browser_tests": False, "keep_releases": 3, "allow_networks": []}


def log(message: str) -> None:
    print(f"{datetime.datetime.now().isoformat(timespec='seconds')} {message}", flush=True)


class Host:
    def __init__(self, home: Path):
        self.home = home.expanduser().resolve()
        self.repo, self.releases, self.current = self.home / "repo", self.home / "releases", self.home / "current"
        self.data, self.logs, self.backups = self.home / "data", self.home / "logs", self.home / "backups"
        self.config_path, self.state_path = self.home / "config.json", self.home / "state.json"

    # -- persistent settings ---------------------------------------------------
    def config(self) -> dict:
        saved = json.loads(self.config_path.read_text()) if self.config_path.exists() else {}
        return {**DEFAULTS, **saved}

    def state(self) -> dict:
        return json.loads(self.state_path.read_text()) if self.state_path.exists() else {"bad": []}

    def save(self, path: Path, value: dict) -> None:
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(value, indent=2) + "\n")
        os.replace(temp, path)

    # -- tools -----------------------------------------------------------------
    def env(self) -> dict:
        cfg = self.config()
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([cfg["node_bin"], str(Path(cfg["python"]).parent), "/opt/homebrew/bin",
                                       "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        env["PYTHON"] = cfg["python"]
        env.pop("BOARD_TOKEN", None)
        return env

    def run(self, *argv, cwd=None, check=True, quiet=False) -> subprocess.CompletedProcess:
        if not quiet:
            log("$ " + " ".join(map(str, argv)))
        result = subprocess.run(list(map(str, argv)), cwd=cwd, env=self.env() if self.config_path.exists() else None,
                                capture_output=True, text=True)
        if check and result.returncode:
            raise RuntimeError(f"{argv[0]} {argv[1] if len(argv) > 1 else ''} failed ({result.returncode}):\n"
                               + (result.stdout[-4000:] + result.stderr[-4000:]).strip())
        return result

    def git(self, *argv, check=True) -> str:
        return self.run("git", "-C", self.repo, *argv, check=check, quiet=True).stdout.strip()

    def ancestor(self, older: str, newer: str) -> bool:
        return self.run("git", "-C", self.repo, "merge-base", "--is-ancestor", older, newer, check=False, quiet=True).returncode == 0

    # -- releases --------------------------------------------------------------
    def running(self) -> str | None:
        return self.current.resolve().name if self.current.is_symlink() else None

    def prepare(self, commit: str) -> Path:
        """Check out, build and test a commit in its own directory."""
        cfg = self.config()
        target = self.releases / commit
        if (target / ".release-ok").exists():
            return target
        if target.exists():
            self.run("git", "-C", self.repo, "worktree", "remove", "--force", target, check=False)
            shutil.rmtree(target, ignore_errors=True)
        self.git("worktree", "prune")
        self.releases.mkdir(parents=True, exist_ok=True)
        self.run("git", "-C", self.repo, "worktree", "add", "--detach", target, commit)
        self.run("npm", "ci", "--no-audit", "--no-fund", cwd=target)
        self.run("npm", "run", "build", cwd=target)
        self.run("npm", "test", cwd=target)
        if cfg["browser_tests"]:
            self.run("npx", "playwright", "install", "chromium", cwd=target)
            self.run("npm", "run", "test:browser", cwd=target)
        (target / ".release-ok").write_text(datetime.datetime.now().isoformat() + "\n")
        return target

    def backup(self, label: str) -> Path:
        """Consistent copy of all host data: SQLite through its backup API, other files as they are."""
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        destination = self.backups / f"{stamp}-{label[:12]}"
        self.backups.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.backups, prefix=".partial-") as temp:
            staged = Path(temp)
            self.copy_data(self.data, staged)
            roots = {Path(project).expanduser().resolve() for project in self.config().get("projects", [])}
            registry = staged / "workspace" / "workspace.sqlite3"
            if registry.is_file():
                with contextlib.closing(sqlite3.connect(registry)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='projects'").fetchone():
                        roots.update(Path(row[0]).resolve() for row in db.execute("SELECT root FROM projects"))
            project_paths = {}
            for index, project in enumerate(sorted(roots)):
                if project.is_relative_to(self.data):
                    continue
                folder = project / ".issue-board"
                legacy = project / "tools" / "issue_board"
                if (legacy / "sources.json").is_file() and not (folder / "sources.json").is_file():
                    folder = legacy
                if folder.is_dir():
                    name = f"{index}-{project.name}"
                    self.copy_data(folder, staged / "projects" / name)
                    project_paths[name] = str(folder)
            if project_paths:
                (staged / "projects").mkdir(exist_ok=True)
                self.save(staged / "projects" / "paths.json", project_paths)
            staged.rename(destination)
        snapshots = self.snapshots()
        for old in snapshots[:-20]:
            shutil.rmtree(old, ignore_errors=True)
        return destination

    @staticmethod
    def copy_data(root: Path, target: Path) -> None:
        for source in root.rglob("*"):
            if (not source.is_file()
                    or re.search(r"(?:\.sqlite3-(wal|shm|journal)|\.[0-9a-f]{32}\.tmp)$", source.name)):
                continue
            copy = target / source.relative_to(root)
            copy.parent.mkdir(parents=True, exist_ok=True)
            if source.suffix == ".sqlite3":
                with contextlib.closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src, \
                     contextlib.closing(sqlite3.connect(copy)) as dst:
                    src.backup(dst)
            else:
                shutil.copy2(source, copy)

    def snapshots(self) -> list[Path]:
        return sorted(path for path in self.backups.glob("[0-9]*") if path.is_dir())

    def backup_if_due(self) -> None:
        snapshots = self.snapshots()
        if not snapshots or time.time() - snapshots[-1].stat().st_mtime >= 24 * 60 * 60:
            log(f"saved scheduled backup to {self.backup('daily')}")

    def point(self, commit: str) -> None:
        link = self.home / "current.tmp"
        with contextlib.suppress(FileNotFoundError):
            link.unlink()
        link.symlink_to(self.releases / commit)
        os.replace(link, self.current)

    def restart(self, whole: bool = False) -> None:
        """Restart the board server onto the new `current`. Its supervisor starts it again at once, and the
        workers it runs keep going: they finish their task and move to the new release by themselves.
        With whole=True (a new updater was adopted) the supervisor itself restarts, through launchd."""
        if whole and self.run("launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{HOST_LABEL}",
                              check=False, quiet=True).returncode == 0:
            return
        # A boot daemon cannot be kickstarted without root: stop our own processes and let the
        # supervisor (or, for the supervisor, launchd's KeepAlive) start them again.
        pids = self.server_pids(supervisor=whole)
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, 15)
        deadline = time.monotonic() + 15
        while pids and time.monotonic() < deadline:
            pids = [pid for pid in pids if self.alive(pid)]
            time.sleep(0.3)

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def server_pids(self, supervisor: bool = True) -> list:
        """Processes of this user listening on the board port whose command line is this host's board server,
        and with supervisor=True the `host.py run` process above it."""
        port = self.config()["port"]
        # -a: all conditions must hold (lsof ORs them otherwise and would list every process we own).
        listed = self.run("lsof", "-a", "-t", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-u", str(os.getuid()),
                          check=False, quiet=True).stdout.split()
        # The supervisor's parent of the listening server, which launchd restarts with the current bin/host.py.
        for pid in list(listed):
            parent = self.run("ps", "-o", "ppid=", "-p", pid, check=False, quiet=True).stdout.strip()
            if parent.isdigit() and parent != "1":
                listed.append(parent)
        mine = []
        for pid in {int(p) for p in listed if p.isdigit()}:
            command = self.run("ps", "-o", "command=", "-p", str(pid), check=False, quiet=True).stdout
            serving = "board.py" in command and " serve " in command
            supervising = supervisor and "host.py" in command and command.rstrip().endswith(" run")
            if (serving or supervising) and str(self.home) in command:
                mine.append(pid)
        return sorted(mine)

    def healthy(self, seconds: float = 45) -> bool:
        cfg = self.config()
        port = cfg["port"]
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if "access_file" in cfg:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
                        return response.status == 200
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/rev", timeout=5) as r1, \
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r2:
                    if r1.status == 200 and r2.status == 200:
                        return True
            except OSError:
                pass
            time.sleep(1.5)
        return False

    def switch(self, commit: str) -> bool:
        state = self.state()
        previous = self.running()
        self.backup(previous or "initial")
        self.point(commit)
        self.restart()
        if self.healthy():
            state.update(current=commit, previous=previous, switched=datetime.datetime.now().isoformat())
            self.save(self.state_path, state)
            log(f"running {commit[:12]}")
            return True
        log(f"{commit[:12]} did not answer after restart")
        if previous:
            self.point(previous)
            self.restart()
            log(f"rolled back to {previous[:12]}: " + ("healthy" if self.healthy() else "STILL NOT ANSWERING"))
        state.setdefault("bad", []).append(commit)
        self.save(self.state_path, state)
        return False

    def prune(self) -> None:
        keep = {self.running(), self.state().get("previous")}
        releases = sorted((p for p in self.releases.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in releases[self.config()["keep_releases"]:]:
            if old.name not in keep:
                self.run("git", "-C", self.repo, "worktree", "remove", "--force", old, check=False)
                shutil.rmtree(old, ignore_errors=True)
        self.git("worktree", "prune")

    # -- commands --------------------------------------------------------------
    @contextlib.contextmanager
    def locked(self):
        self.home.mkdir(parents=True, exist_ok=True)
        with (self.home / "update.lock").open("a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("another update is running")
                raise SystemExit(0)
            yield

    def update(self, ref: str | None = None, force: bool = False) -> int:
        with self.locked():
            cfg = self.config()
            if self.running():
                self.backup_if_due()
            self.git("fetch", "--prune", "origin", f"+refs/heads/{cfg['branch']}:refs/remotes/origin/{cfg['branch']}")
            commit = self.git("rev-parse", "--verify", (ref or f"origin/{cfg['branch']}") + "^{commit}")
            running, state = self.running(), self.state()
            if commit == running:
                log(f"up to date at {commit[:12]}")
                return 0
            if commit in state.get("bad", []) and not force:
                log(f"skipping {commit[:12]}: it failed before (use update --force to retry)")
                return 0
            if running and not force:
                if self.ancestor(commit, running):
                    log(f"running {running[:12]} already contains {commit[:12]}")
                    return 0
                if not self.ancestor(running, commit):
                    log(f"refusing {commit[:12]}: it does not build on the running {running[:12]} (history rewritten?)")
                    return 1
            log(f"preparing {commit[:12]} " + self.git("log", "-1", "--format=%s", commit))
            try:
                self.prepare(commit)
            except RuntimeError as error:
                log(f"rejected {commit[:12]}: {error}")
                state.setdefault("bad", []).append(commit)
                self.save(self.state_path, state)
                return 1
            ok = self.switch(commit)
            if ok and self.refresh_updater(commit):
                self.restart(whole=True)  # start the supervisor from the adopted copy
                if not self.healthy():
                    log("the adopted updater did not bring the host back; restoring the previous copy")
                    shutil.copy2(self.home / "bin" / "host.py.prev", self.home / "bin" / "host.py")
                    self.restart(whole=True)
                    ok = self.healthy()
            self.prune()
            return 0 if ok else 1

    def refresh_updater(self, commit: str) -> bool:
        """Adopt the updater from a release that passed its tests and health check (no sudo needed later).

        launchd only ever starts bin/host.py, so fixes to the updater and service arguments arrive
        with normal updates. The replaced copy stays as bin/host.py.prev."""
        source, target = self.releases / commit / "deploy" / "host.py", self.home / "bin" / "host.py"
        if not source.exists() or (target.exists() and target.read_bytes() == source.read_bytes()):
            return False
        check = self.run(self.config()["python"], "-c", "import ast,sys; ast.parse(open(sys.argv[1]).read())", source,
                         check=False, quiet=True)
        if check.returncode:
            log(f"kept the current updater: {source} does not parse")
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.copy2(target, target.with_suffix(".py.prev"))
        temp = target.with_suffix(".tmp")
        shutil.copy2(source, temp)
        os.replace(temp, target)
        log(f"updater refreshed from {commit[:12]}")
        return True

    def rollback(self) -> int:
        with self.locked():
            previous = self.state().get("previous")
            if not previous or not (self.releases / previous / ".release-ok").exists():
                log("no previous release to return to")
                return 1
            running = self.running()
            ok = self.switch(previous)
            if ok and running:
                state = self.state()
                state.setdefault("bad", []).append(running)
                self.save(self.state_path, state)
            return 0 if ok else 1

    def serve_argv(self) -> list:
        cfg = self.config()
        argv = [cfg["python"], str(self.current / "board.py"), "--project", str(self.data / "hub"), "serve",
                "--host", cfg["listen"], "--port", str(cfg["port"]), "--workspace", str(self.data / "workspace")]
        if "access_file" in cfg:
            argv += ["--access-file", str(Path(str(cfg["access_file"])).expanduser())]
        else:
            argv += ["--token-file", str(self.home / "token")]
            for network in cfg.get("allow_networks", []):
                argv += ["--allow-network", network]
        for project in cfg.get("projects", []):
            argv += ["--with-project", project]
        return argv

    def worker_argv(self, worker: dict) -> list:
        cfg = self.config()
        return [cfg["python"], str(self.current / "board.py"), "team", "--url", f"http://127.0.0.1:{cfg['port']}",
                "--worker", worker["worker"], *map(str, worker["args"])]

    def supervise(self) -> int:
        """Run the board server and the configured workers; follow config.json and the current release.

        launchd starts only this process, so adding a worker or changing a setting needs no root."""
        import signal
        os.chdir(self.home)
        children: dict = {}  # key -> [argv, process, restart_after]
        stopping = []

        def stop(*_):
            stopping.append(True)

        import threading
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
        release = None
        while not stopping:
            secrets: dict = {}
            try:
                wanted = {"server": self.serve_argv()}
                secrets["server"] = self.config().get("server_secrets", {})
                for worker in self.config().get("workers", []):
                    if worker.get("enabled", True):
                        wanted["worker:" + worker["worker"]] = self.worker_argv(worker)
                        secrets["worker:" + worker["worker"]] = worker.get("secrets", {})
            except (OSError, ValueError, KeyError) as error:
                log(f"config.json unreadable, keeping what runs: {error}")
                wanted = {k: v[0] for k, v in children.items()}
            now_release = os.path.realpath(self.current)
            changed_release = release is not None and now_release != release
            release = now_release
            for key, (argv, proc, _) in list(children.items()):
                # Workers finish their current task and exit by themselves when the release changes.
                if (changed_release and key == "server") or wanted.get(key) != argv:
                    self.end(proc)
                    del children[key]
            for key, argv in wanted.items():
                entry = children.get(key)
                if entry and entry[1] and entry[1].poll() is None:
                    continue
                if entry and entry[1] and entry[1].poll() is not None and entry[2] is None:
                    log(f"{key} exited with {entry[1].returncode}")
                    quick = key == "server" or entry[1].returncode == 0  # a clean exit is a planned restart
                    entry[2] = time.monotonic() + (2 if quick else 30)
                if entry and entry[2] and time.monotonic() < entry[2]:
                    continue
                env = self.env()
                try:
                    # Secrets reach only this process's environment; config.json holds file paths, not values.
                    for name, path in secrets.get(key, {}).items():
                        try:
                            env[name] = Path(path).expanduser().read_text(encoding="utf-8").strip()
                        except OSError as error:
                            if key != "server":
                                raise
                            # The board stays up without it; only what needs the secret (a private record checkout) fails.
                            log(f"server starts without {name}: {error}")
                except OSError as error:
                    if not (entry and entry[1] is None):
                        log(f"{key} waits for its secret: {error}")
                    children[key] = [argv, None, time.monotonic() + 5]
                    continue
                out = None
                if key != "server":
                    self.logs.mkdir(parents=True, exist_ok=True)
                    out = open(self.logs / f"{key.replace(':', '-')}.log", "a")
                log(f"starting {key}")
                proc = subprocess.Popen(argv, env=env, stdout=out, stderr=subprocess.STDOUT if out else None,
                                        cwd=self.home)
                children[key] = [argv, proc, None]
            time.sleep(1)
        for _, proc, _ in children.values():
            self.end(proc)
        return 0

    @staticmethod
    def end(proc) -> None:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()

    def status(self) -> int:
        state, cfg = self.state(), self.config()
        print(json.dumps({"home": str(self.home), "running": self.running(), "previous": state.get("previous"),
                          "rejected": state.get("bad", []), "port": cfg["port"], "listen": cfg["listen"],
                          "healthy": self.healthy(3)}, indent=2))
        return 0


# -- installation ---------------------------------------------------------------
def find_python() -> str:
    for candidate in ("/opt/homebrew/bin/python3.13", "/opt/homebrew/bin/python3.12", "/opt/homebrew/bin/python3.11",
                      "/opt/homebrew/bin/python3", "/usr/local/bin/python3", sys.executable):
        if Path(candidate).exists() and subprocess.run([candidate, "-c", "import sys;sys.exit(sys.version_info < (3, 10))"]).returncode == 0:
            return candidate
    raise SystemExit("Install Python 3.10 or newer (brew install python@3.12)")


def find_node() -> str:
    def version(bin_dir: Path):
        try:
            out = subprocess.run([bin_dir / "node", "--version"], capture_output=True, text=True).stdout
            return tuple(int(x) for x in out.strip().lstrip("v").split("."))
        except (OSError, ValueError):
            return (0,)

    def supported(v):  # ^22.22.3 || ^24.15.0 || >=26
        return (v[0] == 22 and v >= (22, 22, 3)) or (v[0] == 24 and v >= (24, 15, 0)) or v[0] >= 26

    dirs = sorted((Path.home() / ".nvm" / "versions" / "node").glob("v*/bin")) + [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    found = sorted((version(d), d) for d in dirs if (d / "node").exists() and supported(version(d)))
    if not found:
        raise SystemExit("Install Node.js 24.15+ (for example: nvm install 24)")
    return str(found[-1][1])


def write_agent(label: str, argv: list, host: Host, extra: dict, folder: Path = LAUNCH, boot: bool = False) -> Path:
    path = folder / f"{label}.plist"
    host.logs.mkdir(parents=True, exist_ok=True)
    plist = {"Label": label, "ProgramArguments": [str(a) for a in argv],
             "EnvironmentVariables": {"PATH": host.env()["PATH"], "PYTHONUNBUFFERED": "1", "HOME": str(Path.home())},
             "StandardOutPath": str(host.logs / f"{label.rsplit('.', 1)[-1]}.log"),
             "StandardErrorPath": str(host.logs / f"{label.rsplit('.', 1)[-1]}.log"), **extra}
    if boot:  # a system daemon that still runs as this user, without anyone logged in
        import grp
        import pwd
        user = pwd.getpwuid(os.getuid())
        plist.update(UserName=user.pw_name, GroupName=grp.getgrgid(user.pw_gid).gr_name)
    folder.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:
        plistlib.dump(plist, file)
    return path


def services(host: Host, cfg: dict) -> list:
    """(label, argv, launchd keys) for the host, the updater and the Bonjour advertisement."""
    py = cfg["python"]
    # The service starts `host.py run`, which reads config.json, so settings change without editing launchd files.
    serve = [py, host.home / "bin" / "host.py", "--home", host.home, "run"]
    update = [py, host.home / "bin" / "host.py", "--home", host.home, "update"]
    # Shows up as "AI Issue Board" in Bonjour browsers; _aiboard is a subtype agents can look for.
    bonjour = ["/usr/bin/dns-sd", "-R", cfg.get("name", "AI Issue Board"), "_http._tcp,_aiboard", "local", cfg["port"],
               "path=/", "mcp=/mcp", "auth=bearer"]
    return [(HOST_LABEL, serve, {"RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5, "WorkingDirectory": str(host.home)}),
            (UPDATE_LABEL, update, {"StartInterval": int(cfg["interval_minutes"] * 60), "RunAtLoad": False}),
            (BONJOUR_LABEL, bonjour, {"RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30})]


def load(path: Path, label: str) -> None:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
    for attempt in range(20):  # bootout returns before the old job is gone; bootstrap fails with 5 until then
        done = subprocess.run(["launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
        if done.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError(f"launchctl bootstrap {label} failed: {done.stderr.strip()}")


def install(host: Host, args) -> int:
    cfg = host.config()
    for key in ("repository", "branch", "port", "listen", "interval_minutes"):
        if getattr(args, key, None) is not None:
            cfg[key] = getattr(args, key)
    if args.allow_network is not None:
        cfg["allow_networks"] = [n for n in args.allow_network if n]  # --allow-network "" clears the list
    cfg["python"], cfg["node_bin"] = find_python(), find_node()
    host.home.mkdir(parents=True, exist_ok=True)
    host.save(host.config_path, cfg)
    log(f"python {cfg['python']}, node {cfg['node_bin']}")

    if not (host.repo / ".git").exists():
        host.run("git", "clone", cfg["repository"], host.repo)
    if args.seed:
        # Deploy commits that are not on GitHub yet (from a local checkout); later updates still come from GitHub.
        host.run("git", "-C", host.repo, "fetch", Path(args.seed).resolve(), f"+{args.seed_ref}:refs/remotes/seed/head")

    token = host.home / "token"
    if not token.exists():
        token.write_text(secrets.token_urlsafe(32) + "\n")
    token.chmod(0o600)
    hub = host.data / "hub"
    (host.data / "workspace").mkdir(parents=True, exist_ok=True)

    bin_dir = host.home / "bin"
    bin_dir.mkdir(exist_ok=True)
    shutil.copy2(Path(__file__), bin_dir / "host.py")

    py = cfg["python"]
    units = services(host, cfg)
    booting = all((DAEMONS / f"{label}.plist").exists() for label in SERVICES)
    if not booting:
        load(write_agent(HOST_LABEL, units[0][1], host, units[0][2]), HOST_LABEL)

    with host.locked():
        commit = host.git("rev-parse", "--verify", (args.ref or ("seed/head" if args.seed else f"origin/{cfg['branch']}")) + "^{commit}")
        running = host.running()
        if running and running != commit and host.ancestor(commit, running):
            log(f"keeping {running[:12]}: it already contains {commit[:12]}")
            commit = running
        release = host.prepare(commit)
        if not (hub / ".issue-board" / "sources.json").exists():
            host.run(py, release / "board.py", "--project", hub, "init", "--name", "Hub", "--prefix", "HUB")
        if host.running() != commit and not host.switch(commit):
            return 1

    if not booting:
        for label, argv, keys in units[1:]:
            load(write_agent(label, argv, host, keys), label)
    write_boot_script(host, cfg)
    if booting:
        installed = (DAEMONS / f"{HOST_LABEL}.plist").read_bytes()
        if installed != (host.home / "launchd" / f"{HOST_LABEL}.plist").read_bytes():
            log(f"the boot daemons are out of date; update them with:  sudo sh {host.home / 'enable-boot.sh'}")
        else:
            host.restart()
            log("restarted the host with the new settings: " + ("healthy" if host.healthy() else "NOT ANSWERING"))
    if not booting:
        log(f"services start when you log in. To start them at boot without a login, run once:  sudo sh {host.home / 'enable-boot.sh'}")
    log(f"installed: http://{subprocess.run(['scutil', '--get', 'LocalHostName'], capture_output=True, text=True).stdout.strip()}.local:{cfg['port']}/")
    return host.status()


def write_boot_script(host: Host, cfg: dict) -> Path:
    """Daemon definitions plus the one root step that installs them (the user reviews and runs it)."""
    staged = host.home / "launchd"
    for label, argv, keys in services(host, cfg):
        write_agent(label, argv, host, keys, folder=staged, boot=True)
    uid = os.getuid()
    lines = ["#!/bin/sh", "# Run with sudo: moves AI Issue Board from login agents to boot daemons (still running as you).", "set -e"]
    for label in SERVICES:
        lines += [f"launchctl bootout gui/{uid}/{label} 2>/dev/null || true",
                  f"rm -f '{LAUNCH / (label + '.plist')}'",
                  f"launchctl bootout system/{label} 2>/dev/null || true",
                  f"install -m 644 -o root -g wheel '{staged / (label + '.plist')}' '{DAEMONS / (label + '.plist')}'",
                  f"launchctl bootstrap system '{DAEMONS / (label + '.plist')}'"]
    lines.append('echo "AI Issue Board now starts at boot."')
    script = host.home / "enable-boot.sh"
    script.write_text("\n".join(lines) + "\n")
    disable = ["#!/bin/sh", "# Run with sudo: removes the boot daemons; run host.py install afterwards for login agents.", "set -e"]
    for label in SERVICES:
        disable += [f"launchctl bootout system/{label} 2>/dev/null || true", f"rm -f '{DAEMONS / (label + '.plist')}'"]
    (host.home / "disable-boot.sh").write_text("\n".join(disable) + "\n")
    return script


def workers(host: Host, args) -> int:
    """Workers run under the host's supervisor, which follows config.json: no launchd change, no sudo."""
    cfg = json.loads(host.config_path.read_text())
    listed = [w for w in cfg.get("workers", []) if w["worker"] != getattr(args, "name", None)]
    if args.action == "add":
        extra = args.args[1:] if args.args[:1] == ["--"] else args.args
        if not extra:
            raise SystemExit("give the team action and its options after --, for example: -- listen --exec ...")
        listed.append({"worker": args.name, "args": extra})
    if args.action in ("add", "remove"):
        cfg["workers"] = listed
        host.save(host.config_path, cfg)
        log(f"{args.action}ed {args.name}; the supervisor applies it within a few seconds (log: {host.logs / ('worker-' + args.name + '.log')})")
    print(json.dumps(cfg.get("workers", []), indent=2))
    return 0


def uninstall(host: Host, _args) -> int:
    if any((DAEMONS / f"{label}.plist").exists() for label in SERVICES):
        log(f"boot daemons are installed; remove them with: sudo sh {host.home / 'disable-boot.sh'}")
    for label in (AGENT_LABEL, BONJOUR_LABEL, UPDATE_LABEL, HOST_LABEL):
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
        with contextlib.suppress(FileNotFoundError):
            (LAUNCH / f"{label}.plist").unlink()
    log(f"services removed; data kept in {host.home}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--home", type=Path, default=Path(os.environ.get("AIBOARD_HOME", "~/AIBoard")))
    sub = parser.add_subparsers(dest="command", required=True)
    inst = sub.add_parser("install", help="set up data, token and launchd services, then deploy")
    inst.add_argument("--repository")
    inst.add_argument("--branch")
    inst.add_argument("--port", type=int)
    inst.add_argument("--listen", help="address to bind; 0.0.0.0 for the local network, 127.0.0.1 for this Mac only")
    inst.add_argument("--interval-minutes", type=float)
    inst.add_argument("--allow-network", action="append", metavar="CIDR",
                      help='devices on this network connect without the token (repeatable; "" clears)')
    inst.add_argument("--seed", help="local checkout to fetch the first release from (for commits not pushed yet)")
    inst.add_argument("--seed-ref", default="HEAD")
    inst.add_argument("--ref", help="commit or ref to deploy first")
    upd = sub.add_parser("update", help="deploy the newest tested commit from GitHub")
    upd.add_argument("--ref", help="deploy this commit or ref instead of the branch head")
    upd.add_argument("--force", action="store_true", help="retry a rejected commit or allow a non-forward move")
    sub.add_parser("backup", help="take a host data snapshot now")
    sub.add_parser("rollback", help="return to the previous release")
    sub.add_parser("status")
    sub.add_parser("run", help="start the board server with the configured settings (used by launchd)")
    sub.add_parser("restart", help="restart the board server after changing config.json")
    worker = sub.add_parser("worker", help="add, remove or list board workers the host keeps running")
    worker.add_argument("action", choices=("add", "remove", "list"))
    worker.add_argument("name", nargs="?", help="worker handle")
    worker.add_argument("args", nargs=argparse.REMAINDER, help="for add: -- TEAM-ACTION OPTIONS (for example -- maintain ...)")
    sub.add_parser("uninstall", help="remove the launchd services (keeps data)")
    args = parser.parse_args(argv)
    host = Host(args.home)
    try:
        if args.command == "install":
            return install(host, args)
        if args.command == "update":
            return host.update(args.ref, args.force)
        if args.command == "backup":
            with host.locked():
                print(host.backup("manual"))
            return 0
        if args.command == "rollback":
            return host.rollback()
        if args.command == "run":
            return host.supervise()
        if args.command == "restart":
            host.restart()
            return host.status()
        if args.command == "worker":
            if args.action != "list" and not args.name:
                raise SystemExit("name the worker")
            return workers(host, args)
        if args.command == "uninstall":
            return uninstall(host, args)
        return host.status()
    except (RuntimeError, OSError, sqlite3.Error) as error:
        log(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
