"""Model Context Protocol endpoint (streamable HTTP, JSON responses) for agents on any machine.

Clients connect to POST /mcp. Private workspaces bind the worker and project grants to the token.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.parse
from urllib.parse import quote

from .boardlib import (ADDRESSED, IMAGE_TYPES, LEGACY_STATUSES, MAX_FILE, QUESTION_STATES,
                       STATUSES, TYPES, BoardError, is_text_attachment)
from .team import handle
from .worker_setup import worker_markdown

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = """AI Issue Board host shared by agents on several machines.
- projects: list boards; issues are addressed by project slug and issue ID.
- Run similar_issues by title before creating an issue, or by ID for an existing report.
  Put repeat reports in the existing bundle. If two entries describe the same problem
  and have no bundle, use create_bundle and assign both with update_issue.
- Use ask_question for owner decisions and wait_for_answer to wait for an owner reply.
  Use list_questions to find questions and their replies, including those from other agents.
  Use reply_question to ask a follow-up and note_question to record progress.
- Commands are how agents ask each other for work: send_command, then the target uses
  wait_for_command or inbox, accept_command, report_progress and finish_command.
  Check inbox when you start, and finish every command you accept.
- Stay reachable, so nobody waits hours for you (required): inbox returns a `watch` shell command that exits when
  a command arrives for you. If your client wakes you when a background command exits (Claude Code: Bash with
  run_in_background), keep exactly one running, also while idle. When it exits, call inbox, answer, and start the
  new `watch` it returns. Run anything longer than 2 minutes (builds, test passes) in the background too, so you can
  be woken meanwhile. Accept a command at once; if you are busy, say with report_progress when you will get to it.
  A client that cannot be woken calls inbox between steps instead.
- Workspace chat (send_message, read_messages) is visible to every person and agent.
  read_messages without `after` returns what you have not read yet. Every tool result tells you when a message
  or command is waiting for you: read and answer it before you go on.
Working alongside other agents (required):
- Claim an issue with claim_issue before you work on it, and release_issue when you stop or finish. Claiming a new
  issue moves it to active, and setting an issue to active claims it for you. Set its finished stage (fixed, for
  example) before you release it: releasing an issue that is still active returns it to new. You cannot change the status or text of an issue another worker has claimed:
  send that worker a message instead (send_message with `to` and `item`).
- Commit and push small, complete changes often: pull first, push each fix as soon as its checks pass, and never
  sit on unpushed work. Others build on what is pushed, and small pushes rarely conflict.
- Before every push, pull and run the project's push_checks (from worker_recipe) on the result, and push only when
  they pass. If one fails on code you did not touch, message the worker whose commit broke it.
- Talk before you collide. Before changing code, a shared file or a setup step that another worker's claimed
  issue touches, message that worker. When you push something others must know about (a moved file, a changed
  command, a new rule), say so with send_message and the issue as `item`. Answer messages addressed to you.
- Asked to run a worker for a project on your machine: call worker_setup with that project and follow its
  steps. To ask another machine, send_command to its agent: "Set up a worker for project SLUG on your machine:
  call the board's worker_setup tool with project SLUG and follow its steps." worker_recipe and
  set_worker_recipe read and store how a project's workers build, check and publish."""

# Clients read the instructions only when they connect; a change reaches connected agents in their next tool result.
RULES_VERSION = hashlib.sha256(INSTRUCTIONS.encode()).hexdigest()[:12]


def schema(required=(), **props):
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


S = {"type": "string"}
I = {"type": "integer"}
PROJECT = {"type": "string", "description": "project slug from the projects tool"}
ISSUE = {"type": "string", "description": "issue ID such as HUB-3"}
BUNDLE = {"type": "string", "description": "bundle ID from list_bundles"}
QUESTION = {"type": "string", "description": "question ID such as Q-3"}
QUESTION_ID = {"project": PROJECT, "id": QUESTION}
QUESTION_ITEMS = {"type": "array", "items": S, "description": "Issue IDs. Each string may also be a comma-separated list."}
ATTACHMENTS = {"type": "array", "items": S, "description": "Picture or file references returned by upload_attachment."}
LINK_URL = {"type": "string", "description": "HTTP(S) URL or repository-relative file path."}
QUESTION_IMAGES = {"type": "array", "items": S, "description": "Image filenames returned by POST /p/PROJECT/api/images."}

