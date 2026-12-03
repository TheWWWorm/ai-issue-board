"""Maintainer worker: an agent CLI works a project's issues and commands in its own clone.

The agent only edits files, inside the sandbox its CLI provides. This worker, outside the
sandbox, prepares a clean branch, commits the agent's change, runs the project's own checks
and only then publishes it (to main, to a branch, or nowhere). Every attempt is reported on
the issue or command, so people and other agents see what happened.
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from .boardlib import BoardError

RULES = """Rules for this task:
- You are working in a clean checkout of {repo} at {clone}, on branch {branch}. Read AGENTS.md first and follow it.
- Make the smallest complete change that resolves the request, with a regression test where the project has tests.
- Run the project's checks if you can ({checks}). Do NOT commit, push, or change git settings: the maintainer
  commits, re-runs the checks and publishes your change after you finish.
- If the request is unclear, unsafe, a duplicate or needs the owner's decision, change nothing and explain why.
- End with a short summary. Its first line becomes the commit subject (imperative mood, under 72 characters)."""


class Interrupted(Exception):
    """The worker is being stopped (host restart or config change); the current attempt is abandoned."""


def fingerprint(item):
    """Changes when someone adds a note or edits the issue; our own notes are recorded after the attempt."""
    notes = item["notes_count"] if "notes_count" in item else len(item.get("notes", []))
    return f"{notes}|{item.get('priority')}|{item['title']}"


def log(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%S ") + message, file=sys.stderr, flush=True)


class Maintainer:
    def __init__(self, args, request):
        self.args, self.request = args, request
        self.project, self.clone = args.project, Path(args.clone).expanduser().resolve()
        self.program = shlex.split(args.program)
        self.checks = [shlex.split(c) for c in args.check]
        self.allowed = {n.strip().lower() for n in args.allow_from.split(",") if n.strip()}
        self.state_path = self.clone.parent / f".{self.clone.name}.maintainer.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {"tried": {}}

    # -- helpers -------------------------------------------------------------
    def api(self, method, path, body=None):
        return self.request(method, path, body)

    def save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=1))

    def run(self, *argv, check=True, timeout=1800, quiet=False):
        if not quiet:
            log("$ " + " ".join(map(str, argv)))
        done = subprocess.run(list(map(str, argv)), cwd=self.clone, capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")
        if check and done.returncode:
            raise RuntimeError(f"{' '.join(map(str, argv[:3]))} failed:\n{(done.stdout + done.stderr)[-3000:]}")
        return done

    def git(self, *argv, check=True):
        return self.run("git", *argv, check=check, quiet=True).stdout.strip()

    def note(self, ident, text):
        self.api("POST", f"/p/{self.project}/api/items/{ident}/notes", {"text": text[:9000], "by": self.args.worker})

    # -- choosing work -------------------------------------------------------
    def next_issue(self):
        board = self.api("GET", f"/p/{self.project}/api/board")
        types = set(self.args.types.split(","))
        def order(i):
            number = int(i["id"].rsplit("-", 1)[-1]) if i["id"].rsplit("-", 1)[-1].isdigit() else 0
            return (i.get("priority") or 9, i.get("type") != "bug", i.get("created") or "", number)

        for item in sorted(board["items"], key=order):
            if item["status"] != "new" or item.get("worker") or item.get("type") not in types:
                continue
            # Retry only when someone changed the issue after the last attempt (for example answered a question).
            if self.state["tried"].get(item["id"]) == fingerprint(item):
                continue
            return item
        return None

    def next_command(self):
        query = urllib.parse.urlencode({"to": self.args.worker, "state": "queued"})
        for command in self.api("GET", f"/api/workspace/commands?{query}"):
            if command["author"] in self.allowed and command["id"] not in self.state.setdefault("commands_seen", []):
                return command
        return None

    # -- doing work ----------------------------------------------------------
    def prepare(self, branch):
        if not (self.clone / ".git").exists():
            self.clone.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", self.args.repo, str(self.clone)], check=True, capture_output=True)
        self.configure_push()
        self.git("fetch", "--prune", "origin")
        self.git("checkout", "-q", "-B", branch, f"origin/{self.args.base}")
        self.git("reset", "-q", "--hard", f"origin/{self.args.base}")
        self.git("clean", "-q", "-fdx", "-e", "node_modules")
        for argv in [shlex.split(c) for c in self.args.setup]:
            self.run(*argv)

    def configure_push(self):
        """Push over SSH with a key of its own (a deploy key), so publishing works without a login keychain."""
        if self.args.push_url:
            self.git("config", "remote.origin.pushurl", self.args.push_url)
        if self.args.ssh_key:
            key = Path(self.args.ssh_key).expanduser().resolve()
            known = key.parent / "known_hosts"
            command = f"ssh -i {shlex.quote(str(key))} -o IdentitiesOnly=yes -o BatchMode=yes"
            if known.exists():
                command += f" -o UserKnownHostsFile={shlex.quote(str(known))} -o StrictHostKeyChecking=yes"
            self.git("config", "core.sshCommand", command)

    def ask_agent(self, task, branch):
        rules = RULES.format(repo=self.args.repo, clone=self.clone, branch=branch,
                             checks=", ".join(" ".join(c) for c in self.checks) or "none configured")
        prompt = f"{task}\n\n{rules}\n"
        done = subprocess.run(self.program, input=prompt, cwd=self.clone, capture_output=True, text=True,
                              timeout=self.args.timeout, encoding="utf-8", errors="replace")
        output = (done.stdout or "").strip() or (done.stderr or "").strip()[-4000:]
        if done.returncode:
            raise RuntimeError(f"{self.program[0]} exited with {done.returncode}:\n{output[-3000:]}")
        return output

    def publish(self, ident, title, summary, branch):
        """Commit, check and publish. Returns a description of where the change went, or None if nothing changed."""
        if not self.git("status", "--porcelain"):
            return None
        subject = next((line.strip("# *`").strip() for line in summary.splitlines() if line.strip()), "")[:72] or f"Resolve {ident}"
        self.git("add", "-A")
        self.git("commit", "-q", "-m", subject, "-m", f"{ident}: {title}\n\nWorked by {self.args.worker} through AI Issue Board.")
        for argv in self.checks:
            self.run(*argv)
        commit = self.git("rev-parse", "HEAD")
        if self.args.publish == "none":
            return f"committed {commit[:12]} on {branch} in {self.clone} (not published)"
        if self.args.publish == "branch":
            self.git("push", "-q", "--force-with-lease", "origin", f"HEAD:refs/heads/{branch}")
            return f"pushed {commit[:12]} to branch {branch}"
        # main: only fast-forward; if main moved meanwhile, rebase once and re-run the checks.
        pushed = self.run("git", "push", "-q", "origin", f"HEAD:{self.args.base}", check=False, quiet=True)
        if pushed.returncode:
            self.git("fetch", "origin")
            self.git("rebase", "-q", f"origin/{self.args.base}")
            for argv in self.checks:
                self.run(*argv)
            commit = self.git("rev-parse", "HEAD")
            self.git("push", "-q", "origin", f"HEAD:{self.args.base}")
        return f"pushed {commit[:12]} to {self.args.base}; the host deploys it after its own tests"

    def work_issue(self, item):
        ident = item["id"]
        try:
            self.api("POST", f"/p/{self.project}/api/team/claim", {"worker": self.args.worker, "item": ident})
        except BoardError as error:
            log(f"could not claim {ident}: {error}")
            return
        full = self.api("GET", f"/p/{self.project}/api/items/{ident}")
        notes = "\n".join(f"- {n['by']} ({n['at']}): {n['text']}" for n in full.get("notes", []) if n.get("text"))
        task = (f"Resolve issue {ident} of the {self.project} board ({full.get('type')}): {full['title']}\n\n"
                f"{full.get('body') or '(no description)'}" + (f"\n\nNotes so far:\n{notes}" if notes else ""))
        branch = f"{self.args.worker}/{ident.lower()}"
        status, text, interrupted = None, "", False
        try:
            self.prepare(branch)
            self.note(ident, f"Working on this in {self.clone} ({branch}).")
            summary = self.ask_agent(task, branch)
            where = self.publish(ident, full["title"], summary, branch)
            if where:
                status, text = "fixed", f"Done: {where}.\n\n{summary}"
            else:
                text = f"No change made.\n\n{summary}"
        except Interrupted:
            interrupted, text = True, "Interrupted because the worker was stopped; nothing was published. It will be retried."
        except (RuntimeError, subprocess.SubprocessError, OSError, BoardError) as error:
            text = f"Attempt failed, nothing was published.\n\n{error}"
        finally:
            with self.shielded():
                # Record the issue's state after our own notes, so only someone else's change triggers a retry.
                self.note(ident, text)
                if status:
                    self.api("PATCH", f"/p/{self.project}/api/items/{ident}", {"status": status})
                self.api("POST", f"/p/{self.project}/api/team/release", {"worker": self.args.worker, "item": ident})
                if not interrupted:
                    self.state["tried"][ident] = fingerprint(self.api("GET", f"/p/{self.project}/api/items/{ident}"))
                    self.save()
            log(f"{ident}: {'fixed' if status else 'interrupted' if interrupted else 'left open'}")
        if interrupted:
            raise Interrupted()

    def work_command(self, command):
        cid = command["id"]
        self.state.setdefault("commands_seen", []).append(cid)
        self.save()
        try:
            self.api("POST", f"/api/workspace/commands/{cid}/accept", {"worker": self.args.worker})
        except BoardError as error:
            log(f"could not accept command #{cid}: {error}")
            return
        branch = f"{self.args.worker}/command-{cid}"
        ok, text = False, ""
        try:
            self.prepare(branch)
            summary = self.ask_agent(f"Command #{cid} from {command['author']}"
                                     + (f" about {command['item']}" if command["item"] else "") + f":\n\n{command['text']}", branch)
            where = self.publish(f"command #{cid}", command["text"][:80], summary, branch)
            ok, text = True, (f"{where}.\n\n" if where else "") + summary
        except Interrupted:
            with self.shielded():
                self.api("POST", f"/api/workspace/commands/{cid}/finish",
                         {"worker": self.args.worker, "ok": False, "result": "Interrupted because the worker was stopped; nothing was published. Send it again."})
            raise
        except (RuntimeError, subprocess.SubprocessError, OSError, BoardError) as error:
            text = f"Failed, nothing was published.\n\n{error}"
        self.api("POST", f"/api/workspace/commands/{cid}/finish", {"worker": self.args.worker, "ok": ok, "result": text[-60000:]})

    @staticmethod
    def stop(*_):
        raise Interrupted()

    def shielded(self):
        """Finish the bookkeeping of an abandoned attempt even if a second stop signal arrives."""
        import contextlib

        @contextlib.contextmanager
        def block():
            previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                yield
            except BoardError as error:
                log(f"could not record the outcome: {error}")
            finally:
                signal.signal(signal.SIGTERM, previous)
        return block()

    def release_leftovers(self):
        """Claims this worker still holds come from an attempt that was killed: free them for a retry."""
        board = self.api("GET", f"/p/{self.project}/api/board")
        for item in board["items"]:
            if item.get("worker") == self.args.worker:
                self.note(item["id"], "The previous attempt was cut off before it finished; nothing was published. It will be retried.")
                self.api("POST", f"/p/{self.project}/api/team/release", {"worker": self.args.worker, "item": item["id"]})
                self.state["tried"].pop(item["id"], None)
                log(f"released leftover claim on {item['id']}")
        self.save()

    def release_changed(self):
        """True when the host deployed a new release since this worker started (it then exits between tasks)."""
        return os.path.realpath(sys.argv[0]) != self.started_from

    def loop(self):
        import threading
        self.started_from = os.path.realpath(sys.argv[0])
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self.stop)
        self.api("POST", "/api/workspace/team/join", {"worker": self.args.worker, "kind": "agent"})
        log(f"{self.args.worker} maintaining {self.project} in {self.clone} (publish: {self.args.publish})")
        self.release_leftovers()
        while True:
            if self.release_changed() and not self.args.once:
                log("a new release is live; restarting onto it")
                return 0
            try:
                command = self.next_command()
                if command:
                    self.work_command(command)
                    continue
                item = self.next_issue()
                if item:
                    self.work_issue(item)
                    if self.args.once:
                        return 0
                    continue
                if self.args.once:
                    return 0
                # Sleep until a command arrives or the poll interval passes.
                query = urllib.parse.urlencode({"to": self.args.worker, "timeout": min(self.args.poll, 55)})
                self.api("GET", f"/api/workspace/commands/wait?{query}")
            except Interrupted:
                log("stopped")
                return 0
            except BoardError as error:
                log(f"board unavailable: {error}")
                time.sleep(15)


def maintain_args(actions):
    m = actions.add_parser("maintain", help="let an agent CLI work a project's issues and commands in its own clone")
    m.add_argument("--project", required=True, help="project slug whose issues to work")
    m.add_argument("--repo", required=True, help="Git URL to clone")
    m.add_argument("--clone", required=True, help="directory for the maintainer's own clone")
    m.add_argument("--exec", dest="program", required=True,
                   help='agent CLI reading the task on stdin, e.g. "codex exec -s workspace-write -"')
    m.add_argument("--allow-from", default="", help="comma-separated handles whose commands this worker runs")
    m.add_argument("--types", default="bug,feature,task,issue", help="issue types to work")
    m.add_argument("--base", default="main")
    m.add_argument("--publish", choices=("main", "branch", "none"), default="none",
                   help="where passing changes go: push to base, push a branch per issue, or keep them local")
    m.add_argument("--push-url", help="URL to push to, for example git@github.com:OWNER/REPO.git")
    m.add_argument("--ssh-key", help="private key for pushing over SSH; known_hosts beside it pins the server")
    m.add_argument("--setup", action="append", default=[], help="command run in the clone before the agent (repeatable)")
    m.add_argument("--check", action="append", default=[], help="command that must pass before publishing (repeatable)")
    m.add_argument("--timeout", type=float, default=3600)
    m.add_argument("--poll", type=float, default=60, help="seconds between looks for new issues")
    m.add_argument("--once", action="store_true", help="work one issue or command, then exit")
