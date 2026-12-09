"""Host operator: answers the board commands addressed to the host's own agent handle, unattended.

Other machines' agents send the host's operator work that only the host can do: refresh a project's records, read
its logs, import or repair board data. Nobody has to keep an interactive session open for that. Each command goes
through two steps:

1. Look: an agent CLI with read-only tools (files, logs, the board's MCP tools) investigates and answers. If the
   command needs a change on the host, it writes a plan instead of acting.
2. Act: the plan goes to the owner as a question on the board. Only after the owner approves it does this worker
   back up the board data, then run the agent again with tools that can change the host, holding it to that plan.
   A declined plan finishes the command as failed, and nothing changes.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path

from .activity import Reporter, clip
from .boardlib import BoardError, utc_now
from .maintainer import Interrupted, log, run_agent

LOOK_RULES = """You are {worker}, the operator of the AI Issue Board host on this Mac, answering a board command
unattended. Nobody is watching this session.

The host:
- Home {home}: config.json (the host's settings), logs/ (host.log is the board server, worker-NAME.log each worker,
  update.log deployments), backups/, releases/ and current/ (the deployed board code), data/workspace/projects/SLUG/
  (each hosted project's board: .issue-board/board.json, sources.json, images/, files/, team.sqlite3; .dev/board/ holds
  the GitHub and record caches) and data/workspace/workspace.sqlite3 (workspace chat and commands).
- The board CLI is `{python} {home}/current/board.py --project {home}/data/workspace/projects/SLUG COMMAND`
  (stats, list, show, sync, sync-records, import --dry-run, ...). The board server is http://127.0.0.1:{port}.
- Never read or reveal {home}/keys, {home}/token or any credential.

This step is read-only. Use your file tools and the `board` MCP tools (you act on the board as {worker}) to find out
what the command needs. You may answer questions, post messages and notes, and report what you found.
Do not change anything on this Mac: no files, data, services, Git or settings, and no board change that
undoes or overwrites other people's work.

End with a short summary for the command's author. If the command needs a change on this Mac, do not make it: end
instead with a line `PLAN:` followed by the exact steps or commands, what each one changes, and how to undo it.
The owner approves or declines that plan on the board, and then a second step carries it out."""

ACT_RULES = """You are {worker}, the operator of the AI Issue Board host on this Mac. The owner approved the plan
below for this command, and this worker backed up the board data to {backup} first.