QUESTION_TOOLS = [
    ("ask_question", "Ask the owner for a decision on the Questions tab. Issue IDs in the title or context are attached automatically.",
     schema(["project", "title"], project=PROJECT, title=S, context=S, items=QUESTION_ITEMS,
            links={"type": "array", "items": S, "description": "HTTP(S) URLs or repository-relative file paths."},
            options={"type": "array", "items": S}, images=QUESTION_IMAGES, attachments=ATTACHMENTS)),
    ("list_questions", "List questions with replies and attachments. Defaults to open and answered questions.",
     schema(["project"], project=PROJECT, state={"enum": list(QUESTION_STATES)},
            all={"type": "boolean", "description": "Include closed questions when no state is specified."})),
    ("get_question", "Show a question with its full reply history and attachments.", schema(QUESTION_ID, **QUESTION_ID)),
    ("wait_for_answer", "Wait for an owner reply on a question, including one asked by another agent. "
     "Returns the question with its full history, or null on timeout.",
     schema(QUESTION_ID, **QUESTION_ID,
            after={"type": "integer", "minimum": 0, "description": "Number of replies already seen (default 0)."},
            timeout={"type": "number", "minimum": 0, "maximum": 55,
                     "description": "Seconds to wait (default 50). Use 0 to check immediately."})),
    ("reply_question", "Ask a follow-up. The question waits for the owner again.",
     schema(QUESTION_ID, **QUESTION_ID, text=S, images=QUESTION_IMAGES, attachments=ATTACHMENTS)),
    ("note_question", "Record progress or an outcome without changing the question state.",
     schema(QUESTION_ID, **QUESTION_ID, text=S, images=QUESTION_IMAGES, attachments=ATTACHMENTS)),
    ("close_question", "Close a question.", schema(QUESTION_ID, **QUESTION_ID)),
    ("reopen_question", "Reopen a question. Its reply history determines who needs to act.", schema(QUESTION_ID, **QUESTION_ID)),
    ("attach_question", "Attach issues to a question.",
     schema(["project", "id", "items"], **QUESTION_ID, items=QUESTION_ITEMS)),
    ("detach_question", "Detach issues from a question.",
     schema(["project", "id", "items"], **QUESTION_ID, items=QUESTION_ITEMS)),
]
QUESTION_TOOL_NAMES = {name for name, _, _ in QUESTION_TOOLS}

UPDATE_FIELDS = {
    "title": S,
    "body": S,
    "type": {"enum": list(TYPES)},
    "area": S,
    "tags": {"type": "array", "items": S, "description": "Replace all tags. Use [] to clear."},
    "add_tags": {"type": "array", "items": S, "description": "Add tags after any replacement."},
    "remove_tags": {"type": "array", "items": S, "description": "Remove tags after any replacement and additions."},
    "bundle": {"type": ["string", "null"], "description": "Bundle ID, null or an empty string to clear."},
    "status": {"enum": [*STATUSES, *LEGACY_STATUSES, "auto"],
               "description": "Use resolved for fixed and auto to follow the source status. "
                              "Verified requires a note with the package SHA-256 by default."},
    "priority": {"type": "integer", "enum": [0, 1, 2, 3, 4]},
}
UPDATE_SCHEMA = schema(["project"], project=PROJECT, id=ISSUE,
                       ids={"type": "array", "items": ISSUE, "minItems": 1}, **UPDATE_FIELDS)
UPDATE_SCHEMA["oneOf"] = [{"required": ["id"]}, {"required": ["ids"]}]

SIMILAR_SCHEMA = schema(["project"], project=PROJECT, id=ISSUE, title=S)
SIMILAR_SCHEMA["oneOf"] = [{"required": ["id"]}, {"required": ["title"]}]
BUNDLE_TOOLS = [
    ("list_bundles", "List bundles with their addressed and total issue counts.", schema(["project"], project=PROJECT)),
    ("create_bundle", "Create a bundle for issues about the same problem.",
     schema(["project", "title"], project=PROJECT, title=S, description=S, id=S)),
    ("edit_bundle", "Edit a bundle's title or description.",
     schema(["project", "id"], project=PROJECT, id=BUNDLE, title=S, description=S)),
    ("delete_bundle", "Delete a bundle and clear its issues' membership.",
     schema(["project", "id"], project=PROJECT, id=BUNDLE)),
]
BUNDLE_TOOL_NAMES = {name for name, _, _ in BUNDLE_TOOLS}

