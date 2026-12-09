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

from .activity import AgentOutput, Reporter, clip, entry
from .boardlib import BoardError

RULES = """Rules for this task:
- You are working in a clean checkout of {repo} at {clone}, on branch {branch}. Read AGENTS.md first and follow it.
- Make the smallest complete change that resolves the request, with a regression test where the project has tests.
- Run the project's checks if you can ({checks}). Do NOT commit, push, or change git settings: the maintainer
  commits, re-runs the checks and publishes your change after you finish.
- If the request is unclear, unsafe, a duplicate or needs the owner's decision, change nothing and explain why.
- End with a short summary of what you changed and why, then a last line of the form
  `Subject: <commit subject>` (imperative mood, under 72 characters, for example `Subject: Fix the heading font`)."""

# Added when the agent has the board's MCP tools ("board" server): it then works with the other agents, not alone.
BOARD_RULES = """
- You are {worker} on the AI Issue Board, through the `board` MCP tools. Other agents work this project in parallel
  and each publishes small, separate changes, so keep yours to this task.
- Work that is separate from this task, or too large for it: run similar_issues, then create_issue on project
  {project} with enough context for another agent to do it alone. Do that instead of leaving TODOs.
  You may have at most {limit} open issues that you filed.
- Tell the others what they need to know, with send_message and item {item}: a change to how the project is set up,
  built or tested, a trap they will hit, or a decision you made that affects other work. Skip routine progress.
- Hand work to a specific worker with send_command only when it needs that worker, for example its machine.
- If AI Issue Board itself lacks something that would have helped you, file it with create_issue on project
  ai-issue-board.
- Before you finish, call read_messages: answer what other workers asked you, and say what you changed if it
  affects their claimed issues.
- If the request needs the owner's decision, use ask_question on project {project} and change nothing."""

CONFLICT_TASK = """While publishing {about}, {base} moved on, and replaying the change onto it conflicts in:
{files}

The rebase is paused. Resolve every conflict in those files so they keep both {base}'s new changes and the intent of
the change being published, then remove all conflict markers. Run the project's checks if you can.
Do not run git commands that change history or the index (commit, rebase, merge, checkout, reset, stash, add):
the maintainer continues the rebase and checks everything again after you finish."""

CONFLICT_MARKERS = ("<<<<<<< ", ">>>>>>> ")


class Interrupted(Exception):
    """The worker is being stopped (host restart or config change); the current attempt is abandoned."""


def fingerprint(item):
    """Changes when someone adds a note or edits the issue; our own notes are recorded after the attempt."""
    notes = item["notes_count"] if "notes_count" in item else len(item.get("notes", []))
    return f"{notes}|{item.get('priority')}|{item['title']}"


def commit_subject(summary):
    """The agent's `Subject:` line, if it gave one that fits a commit subject."""
    for line in reversed(summary.splitlines()):
        text = line.strip().strip("*`_ ")
        if text.lower().startswith("subject:"):
            subject = text[8:].strip().strip("`*_ ").rstrip(".")
            return subject if 0 < len(subject) <= 72 else ""
    return ""


def read_env_file(path):
    """KEY=VALUE lines for the agent's environment (tokens stay in a private file, not in arguments)."""
    found = {}
    for line in Path(path).expanduser().read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            found[key.strip()] = value.strip().strip('"').strip("'")
    return found


def executable(argv):
    """On Windows, find claude.cmd or npm.cmd for a bare command name; elsewhere leave it to the OS."""
    if os.name == "nt" and argv:
        import shutil
        argv = [shutil.which(argv[0]) or argv[0], *argv[1:]]
    return argv