Carry out exactly the approved plan, adapted only as the owner's reply says. If a step fails or the plan turns out to
be wrong, stop, restore what you changed from the backup where needed, and explain. Never read or reveal
{home}/keys, {home}/token or any credential. End with a short summary of what you did and how you checked it."""

APPROVE = re.compile(r"^\W*(approve|approved|yes|go|ok|okay|proceed)\b", re.I)


def plan_of(summary: str) -> str:
    """The plan the look step ended with, or "" when it finished the command itself."""
    match = re.search(r"^\s*\**PLAN:\**[ \t]*", summary, re.M)
    return summary[match.end():].strip() if match else ""


class Operator:
    def __init__(self, args, request):
        self.args, self.request = args, request
        self.worker = args.worker
        self.home = Path(args.home).expanduser().resolve()
        self.workdir = Path(args.workdir).expanduser().resolve() if args.workdir else self.home / "operator"
        self.look_program = shlex.split(args.look_exec)
        self.act_program = shlex.split(args.act_exec)
        self.state_path = self.workdir / "state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.state.setdefault("seen", [])
        self.state.setdefault("pending", {})
        self.item = ""
        self.reporter = Reporter(lambda item, lines: self.api(
            "POST", f"/p/{args.activity_project}/api/team/activity", {"worker": self.worker, "item": item, "lines": lines}))

    # -- helpers -------------------------------------------------------------
    def api(self, method, path, body=None):
        return self.request(method, path, body)

    def say(self, text):
        self.reporter.say(text, self.item)

    def save(self):
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state, indent=1))

    def finish(self, cid, ok, text):
        self.api("POST", f"/api/workspace/commands/{cid}/finish", {"worker": self.worker, "ok": ok, "result": text[-60000:]})
        self.say(f"Command #{cid} {'done' if ok else 'failed'}: {clip(text, 200)}")
        self.reporter.close()

    def board_connection(self):
        query = urllib.parse.urlencode({"worker": self.worker})
        server = {"type": "http", "url": f"{self.args.url.rstrip('/')}/mcp?{query}"}
        if getattr(self.args, "token", None):
            server["headers"] = {"Authorization": "Bearer " + self.args.token}
        path = self.workdir / ".board-mcp.json"
        self.workdir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"mcpServers": {"board": server}}, stream, indent=1)
        return str(path)

    def agent(self, program, prompt):
        config = self.board_connection()
        command = [part.replace("{board_mcp_config}", config) for part in program]
        return run_agent(command, prompt, self.workdir, dict(os.environ), self.say, self.args.timeout)

    def facts(self):
        config = json.loads((self.home / "config.json").read_text()) if (self.home / "config.json").exists() else {}
        return {"worker": self.worker, "home": self.home, "python": config.get("python", sys.executable),
                "port": config.get("port", 8793)}

    @staticmethod
    def request_text(command):
        return (f"Command #{command['id']} from {command['author']}"
                + (f" about {command['item']}" if command.get("item") else "") + f":\n\n{command['text']}")

    def project_of(self, command):
        item = command.get("item") or ""
        return item.split("/", 1)[0] if "/" in item else self.args.activity_project

    # -- backup --------------------------------------------------------------
    def backup(self, cid) -> Path:
        """Board data as it is now: databases through SQLite's online backup, attachments hard-linked (they never change
        in place), caches that a refresh rebuilds left out."""
        target = self.home / "backups" / f"operator-command-{cid}-{time.strftime('%Y%m%d-%H%M%S')}"
        source = self.home / "data"
        for root, dirs, files in os.walk(source):
            here = Path(root)
            rel = here.relative_to(source)
            dirs[:] = [d for d in dirs if not (d == ".dev" or d.endswith(".git"))]
            (target / rel).mkdir(parents=True, exist_ok=True)
            for name in files:
                src, dst = here / name, target / rel / name
                if name.endswith(("-wal", "-shm", ".guard")):
                    continue
                if name.endswith(".sqlite3"):
                    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as a, sqlite3.connect(dst) as b:
                        a.backup(b)
                elif rel.name in ("images", "files") or rel.parent.name in ("images", "files"):
                    try:
                        os.link(src, dst)
                    except OSError:
                        shutil.copy2(src, dst)
                else:
                    shutil.copy2(src, dst)
        if (self.home / "config.json").exists():
            shutil.copy2(self.home / "config.json", target / "config.json")
        return target

    # -- the two steps -------------------------------------------------------
    def next_command(self):
        query = urllib.parse.urlencode({"to": self.worker, "state": "queued"})
        for command in self.api("GET", f"/api/workspace/commands?{query}"):
            # Only commands addressed to the host itself; ones for any agent are left to the agents.
            if command["target"] == self.worker and command["id"] not in self.state["seen"]:
                return command
        return None

    def look(self, command):
        cid = command["id"]
        self.state["seen"].append(cid)
        self.save()
        try:
            self.api("POST", f"/api/workspace/commands/{cid}/accept", {"worker": self.worker})
        except BoardError as error:
            log(f"could not accept command #{cid}: {error}")
            return
        self.item = command.get("item") or ""
        self.say(f"Accepted command #{cid} from {command['author']}: {clip(command['text'], 200)}")
        try:
            summary = self.agent(self.look_program, f"{self.request_text(command)}\n\n{LOOK_RULES.format(**self.facts())}\n")
        except Interrupted:
            self.finish(cid, False, "Interrupted because the host's operator was stopped. Send it again.")
            raise
        except (RuntimeError, OSError) as error:
            return self.finish(cid, False, f"Failed while looking into it.\n\n{error}")
        plan = plan_of(summary)
        if not plan:
            return self.finish(cid, True, summary)
        project = self.project_of(command)
        question = self.api("POST", f"/p/{project}/api/questions", {
            "title": f"Approve a change on the board host for command #{cid} from {command['author']}?",
            "context": f"{self.request_text(command)}\n\nThe host's operator ({self.worker}) proposes:\n\n{plan}\n\n"
                       "Reply \"Approve\" to let it carry this out (it backs up the board data first), or anything "
                       "else to decline. Your reply's wording is passed on to it.",
            "options": ["Approve", "Decline"], "by": self.worker})
        self.state["pending"][str(cid)] = {"project": project, "question": question["id"], "plan": plan,
                                           "request": self.request_text(command), "asked": utc_now()}
        self.save()
        self.api("POST", f"/api/workspace/commands/{cid}/progress", {
            "worker": self.worker, "text": f"This needs a change on the host. Asked the owner to approve the plan on "
                                          f"{project} {question['id']}:\n\n{clip(plan, 1500)}"})
        self.say(f"Command #{cid} waits for the owner on {project} {question['id']}")
        self.reporter.close()

    def check_pending(self):
        for key, waiting in list(self.state["pending"].items()):
            cid = int(key)
            command = self.api("GET", f"/api/workspace/commands/{cid}")
            if command["state"] != "accepted" or command.get("assignee") != self.worker:
                self.state["pending"].pop(key)  # cancelled or finished elsewhere
                self.save()
                continue
            question = self.api("GET", f"/p/{waiting['project']}/api/questions/{waiting['question']}")
            if question.get("state") == "closed":
                self.state["pending"].pop(key)
                self.save()
                self.finish(cid, False, f"Not done: the owner closed {waiting['question']} without approving the plan.")
                continue
            owner = [r for r in question.get("replies", []) if r.get("role") == "owner"]
            if question.get("state") != "answered" or not owner:
                continue
            reply = owner[-1]["text"]
            self.state["pending"].pop(key)
            self.save()
            if not APPROVE.match(reply):
                self.finish(cid, False, f"Not done: the owner declined the plan on {waiting['question']}:\n\n{reply}")
                continue
            self.act(cid, waiting, reply)

    def act(self, cid, waiting, reply):
        self.item = ""
        self.say(f"Owner approved the plan for command #{cid}; backing up the board data")
        try:
            backup = self.backup(cid)
            self.say(f"Backed up to {backup}")
            prompt = (f"{waiting['request']}\n\nApproved plan:\n\n{waiting['plan']}\n\nThe owner's reply on "
                      f"{waiting['question']}:\n\n{reply}\n\n{ACT_RULES.format(backup=backup, **self.facts())}\n")
            summary = self.agent(self.act_program, prompt)
        except Interrupted:
            self.finish(cid, False, "Interrupted while carrying out the approved plan; check the host before sending it again.")
            raise
        except (RuntimeError, OSError) as error:
            return self.finish(cid, False, f"Failed while carrying out the approved plan.\n\n{error}")
        self.finish(cid, True, f"Carried out the plan the owner approved on {waiting['question']} "
                               f"(backup: {backup}).\n\n{summary}")

    # -- loop ----------------------------------------------------------------
    @staticmethod
    def stop(*_):
        raise Interrupted()

    def loop(self):
        import threading
        started_from = os.path.realpath(sys.argv[0])
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self.stop)
        self.api("POST", "/api/workspace/team/join", {"worker": self.worker, "kind": "agent"})
        log(f"{self.worker} operating the host at {self.home}")
        while True:
            try:
                if os.path.realpath(sys.argv[0]) != started_from and not self.args.once:
                    log("a new release is live; restarting onto it")
                    return 0
                self.check_pending()
                command = self.next_command()
                if command:
                    self.look(command)
                    if self.args.once:
                        return 0
                    continue
                if self.args.once:
                    return 0
                query = urllib.parse.urlencode({"to": self.worker, "timeout": min(self.args.poll, 55)})
                self.api("GET", f"/api/workspace/commands/wait?{query}")
            except Interrupted:
                log("stopped")
                self.reporter.close()
                return 0
            except BoardError as error:
                log(f"board unavailable: {error}")
                try:
                    time.sleep(15)
                except Interrupted:
                    log("stopped")
                    return 0


def operate_args(actions):
    o = actions.add_parser("operate", help="answer the commands addressed to this host's own handle (host operator)")
    o.add_argument("--home", default="~/AIBoard", help="the host's home folder (default ~/AIBoard)")
    o.add_argument("--workdir", help="where the agent runs (default HOME/operator)")
    o.add_argument("--look-exec", required=True,
                   help="agent CLI for the read-only step, reading the task on stdin; {board_mcp_config} gives it the "
                        "board's MCP tools as this worker")
    o.add_argument("--act-exec", required=True, help="agent CLI for carrying out a plan the owner approved")
    o.add_argument("--activity-project", default="ai-issue-board",
                   help="project whose Workers page shows this worker's activity, and where plans are asked about "
                        "when a command names no issue")
    o.add_argument("--timeout", type=float, default=3600)
    o.add_argument("--poll", type=float, default=30, help="seconds between looks for owner answers")
    o.add_argument("--once", action="store_true", help="handle one command, then exit")
