#!/usr/bin/env python3
"""Run AI Issue Board as a always-on macOS host that updates itself safely from GitHub.

Layout under the host home (default ~/AIBoard):

  repo/                 clone of the GitHub repository; releases are worktrees of it
  releases/<commit>/    one built and tested checkout per deployed commit
  current -> releases/<commit>   what the service runs
  data/hub/             startup project      data/workspace/  shared workspace, chat, commands
  token                 shared access token for other machines (mode 600)
  backups/              data snapshot taken before every switch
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
import time
import urllib.request
from pathlib import Path

LABEL = "com.ai-issue-board"
HOST_LABEL, UPDATE_LABEL, AGENT_LABEL = LABEL + ".host", LABEL + ".update", LABEL + ".agent"
LAUNCH = Path.home() / "Library" / "LaunchAgents"
DEFAULTS = {"repository": "https://github.com/TheWWWorm/ai-issue-board.git", "branch": "main", "port": 8793,
            "listen": "0.0.0.0", "interval_minutes": 10, "browser_tests": False, "keep_releases": 3}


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
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        destination = self.backups / f"{stamp}-{label[:12]}"
        destination.mkdir(parents=True, exist_ok=True)
        for source in self.data.rglob("*"):
            if not source.is_file() or re.search(r"\.sqlite3-(wal|shm|journal)$", source.name):
                continue
            copy = destination / source.relative_to(self.data)
            copy.parent.mkdir(parents=True, exist_ok=True)
            if source.suffix == ".sqlite3":
                with contextlib.closing(sqlite3.connect(source)) as src, contextlib.closing(sqlite3.connect(copy)) as dst:
                    src.backup(dst)
            else:
                shutil.copy2(source, copy)
        snapshots = sorted(p for p in self.backups.iterdir() if p.is_dir())
        for old in snapshots[:-20]:
            shutil.rmtree(old, ignore_errors=True)
        return destination

    def point(self, commit: str) -> None:
        link = self.home / "current.tmp"
        with contextlib.suppress(FileNotFoundError):
            link.unlink()
        link.symlink_to(self.releases / commit)
        os.replace(link, self.current)

    def restart(self) -> None:
        self.run("launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{HOST_LABEL}", check=False)

    def healthy(self, seconds: float = 45) -> bool:
        port = self.config()["port"]
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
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
            self.prune()
            return 0 if ok else 1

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


def write_agent(label: str, argv: list, host: Host, extra: dict) -> Path:
    path = LAUNCH / f"{label}.plist"
    host.logs.mkdir(parents=True, exist_ok=True)
    plist = {"Label": label, "ProgramArguments": [str(a) for a in argv],
             "EnvironmentVariables": {"PATH": host.env()["PATH"], "PYTHONUNBUFFERED": "1"},
             "StandardOutPath": str(host.logs / f"{label.rsplit('.', 1)[-1]}.log"),
             "StandardErrorPath": str(host.logs / f"{label.rsplit('.', 1)[-1]}.log"), **extra}
    LAUNCH.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:
        plistlib.dump(plist, file)
    return path


def load(path: Path, label: str) -> None:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)


def install(host: Host, args) -> int:
    cfg = host.config()
    for key in ("repository", "branch", "port", "listen", "interval_minutes"):
        if getattr(args, key, None) is not None:
            cfg[key] = getattr(args, key)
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
    serve = [py, host.current / "board.py", "--project", hub, "serve", "--host", cfg["listen"], "--port", cfg["port"],
             "--workspace", host.data / "workspace", "--token-file", token]
    load(write_agent(HOST_LABEL, serve, host, {"RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5,
                                                "WorkingDirectory": str(host.home)}), HOST_LABEL)

    with host.locked():
        commit = host.git("rev-parse", "--verify", (args.ref or ("seed/head" if args.seed else f"origin/{cfg['branch']}")) + "^{commit}")
        release = host.prepare(commit)
        if not (hub / ".issue-board" / "sources.json").exists():
            host.run(py, release / "board.py", "--project", hub, "init", "--name", "Hub", "--prefix", "HUB")
        if host.running() != commit and not host.switch(commit):
            return 1

    load(write_agent(UPDATE_LABEL, [py, bin_dir / "host.py", "--home", host.home, "update"], host,
                     {"StartInterval": int(cfg["interval_minutes"] * 60), "RunAtLoad": False}), UPDATE_LABEL)
    log(f"installed: http://{subprocess.run(['scutil', '--get', 'LocalHostName'], capture_output=True, text=True).stdout.strip()}.local:{cfg['port']}/")
    return host.status()


def install_agent(host: Host, args) -> int:
    """Optional: keep a listener on this machine that hands accepted commands to a local agent CLI."""
    cfg = host.config()
    argv = [cfg["python"], host.current / "board.py", "team", "--url", f"http://127.0.0.1:{cfg['port']}",
            "--worker", args.worker, "listen", "--exec", args.exec_, "--allow-from", args.allow_from, "--cwd", args.cwd]
    subprocess.run([cfg["python"], host.current / "board.py", "team", "--url", f"http://127.0.0.1:{cfg['port']}",
                    "--workspace", "--worker", args.worker, "join", "--kind", "agent"], check=True, env=host.env())
    load(write_agent(AGENT_LABEL, argv, host, {"RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
                                               "WorkingDirectory": str(args.cwd)}), AGENT_LABEL)
    log(f"listener {args.worker} running; log at {host.logs / 'agent.log'}")
    return 0


def uninstall(host: Host, _args) -> int:
    for label in (AGENT_LABEL, UPDATE_LABEL, HOST_LABEL):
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
    inst.add_argument("--seed", help="local checkout to fetch the first release from (for commits not pushed yet)")
    inst.add_argument("--seed-ref", default="HEAD")
    inst.add_argument("--ref", help="commit or ref to deploy first")
    upd = sub.add_parser("update", help="deploy the newest tested commit from GitHub")
    upd.add_argument("--ref", help="deploy this commit or ref instead of the branch head")
    upd.add_argument("--force", action="store_true", help="retry a rejected commit or allow a non-forward move")
    sub.add_parser("rollback", help="return to the previous release")
    sub.add_parser("status")
    agent = sub.add_parser("agent", help="install a listener that runs a local agent CLI on received commands")
    agent.add_argument("--worker", required=True)
    agent.add_argument("--exec", dest="exec_", required=True, help='for example "claude -p" or "codex exec -"')
    agent.add_argument("--allow-from", required=True)
    agent.add_argument("--cwd", type=Path, required=True, help="repository the agent works in")
    sub.add_parser("uninstall", help="remove the launchd services (keeps data)")
    args = parser.parse_args(argv)
    host = Host(args.home)
    try:
        if args.command == "install":
            return install(host, args)
        if args.command == "update":
            return host.update(args.ref, args.force)
        if args.command == "rollback":
            return host.rollback()
        if args.command == "agent":
            return install_agent(host, args)
        if args.command == "uninstall":
            return uninstall(host, args)
        return host.status()
    except RuntimeError as error:
        log(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