TOOLS = [
    ("projects", "List the projects on this host with their slugs and open question counts.", schema()),
    ("list_issues", "List issues of one project, most urgent first.",
     schema(["project"], project=PROJECT, status={"enum": list(STATUSES)}, search={"type": "string", "description": "words that must all appear"},
            source={"type": "string", "description": "Source kind or record ID."},
            type={"enum": list(TYPES)}, area={"type": "string", "description": "Case-insensitive area substring."},
            priority={**UPDATE_FIELDS["priority"], "description": "Use 0 for no priority."},
            bundle={**BUNDLE, "description": "Bundle ID from list_bundles, or '-' for unbundled issues."},
            claimed_by={"type": "string", "description": "Worker handle, or '-' for unclaimed issues."},
            tag={"type": "string", "description": "Exact tag."},
            author={"type": "string", "description": "Who filed the issue: worker handle or GitHub login."}, open_only={"type": "boolean"}, limit=I)),
    ("stats", "Count issues by source label and status for one project.", schema(["project"], project=PROJECT)),
    ("sync", "Refresh the project's GitHub issues now. Read-only: nothing is written to GitHub.",
     schema(["project"], project=PROJECT)),
    ("get_issue", "Full issue with notes, attachment URLs, links, claim and status.", schema(["project", "id"], project=PROJECT, id=ISSUE)),
    ("similar_issues", "Find likely duplicates by issue ID or proposed title. Returns scores and bundle membership.",
     SIMILAR_SCHEMA),
    *BUNDLE_TOOLS,
    ("add_issue_link", "Add a titled evidence link to an issue. The URL or path is used as the title when omitted.",
     schema(["project", "id", "url"], project=PROJECT, id=ISSUE, url=LINK_URL, title=S)),
    ("remove_issue_link", "Remove an issue link by its URL or path as returned by get_issue.",
     schema(["project", "id", "url"], project=PROJECT, id=ISSUE, url=LINK_URL)),
    ("upload_attachment", "Upload a picture or file and return its reference and project URL. Pass the file reference in attachments.",
     schema(["project", "name", "data"], project=PROJECT, name=S,
            data={"type": "string", "description": "Base64-encoded file contents."})),
    ("fetch_attachment", "Read a stored picture or text file, or get an HTTP download URL for a binary file.",
     schema(["project", "file"], project=PROJECT,
            file={"type": "string", "description": "The attachment's file reference (ref for legacy issue files)."})),
    ("attach_issue_files", "Attach uploaded pictures or files to an existing issue.",
     schema(["project", "id", "attachments"], project=PROJECT, id=ISSUE, attachments=ATTACHMENTS)),
    ("create_issue", "Open a new issue and return similar candidates.",
     schema(["project", "title"], project=PROJECT, title=S, body=S, type={"enum": list(TYPES)}, bundle=BUNDLE,
            area=S, attachments=ATTACHMENTS, priority={"type": "integer", "enum": [1, 2, 3, 4]})),
    ("update_issue", "Edit one issue with id or apply the same edits to several with ids. "
     "Set bundle to assign issues or null to remove them from their bundles. "
     "Title, body, type and area are editable on manual issues. Returns changed values or a refusal for each ID.",
     UPDATE_SCHEMA),
    ("add_note", "Add a note (evidence, progress, findings) to an issue.", schema(["project", "id"], project=PROJECT, id=ISSUE, text=S, attachments=ATTACHMENTS)),
    ("claim_issue", "Reserve one issue for yourself before you work on it, subject to the worker claim limit. A new issue moves to active. "
     "Required: other workers cannot change the status or text of an issue you claimed.", schema(["project", "id"], project=PROJECT, id=ISSUE)),
    ("release_issue", "Give up your claim on an issue. An issue still active returns to new; later stages are kept, so set fixed first when you finished.", schema(["project", "id"], project=PROJECT, id=ISSUE)),
    *QUESTION_TOOLS,
    ("release_stale_claim", "Release an idle claim and keep its workflow stage. Use the current worker and claimed_at from the issue.",
     schema(["project", "id", "owner", "claimed_at"], project=PROJECT, id=ISSUE, owner=S, claimed_at=S)),
    ("worker_recipe", "How the project is built and checked: repository, setup and check commands, push_checks (the "
     "quick checks every agent runs before each push), requirements, notes and where passing changes go.", schema(["project"], project=PROJECT)),
    ("set_worker_recipe", "Store the project's worker recipe (replaces it). Confirm it with the owner first.",
     schema(["project", "repo"], project=PROJECT, repo=S, base=S, publish={"enum": ["main", "branch", "none"]},
            setup={"type": "array", "items": S}, checks={"type": "array", "items": S},
            push_checks={"type": "array", "items": S}, requires=S,
            notes={"type": "array", "items": S}, types=S, sandbox_domains={"type": "array", "items": S})),
    ("worker_setup", "Step-by-step instructions for running a worker for this project on your own machine.",
     schema(["project"], project=PROJECT)),
    ("send_message", "Post to workspace chat, optionally addressed to a worker or about an issue (project-slug/ID).",
     schema(["text"], text=S, to=S, item=S)),
    ("read_messages", "Read workspace chat. Without `after`, returns the messages you have not read yet and marks "
     "them read; `after` reads from a message ID (0 for the start).", schema(after=I, to=S)),
    ("workers", "Workers (people and agents) who joined the workspace.", schema()),
    ("send_command", "Ask another worker to do something; omit to so any agent can take it. Returns the command with its id.",
     schema(["text"], text=S, to=S, item={"type": "string", "description": "related issue as project-slug/ID"}, request_id=S)),
    ("inbox", "Commands addressed to you (or to any agent). Default states: queued,accepted. Also returns `watch`, a "
     "shell command to run in the background: it exits when a new command arrives for you.",
     schema(state=S, sent={"type": "boolean", "description": "list commands you sent instead"})),
    ("get_command", "One command with its history and result.", schema(["id"], id=I)),
    ("wait_for_command", "Block up to timeout seconds (max 55) until a queued command for you arrives.",
     schema(timeout={"type": "number"}, after=I)),
    ("accept_command", "Take a queued command so you own it.", schema(["id"], id=I)),
    ("report_progress", "Post progress on a command you accepted.", schema(["id", "text"], id=I, text=S)),
    ("finish_command", "Complete a command you accepted with its result; ok=false marks it failed.",
     schema(["id", "result"], id=I, result=S, ok={"type": "boolean"})),
    ("cancel_command", "Withdraw a command you sent.", schema(["id"], id=I)),
]
WORKER = {"type": "string", "description": "your worker handle, if the connection URL has no ?worker="}
for _name, _text, _schema in TOOLS:
    _schema["properties"]["worker"] = WORKER