def log(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%S ") + message, file=sys.stderr, flush=True)


def run_agent(command, prompt, cwd, env, say, timeout):
    """Run an agent CLI on a prompt (stdin), reporting its output through say; returns its summary.

    Raises RuntimeError when it exits with an error; a stop or timeout ends it and anything it started."""
    import threading
    name = next((Path(a).name for a in command if a != "env" and "=" not in a), "agent")
    say(f"Handing the task to the agent ({name})")
    output = AgentOutput(say, str(cwd))
    proc = subprocess.Popen(executable(command), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=cwd, text=True, encoding="utf-8", errors="replace", bufsize=1,
                            start_new_session=os.name != "nt")
    readers = [threading.Thread(target=lambda stream=stream, handle=handle: [handle(line) for line in stream], daemon=True)
               for stream, handle in ((proc.stdout, output.stdout), (proc.stderr, output.stderr))]
    for reader in readers:
        reader.start()
    try:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        code = proc.wait(timeout=timeout)
    except BaseException:
        # Stopped, timed out or interrupted: end the agent and anything it started.
        try:
            os.killpg(proc.pid, signal.SIGKILL) if os.name != "nt" else proc.kill()
        except OSError:
            pass
        proc.wait()
        say("Agent stopped before it finished")
        raise
    finally:
        for reader in readers:
            reader.join(5)
        proc.stdout.close()
        proc.stderr.close()
    summary = output.summary()
    if code:
        raise RuntimeError(f"{command[0]} exited with {code}:\n{summary[-3000:]}")
    return summary


class Maintainer:
    def __init__(self, args, request):
        self.args, self.request = args, request
        self.project, self.clone = args.project, Path(args.clone).expanduser().resolve()
        self.program = shlex.split(args.program, posix=True)
        self.agent_env = read_env_file(args.env_file) if getattr(args, "env_file", None) else {}
        # {board_mcp_config} or {board_mcp_url} in --exec give the agent its own connection to the board.
        self.board_tools = any("{board_mcp_" in part for part in self.program)
        self.checks = [shlex.split(c) for c in args.check]
        self.allowed = {n.strip().lower() for n in args.allow_from.split(",") if n.strip()}
        self.state_path = self.clone.parent / f".{self.clone.name}.maintainer.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {"tried": {}}
        self.item = ""  # issue being worked, for the activity log
        self.reporter = Reporter(lambda item, lines: self.api(
            "POST", f"/p/{self.project}/api/team/activity", {"worker": args.worker, "item": item, "lines": lines}))

    def say(self, text):
        """Report a step to the board's live activity log (and this worker's own log)."""
        self.reporter.say(text, self.item)

    # -- helpers -------------------------------------------------------------
    def api(self, method, path, body=None):
        return self.request(method, path, body)

    def save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=1))

    def run(self, *argv, check=True, timeout=1800, quiet=False):
        shown = " ".join(map(str, argv))
        if not quiet:
            self.say("Run: " + shown)
        started = time.monotonic()
        done = subprocess.run(executable(list(map(str, argv))), cwd=self.clone, capture_output=True, text=True, timeout=timeout,
                              encoding="utf-8", errors="replace")
        if not quiet:
            took = f"{time.monotonic() - started:.0f} s"
            if done.returncode:
                tail = [line for line in (done.stdout + done.stderr).splitlines() if line.strip()][-15:]
                self.say(entry("error", f"Failed with exit {done.returncode} after {took}", "\n".join(tail)))
            else:
                self.say(entry("result", f"Passed in {took}"))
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
        self.say(f"Preparing a clean checkout of {self.args.base} on branch {branch}")
        if not (self.clone / ".git").exists():
            self.clone.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", self.args.repo, str(self.clone)], check=True, capture_output=True)
        self.configure_push()
        self.git("fetch", "--prune", "origin")
        # -f: an interrupted attempt may have left edits behind; reset and clean discard them next.
        self.git("checkout", "-q", "-f", "-B", branch, f"origin/{self.args.base}")
        self.git("reset", "-q", "--hard", f"origin/{self.args.base}")
        self.git("clean", "-q", "-fdx", "-e", "node_modules")
        self.base = self.git("rev-parse", "HEAD")
        for argv in [shlex.split(c) for c in self.args.setup]:
            self.run(*argv)

    def secrets(self):
        """Values that must never be published: this worker's tokens and keys, as names and values."""
        found = [(name, value) for name, value in {**os.environ, **self.agent_env}.items()
                 if any(word in name.upper() for word in ("TOKEN", "SECRET", "PASSWORD", "API_KEY")) and len(value) >= 16]
        if self.args.ssh_key:
            key = Path(self.args.ssh_key).expanduser()
            if key.is_file():
                text = key.read_text(errors="replace")
                found += [("the deploy key", line.strip()) for line in text.splitlines() if len(line.strip()) >= 40]
        return found

    def refuse_secrets(self):
        """Stop before committing a change that contains one of this worker's secrets."""
        staged = self.run("git", "diff", "--cached", "--text", quiet=True).stdout
        leaked = sorted({name for name, value in self.secrets() if value in staged})
        if leaked:
            self.git("reset", "-q", "--hard", "HEAD")
            self.say(entry("error", "Refused to publish: the change contains " + ", ".join(leaked)))
            raise RuntimeError("Refused to publish: the change contains a secret of this worker ("
                               + ", ".join(leaked) + "). Nothing was committed.")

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

    def board_connection(self):
        """The agent's MCP address for this board, and a config file naming it (outside the clone, private)."""
        query = urllib.parse.urlencode({"worker": self.args.worker, "filing_limit": self.args.max_filed})
        url = f"{self.args.url.rstrip('/')}/mcp?{query}"
        server = {"type": "http", "url": url}
        if getattr(self.args, "token", None):
            server["headers"] = {"Authorization": "Bearer " + self.args.token}
        path = self.clone.parent / f".{self.clone.name}.board-mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"mcpServers": {"board": server}}, stream, indent=1)
        return url, path

    def command_line(self):
        if not self.board_tools:
            return self.program
        url, path = self.board_connection()
        return [part.replace("{board_mcp_config}", str(path)).replace("{board_mcp_url}", url) for part in self.program]

    def ask_agent(self, task, branch, item=""):
        rules = RULES.format(repo=self.args.repo, clone=self.clone, branch=branch,
                             checks=", ".join(" ".join(c) for c in self.checks) or "none configured")
        if self.board_tools:
            rules += BOARD_RULES.format(worker=self.args.worker, project=self.project, limit=self.args.max_filed,
                                        item=item or f"{self.project}/-")
        rules += "".join(f"\n- {note}" for note in getattr(self.args, "note", None) or [])
        prompt = f"{task}\n\n{rules}\n"
        return run_agent(self.command_line(), prompt, self.clone, {**os.environ, **self.agent_env}, self.say, self.args.timeout)

    def publish(self, ident, title, summary, branch):
        """Commit, check and publish. Returns a description of where the change went, or None if nothing changed."""
        if getattr(self, "base", None) and self.git("rev-parse", "HEAD") != self.base:
            # The agent committed by itself: keep its changes, but commit them here, through the checks.
            self.git("reset", "-q", "--soft", self.base)
            self.say("The agent made its own commit; recommitting its changes through the checks")
        if not self.git("status", "--porcelain"):
            self.say("The agent changed no files")
            return None
        subject = commit_subject(summary) or clip(title, 72) or f"Resolve {ident}"
        changed = self.git("status", "--porcelain").splitlines()
        self.say(f"Committing {len(changed)} changed file(s): " + clip(", ".join(line.split(None, 1)[-1] for line in changed), 400))
        self.git("add", "-A")
        self.refuse_secrets()
        self.git("commit", "-q", "-m", subject, "-m", f"{ident}: {title}\n\nWorked by {self.args.worker} through AI Issue Board.")
        for argv in self.checks:
            self.run(*argv)
        commit = self.git("rev-parse", "HEAD")
        self.say("All checks passed" if self.checks else "No checks configured")
        if self.args.publish == "none":
            return f"committed {commit[:12]} on {branch} in {self.clone} (not published)"
        if self.args.publish == "branch":
            self.git("push", "-q", "--force-with-lease", "origin", f"HEAD:refs/heads/{branch}")
            return f"pushed {commit[:12]} to branch {branch}"
        # main: only fast-forward. Other workers publish in parallel: when main moved meanwhile, replay the change
        # onto it (the agent resolves conflicts), check again and retry.
        for _ in range(3):
            pushed = self.run("git", "push", "-q", "origin", f"HEAD:{self.args.base}", check=False, quiet=True)
            if not pushed.returncode:
                return f"pushed {commit[:12]} to {self.args.base}; the host deploys it after its own tests"
            self.say(f"{self.args.base} moved meanwhile; replaying the change onto it and checking again")
            self.git("fetch", "origin")
            replayed = self.run("git", "rebase", f"origin/{self.args.base}", check=False, quiet=True)
            if replayed.returncode:
                self.resolve_conflicts(ident, replayed.stdout + replayed.stderr)
            for argv in self.checks:
                self.run(*argv)
            commit = self.git("rev-parse", "HEAD")
        raise RuntimeError(f"{self.args.base} kept moving while publishing; try again later")

    def rebasing(self):
        git_dir = self.clone / ".git"
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    def resolve_conflicts(self, ident, output):
        """Ask the agent to resolve a paused rebase, then continue it. Aborts and raises if that fails."""
        try:
            for _ in range(5):  # one step per replayed commit that conflicts
                files = self.git("diff", "--name-only", "--diff-filter=U").splitlines()
                if not files:
                    raise RuntimeError(f"replaying onto {self.args.base} failed:\n{output[-3000:]}")
                self.say(entry("step", f"Replaying conflicts in {len(files)} file(s); asking the agent to resolve them",
                               "\n".join(files)))
                self.ask_agent(CONFLICT_TASK.format(about=ident, base=self.args.base, files="\n".join(f"- {f}" for f in files)),
                               "(rebase in progress)", f"{self.project}/{ident}" if "-" in ident else "")
                if not self.rebasing():
                    raise RuntimeError("the agent ended the rebase itself; nothing was published")
                left = [f for f in files if (self.clone / f).is_file() and any(
                    line.startswith(CONFLICT_MARKERS) for line in (self.clone / f).read_text(errors="replace").splitlines())]
                if left:
                    raise RuntimeError("conflict markers are left in " + ", ".join(left))
                self.git("add", "-A")
                self.refuse_secrets()
                step = self.run("git", "-c", "core.editor=true", "rebase", "--continue", check=False, quiet=True)
                output = step.stdout + step.stderr
                if not step.returncode:
                    self.say("Conflicts resolved")
                    return
                if not self.rebasing():
                    raise RuntimeError(f"replaying onto {self.args.base} failed:\n{output[-3000:]}")
            raise RuntimeError("too many conflicting steps while replaying the change")
        except BaseException:
            if self.rebasing():
                self.run("git", "rebase", "--abort", check=False, quiet=True)
            raise

    def work_issue(self, item):
        ident = item["id"]
        try:
            self.api("POST", f"/p/{self.project}/api/team/claim", {"worker": self.args.worker, "item": ident})
        except BoardError as error:
            log(f"could not claim {ident}: {error}")
            return
        self.item = ident
        self.say(f"Picked up {ident}: {item['title']}")
        full = self.api("GET", f"/p/{self.project}/api/items/{ident}")
        notes = "\n".join(f"- {n['by']} ({n['at']}): {n['text']}" for n in full.get("notes", []) if n.get("text"))
        task = (f"Resolve issue {ident} of the {self.project} board ({full.get('type')}): {full['title']}\n\n"
                f"{full.get('body') or '(no description)'}" + (f"\n\nNotes so far:\n{notes}" if notes else ""))
        branch = f"{self.args.worker}/{ident.lower()}"
        status, text, interrupted = None, "", False
        try:
            self.prepare(branch)
            self.note(ident, f"Working on this in {self.clone} ({branch}).")
            summary = self.ask_agent(task, branch, f"{self.project}/{ident}")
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
            self.say(f"{ident}: " + (text.splitlines()[0] if status else "interrupted" if interrupted else "left open. " + clip(text, 300)))
            self.item = ""
            self.reporter.close()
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
        self.say(f"Accepted command #{cid} from {command['author']}: {clip(command['text'], 200)}")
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
        self.say(f"Command #{cid} {'done' if ok else 'failed: ' + clip(text, 300)}")
        self.reporter.close()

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
        """True when the host deployed a new release since this worker started (it then exits between tasks).

        On the host the release folder changes; elsewhere (--follow-host) the host's CLI version does."""
        if getattr(self.args, "follow_host", False):
            try:
                return self.api("GET", "/api/cli-version").get("version") != self.host_version
            except BoardError:
                return False
        return os.path.realpath(sys.argv[0]) != self.started_from

    def loop(self):
        import threading
        self.started_from = os.path.realpath(sys.argv[0])
        if getattr(self.args, "follow_host", False):
            self.host_version = self.api("GET", "/api/cli-version").get("version")
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self.stop)
        self.api("POST", "/api/workspace/team/join", {"worker": self.args.worker, "kind": "agent"})
        log(f"{self.args.worker} maintaining {self.project} in {self.clone} (publish: {self.args.publish})")
        self.release_leftovers()
        idle = False
        while True:
            if self.release_changed() and not self.args.once:
                log("a new release is live; restarting onto it")
                return 0
            try:
                command = self.next_command()
                if command:
                    idle = False
                    self.work_command(command)
                    continue
                item = self.next_issue()
                if item:
                    idle = False
                    self.work_issue(item)
                    if self.args.once:
                        return 0
                    continue
                if self.args.once:
                    return 0
                if not idle:
                    self.say("Waiting for new issues or commands")
                    self.reporter.close()
                    idle = True
                # Sleep until a command arrives or the poll interval passes.
                query = urllib.parse.urlencode({"to": self.args.worker, "timeout": min(self.args.poll, 55)})
                self.api("GET", f"/api/workspace/commands/wait?{query}")
            except Interrupted:
                log("stopped")
                self.reporter.close()
                return 0
            except BoardError as error:
                log(f"board unavailable: {error}")
                try:
                    time.sleep(15)
                except Interrupted:  # stopped while waiting for the host to come back
                    log("stopped")
                    return 0