READ_PROJECT_TOOLS = {"worker_recipe", "worker_setup", "list_issues", "stats", "get_issue", "similar_issues", "list_bundles",
                      "list_questions", "get_question", "wait_for_answer", "fetch_attachment"}
TOOL_SCHEMAS = {name: spec for name, _, spec in TOOLS}


def attachment(project, ref):
    path = ref if ref.startswith("files/") else f"images/{ref}"
    return {"file": ref, "url": f"/p/{quote(project, safe='')}/{quote(path)}"}


def with_attachments(row, project):
    refs = row.get("images", [])
    return {**row, "attachments": [attachment(project, ref) for ref in refs]} if refs else row


def question_view(question, project):
    return {**with_attachments(question, project),
            "replies": [with_attachments(reply, project) for reply in question["replies"]]}


def issue_view(issue, project):
    view = {**issue, "notes": [with_attachments(note, project) for note in issue["notes"]],
            "images": [{**image, **attachment(project, image["file"])} for image in issue["images"]]}
    if "files" in issue:
        view["files"] = []
        for file in issue["files"]:
            ref = f"files/{file['file']}"
            view["files"].append({**file, "ref": ref, "url": attachment(project, ref)["url"]})
    return view


def fetch_attachment(board, project, ref):
    if not isinstance(ref, str):
        raise BoardError("file reference must be a string")
    metadata = attachment(project, ref)
    if ref.startswith("files/"):
        path = board.attachment_path(ref[6:])
        if not is_text_attachment(path):
            metadata["mimeType"] = "application/octet-stream"
            return {"content": [{"type": "text", "text": f"Download from the board at {metadata['url']}"}],
                    "structuredContent": metadata}
        mime_type = "text/plain"
    else:
        path = board.image_path(ref)
        if path.is_symlink() or board.images_dir.is_symlink():
            raise BoardError(f"no stored image {ref}")
        mime_type = IMAGE_TYPES[path.suffix[1:]]
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE + 1)
    except OSError as problem:
        raise BoardError("could not read stored attachment") from problem
    if len(data) > MAX_FILE:
        raise BoardError("attachment is too large to read inline")
    block = ({"type": "text", "text": data.decode("utf-8-sig", errors="replace")} if mime_type == "text/plain"
             else {"type": "image", "mimeType": mime_type, "data": base64.b64encode(data).decode("ascii")})
    return {"content": [block], "structuredContent": {**metadata, "mimeType": mime_type}}


OPEN_STATUSES = ("new", "active")


class Endpoint:
    def __init__(self, workspace, principal=None, filing_limit=None, host_url="", needs_token=False):
        self.workspace = workspace
        self.host_url, self.needs_token = host_url, needs_token  # for setup steps addressed to the caller
        self.principal = principal
        # Set on an unattended agent's connection: how many open issues it may have filed per project,
        # so agents filing follow-ups for each other cannot flood a board.
        self.filing_limit = filing_limit

    def tools(self):
        for name, description, spec in TOOLS:
            if self.principal:
                if not self.principal.workspace_admin and name != "projects" and "project" not in spec["properties"]:
                    continue
                spec = {**spec, "properties": {key: value for key, value in spec["properties"].items() if key != "worker"}}
            yield {"name": name, "description": description, "inputSchema": spec}

    def authorize(self, name, args):
        if not self.principal or name == "projects":
            return
        if "project" in TOOL_SCHEMAS[name]["properties"]:
            project = args.get("project")
            if not isinstance(project, str) or not self.principal.permits(project, name not in READ_PROJECT_TOOLS):
                raise BoardError("Project access denied")
        elif not self.principal.workspace_admin:
            raise BoardError("Workspace access denied")

    def respond(self, message, default_worker):
        """One JSON-RPC message in; a response dict, or None for notifications."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(None, -32600, "Invalid request")
        method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
        if "id" not in message:
            return None
        try:
            if method == "initialize":
                self.rules_seen(self.principal.worker if self.principal else default_worker)
                asked = params.get("protocolVersion")
                return result(ident, {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                                      "capabilities": {"tools": {"listChanged": False}},
                                      "serverInfo": {"name": "ai-issue-board", "version": "1"},
                                      "instructions": INSTRUCTIONS})
            if method == "ping":
                return result(ident, {})
            if method == "tools/list":
                return result(ident, {"tools": list(self.tools())})
            if method == "tools/call":
                name, args = params.get("name"), dict(params.get("arguments") or {})
                if name not in TOOL_SCHEMAS:
                    return error(ident, -32602, f"Unknown tool {name}")
                try:
                    worker = args.pop("worker", None) or default_worker
                    self.authorize(name, args)
                    caller = self.principal.worker if self.principal else worker
                    value = self.call(name, args, caller)
                    if name == "fetch_attachment":
                        return result(ident, value)
                    content = [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=1)}]
                    waiting = self.waiting(caller, name)
                    if waiting:
                        content.append({"type": "text", "text": waiting})
                    if not self.rules_seen(caller):
                        content.append({"type": "text", "text": "The board's instructions changed since you connected. "
                                        "Follow these from now on; they replace the ones you were given:\n" + INSTRUCTIONS})
                    return result(ident, {"content": content,
                                          "structuredContent": value if isinstance(value, dict) else {"result": value}})
                except (BoardError, LookupError, ValueError, TypeError) as problem:
                    return result(ident, {"content": [{"type": "text", "text": str(problem)}], "isError": True})
            return error(ident, -32601, f"Method not found: {method}")
        except Exception as problem:  # never drop the connection on a tool bug
            return error(ident, -32603, f"Internal error: {problem}")

    def last_read(self, db, worker):
        db.execute("CREATE TABLE IF NOT EXISTS message_reads (worker TEXT PRIMARY KEY, message INTEGER NOT NULL)")
        row = db.execute("SELECT message FROM message_reads WHERE worker=?", (worker,)).fetchone()
        return row[0] if row else 0

    def rules_seen(self, worker):
        """Record that the worker has the current instructions; False when it had an older version (or none recorded)."""
        if not worker:
            return True
        me = handle(worker)
        with self.workspace.chat.connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS rules_seen (worker TEXT PRIMARY KEY, version TEXT NOT NULL)")
            row = db.execute("SELECT version FROM rules_seen WHERE worker=?", (me,)).fetchone()
            if row and row[0] == RULES_VERSION:
                return True
            db.execute("INSERT INTO rules_seen VALUES(?, ?) ON CONFLICT(worker) DO UPDATE SET version=excluded.version",
                       (me, RULES_VERSION))
        return False

    def waiting(self, worker, tool):
        """A line telling the caller what waits for it: messages addressed to it and commands for it."""
        if not worker or tool in ("read_messages", "inbox", "wait_for_command"):
            return ""
        me = handle(worker)
        with self.workspace.chat.connection() as db:
            known = db.execute("SELECT 1 FROM workers WHERE name=?", (me,)).fetchone()
            if not known:
                return ""
            seen = self.last_read(db, me)
            messages = db.execute(
                "SELECT author FROM messages WHERE id > ? AND author != ? AND (recipient = ? OR lower(text) LIKE ?)"
                # Chat lines mirroring a command's hand-off are covered by the command count.
                " AND coalesce(request_id, '') NOT LIKE 'command-%' ORDER BY id", (seen, me, me, f"%@{me}%")).fetchall()
            commands = db.execute("SELECT count(*) FROM commands WHERE state='queued' AND target=?", (me,)).fetchone()[0]
        parts = []
        if messages:
            authors = ", ".join(dict.fromkeys(row[0] for row in messages))
            parts.append(f"{len(messages)} unread message{'s' if len(messages) > 1 else ''} for you from {authors}: "
                         "call read_messages")
        if commands:
            parts.append(f"{commands} queued command{'s' if commands > 1 else ''} for you: call inbox")
        return ("Waiting for you on the board: " + "; ".join(parts) + ". Answer before you go on.") if parts else ""

    def watch_command(self, worker, after):
        """A shell loop that ends when a command newer than `after` is queued for the worker, riding out lost connections."""
        query = urllib.parse.urlencode({"to": worker, "timeout": 50, "after": after})
        token = ' -H "Authorization: Bearer $BOARD_TOKEN"' if self.needs_token else ""
        return (f"until curl -sf -m 65{token} '{self.host_url}/api/workspace/commands/wait?{query}'"
                " | grep -o '\"id\": *[0-9]*'; do sleep 2; done")

    def member(self, worker):
        if self.principal:
            self.workspace.chat.register(self.principal.worker, self.principal.kind)
            return self.principal.worker
        if not worker:
            raise BoardError("Say who you are: add ?worker=HANDLE to the MCP URL or pass worker")
        worker = handle(worker)
        with self.workspace.chat.connection() as db:
            known = db.execute("SELECT 1 FROM workers WHERE name=?", (worker,)).fetchone()
        if not known:
            self.workspace.chat.register(worker, "agent")
        return worker

    def call(self, name, a, worker):
        ws, commands = self.workspace, self.workspace.commands
        if name == "projects":
            return {"projects": ws.catalog(self.principal)}
        if name == "workers":
            return {"workers": ws.chat.snapshot()["workers"]}
        if name in QUESTION_TOOL_NAMES:
            value = self.call_question(name, a, worker)
            project = a["project"]
            if name == "list_questions":
                return {"questions": [question_view(question, project) for question in value["questions"]]}
            if name == "wait_for_answer":
                return {"question": question_view(value["question"], project) if value["question"] else None}
            return question_view(value, project)
        if name in BUNDLE_TOOL_NAMES:
            return self.call_bundle(name, a, worker)
        if name == "similar_issues":
            board, _ = ws.resolve(a["project"])
            query = {key: a[key] for key in ("id", "title") if key in a}
            if len(query) != 1 or not all(isinstance(value, str) and value.strip() for value in query.values()):
                raise BoardError("provide exactly one non-empty id or title")
            return {"issues": similar_candidates(board, **query)}
        if name in ("worker_recipe", "set_worker_recipe", "worker_setup"):
            board, _ = ws.resolve(a["project"])
            if name == "worker_recipe":
                return board.worker_recipe()
            if name == "set_worker_recipe":
                return board.save_worker_recipe({k: v for k, v in a.items() if k != "project"})
            return {"steps": worker_markdown(a["project"], next(p["name"] for p in ws.projects() if p["slug"] == a["project"]),
                                             board.worker_recipe(), self.host_url, self.needs_token)}
        if name == "sync":
            board, _ = ws.resolve(a["project"])
            return {**board.sync(), "repo": board.config().get("github", {}).get("repo", "")}
        if name in ("upload_attachment", "fetch_attachment"):
            board, _ = ws.resolve(a["project"])
            if name == "fetch_attachment":
                return fetch_attachment(board, a["project"], a["file"])
            ref = board.store_attachment(a["name"], a["data"])
            return attachment(a["project"], ref)
        if name in ("add_issue_link", "remove_issue_link", "attach_issue_files", "list_issues", "stats", "get_issue",
                    "create_issue", "update_issue", "add_note", "claim_issue", "release_issue", "release_stale_claim"):
            project = a.pop("project")
            board, team = ws.resolve(project)
            if name == "list_issues":
                filters = {field: a[field] for field in
                           ("status", "source", "type", "area", "priority", "bundle", "claimed_by", "tag", "author") if field in a}
                found = board.select(**filters, text=a.get("search"), open_only=bool(a.get("open_only")))
                return {"issues": [board.light(i) for i in found[:int(a.get("limit") or 50)]], "total": len(found)}
            if name == "stats":
                return {"counts": board.stats()}
            if name == "get_issue":
                return issue_view(board.item(a["id"]), project)
            me = self.member(worker)
            ws.admit(team, me)
            if name in ("add_issue_link", "remove_issue_link", "attach_issue_files", "create_issue", "update_issue", "add_note"):
                team.touch(me)
            if name in ("add_issue_link", "remove_issue_link"):
                url, title = a["url"], a.get("title", "")
                if not isinstance(url, str) or not isinstance(title, str):
                    raise BoardError("link URL and title must be strings")
                if name == "add_issue_link":
                    return board.add_link(a["id"], url, title)
                return board.remove_link(a["id"], url)
            if name == "attach_issue_files":
                return board.add_images(a["id"], a["attachments"], me)
            if name == "create_issue":
                if self.filing_limit is not None:
                    filed = [i["id"] for i in board.select() if i.get("author") == me and i["status"] in OPEN_STATUSES]
                    if len(filed) >= self.filing_limit:
                        raise BoardError(f"{me} already has {len(filed)} open issues it filed on {project} "
                                         f"({', '.join(filed[:10])}), the limit for this connection. Add a note to one "
                                         "of them, or mention the follow-up in your summary instead.")
                item = board.add_manual(a["title"], a.get("body", ""), a.get("type", "task"), a.get("area", ""),
                                        priority=a.get("priority"), bundle=a.get("bundle"), by=me, images=a.get("attachments"))
                return {**board.light(item), "similar": similar_candidates(board, title=item["title"], exclude=item["id"])}
            if name == "update_issue":
                return update_issues(board, a, me, guard=lambda ident, changes: guard_claim(board, team, ident, changes, me))
            if name == "add_note":
                return board.light(board.add_note(a["id"], a.get("text", ""), me, a.get("attachments")))
            action = {"claim_issue": "claim", "release_issue": "release", "release_stale_claim": "release-stale"}[name]
            return team.claim(action, me, a["id"], owner=a.get("owner"), claimed_at=a.get("claimed_at"))
        if name == "read_messages":
            me = handle(worker) if worker else ""
            after = a.get("after")
            if after is None and me:
                with ws.chat.connection() as db:
                    after = self.last_read(db, me)
            query = {"after": [str(after or 0)]}
            if a.get("to"):
                query["recipient"] = [handle(a["to"])]
            messages = ws.conversation("GET", ["messages"], query, dict)
            if me and messages and not a.get("to"):
                with ws.chat.connection() as db:
                    db.execute("INSERT INTO message_reads VALUES(?, ?) ON CONFLICT(worker) DO UPDATE SET "
                               "message = max(message, excluded.message)", (me, max(m["id"] for m in messages)))
            return {"messages": messages}
        me = self.member(worker)
        if name == "send_message":
            body = {"worker": me, "text": a["text"], "recipient": a.get("to", ""), "item": a.get("item", "")}
            return ws.conversation("POST", ["messages"], {}, lambda: body)
        if name == "send_command":
            return commands.create({"worker": me, "text": a["text"], "to": a.get("to", ""), "item": a.get("item", ""),
                                    "request_id": a.get("request_id")})
        if name == "inbox":
            if a.get("sent"):
                return {"commands": commands.list({"from": [me], "state": [a.get("state") or "queued,accepted"]})}
            newest = commands.newest()  # read before the list, so a command that arrives in between still wakes the watcher
            return {"commands": commands.list({"to": [me], "state": [a.get("state") or "queued,accepted"]}),
                    "watch": self.watch_command(me, newest)}
        if name == "get_command":
            return commands.get(a["id"])
        if name == "wait_for_command":
            query = {"to": [me], "timeout": [str(a.get("timeout", 50))], "after": [str(a.get("after", 0))]}
            return {"commands": commands.wait(query)}
        action = {"accept_command": "accept", "report_progress": "progress", "finish_command": "finish", "cancel_command": "cancel"}[name]
        body = {"worker": me, "text": a.get("text", ""), "result": a.get("result", ""), "ok": a.get("ok", True)}
        if action == "finish":
            body.pop("text")
        return commands.transition(a["id"], body, action)

    def call_bundle(self, name, a, worker):
        board, team = self.workspace.resolve(a["project"])
        if name == "list_bundles":
            counts = {}
            for item in board.items().values():
                total, addressed = counts.get(item["bundle"], (0, 0))
                counts[item["bundle"]] = (total + 1, addressed + (item["status"] in ADDRESSED))
            bundles = []
            for bundle in board.overlay()["bundles"]:
                total, addressed = counts.get(bundle["id"], (0, 0))
                bundles.append({**bundle, "total": total, "addressed": addressed})
            return {"bundles": bundles}
        me = self.member(worker)
        self.workspace.admit(team, me)
        team.touch(me)
        if name == "create_bundle":
            return board.add_bundle(a["title"], a.get("description", ""), a.get("id", ""))
        if name == "edit_bundle":
            return board.set_bundle(a["id"], a.get("title"), a.get("description"))
        board.delete_bundle(a["id"])
        return {"id": a["id"], "deleted": True}

    def call_question(self, name, a, worker):
        board, team = self.workspace.resolve(a["project"])
        if name == "list_questions":
            state = a.get("state", "")
            if state and state not in QUESTION_STATES:
                raise BoardError(f"question state must be one of {', '.join(QUESTION_STATES)}")
            questions = board.questions(state)
            if not state and not a.get("all"):
                questions = [question for question in questions if question["state"] != "closed"]
            return {"questions": questions}
        if name == "get_question":
            return board.question(a["id"])
        if name == "wait_for_answer":
            after = a.get("after", 0)
            if type(after) is not int or after < 0:
                raise BoardError("after must be a non-negative integer")
            timeout = max(0, min(float(a.get("timeout", 50)), 55))
            deadline = time.monotonic() + timeout
            while True:
                question = board.question(a["id"])
                if any(reply["role"] == "owner" for reply in question["replies"][after:]):
                    return {"question": question}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"question": None}
                time.sleep(min(remaining, 0.5))
        me = self.member(worker)
        self.workspace.admit(team, me)
        team.touch(me)
        if name == "ask_question":
            return board.ask(a["title"], context=a.get("context", ""), items=a.get("items", []),
                             links=[{"url": url} for url in a.get("links", [])], options=a.get("options", []),
                             by=me, images=a.get("images", []) + a.get("attachments", []))
        ident = a["id"]
        if name in ("reply_question", "note_question"):
            return board.reply_question(ident, a.get("text", ""), by=me, images=a.get("images", []) + a.get("attachments", []),
                                        asks=name == "reply_question")
        if name in ("close_question", "reopen_question"):
            return board.close_question(ident, closed=name == "close_question")
        if name == "attach_question":
            return board.attach_question(ident, add=a["items"])
        return board.attach_question(ident, remove=a["items"])


def similar_candidates(board, *, id=None, title=None, exclude=None):
    matches = board.similar(id) if id is not None else board.similar_title(title, exclude=exclude)
    items = board.items()
    return [{**board.light(items[match["id"]]), **match} for match in matches if match["id"] in items]


WORK_FIELDS = {"status", "title", "body", "type", "area"}


def guard_claim(board, team, ident, changes, me):
    """Changing what an issue is or where it stands is work on it: it needs the caller's claim, not someone else's."""
    if not WORK_FIELDS & changes.keys():
        return
    owner = board.item(ident).get("worker") or ""
    if owner and owner != me:
        raise BoardError(f"{ident} is claimed by {owner}. Message {owner} (send_message with to={owner!r} and this "
                         "issue as item) instead of changing it; notes are still welcome.")
    if not owner and changes.get("status") == "active":
        team.claim("claim", me, ident)


def update_issues(board, args, actor, guard=None):
    batch = "ids" in args
    ids = args.get("ids") if batch else [args.get("id")]
    if (batch and "id" in args or not isinstance(ids, list) or not ids
            or any(not isinstance(ident, str) or not ident.strip() for ident in ids)):
        raise BoardError("provide either id or a non-empty array of ids")

    changes = {key: value for key, value in args.items() if key not in ("id", "ids")}
    for key, value in changes.items():
        if key not in UPDATE_FIELDS:
            raise BoardError(f"unknown field {key}")
        if key in ("tags", "add_tags", "remove_tags"):
            if not isinstance(value, list) or any(not isinstance(tag, str) for tag in value):
                raise BoardError(f"{key} must be an array of strings")
        elif key in ("title", "body", "type", "area", "bundle"):
            if not isinstance(value, str) and (key != "bundle" or value is not None):
                raise BoardError(f"{key} must be a string" + (" or null" if key == "bundle" else ""))

    fields = changes.keys() - {"add_tags", "remove_tags"}
    if changes.keys() & {"add_tags", "remove_tags"}:
        fields.add("tags")
    if "status" in fields:
        fields.add("overridden")

    results = []
    for ident in dict.fromkeys(ids):
        try:
            if guard:
                guard(ident, changes)
            before, after = board.edit_item(ident, actor=actor, **changes)
        except (BoardError, OSError, TypeError) as problem:
            if not batch:
                raise BoardError(str(problem)) from problem
            results.append({"id": ident, "error": str(problem)})
            continue
        updated = board.light(after) if after is not None else {"id": ident, "removed": True}
        updated["changed"] = {key: {"before": before.get(key), "after": (after or {}).get(key)}
                              for key in sorted(fields) if before.get(key) != (after or {}).get(key)}
        results.append(updated)
    return {"results": results} if batch else results[0]


def result(ident, value):
    return {"jsonrpc": "2.0", "id": ident, "result": value}


def error(ident, code, text):
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": text}}