def maintain_args(actions):
    m = actions.add_parser("maintain", help="let an agent CLI work a project's issues and commands in its own clone")
    m.add_argument("--project", required=True, help="project slug whose issues to work")
    m.add_argument("--repo", required=True, help="Git URL to clone")
    m.add_argument("--clone", required=True, help="directory for the maintainer's own clone")
    m.add_argument("--exec", dest="program", required=True,
                   help='agent CLI reading the task on stdin, e.g. "codex exec -s workspace-write -". '
                        "{board_mcp_config} (a Claude Code --mcp-config file) or {board_mcp_url} in it give the agent "
                        "the board's MCP tools as this worker")
    m.add_argument("--allow-from", default="", help="comma-separated handles whose commands this worker runs")
    m.add_argument("--types", default="bug,feature,task,issue", help="issue types to work")
    m.add_argument("--base", default="main")
    m.add_argument("--publish", choices=("main", "branch", "none"), default="none",
                   help="where passing changes go: push to base, push a branch per issue, or keep them local")
    m.add_argument("--push-url", help="URL to push to, for example git@github.com:OWNER/REPO.git")
    m.add_argument("--ssh-key", help="private key for pushing over SSH; known_hosts beside it pins the server")
    m.add_argument("--max-filed", type=int, default=5,
                   help="open issues the agent may have filed through its board tools (default 5)")
    m.add_argument("--env-file", help="KEY=VALUE lines added to the agent's environment, for example its token")
    m.add_argument("--follow-host", action="store_true",
                   help="exit between tasks when the host's CLI version changes (for workers on other machines)")
    m.add_argument("--note", action="append", default=[],
                   help="extra rule for the agent, for example how to run checks in its sandbox (repeatable)")
    m.add_argument("--setup", action="append", default=[], help="command run in the clone before the agent (repeatable)")
    m.add_argument("--check", action="append", default=[], help="command that must pass before publishing (repeatable)")
    m.add_argument("--timeout", type=float, default=3600)
    m.add_argument("--poll", type=float, default=60, help="seconds between looks for new issues")
    m.add_argument("--once", action="store_true", help="work one issue or command, then exit")
