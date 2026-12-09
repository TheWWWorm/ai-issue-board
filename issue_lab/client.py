"""Network commands for scripts and workers using the shared host."""
import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path

from .boardlib import Board, BoardError, MAX_IMAGE
from .host_operator import Operator, operate_args
from .maintainer import Maintainer, maintain_args


def team_args(sub):
    team = sub.add_parser("team", help="collaborate through the running project server")
    team.add_argument("--url", default=os.environ.get("BOARD_URL", "http://127.0.0.1:8791"))
    team.add_argument("--worker", default=os.environ.get("BOARD_AUTHOR"))
    team.add_argument("--workspace", action="store_true", help="use workspace-wide messaging and worker directory")
    team.add_argument("--token", default=os.environ.get("BOARD_TOKEN"),
                      help="access token of a network host (default: BOARD_TOKEN, or the file named by BOARD_TOKEN_FILE)")
    actions = team.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="show workers and the latest messages")
    join = actions.add_parser("join", help="register a human or agent handle")
    join.add_argument("--kind", choices=["agent", "human"], default="agent")
    for action in ("claim", "release"):
        actions.add_parser(action).add_argument("item")
    send = actions.add_parser("send")
    send.add_argument("text", nargs="?", default="")
    send.add_argument("--image", action="append", default=[], metavar="FILE", help="attach a picture; repeat for more")
    send.add_argument("--to", dest="recipient", default="")
    send.add_argument("--item", default="")
    send.add_argument("--request-id", help="reuse this key when retrying the same message")
    read = actions.add_parser("messages")
    read.add_argument("--after", type=int, default=0)
    read.add_argument("--before", type=int, default=0)
    read.add_argument("--to", dest="recipient", default="")
    read.add_argument("--item", default="")
    command = actions.add_parser("command", help="ask another worker (or any agent) to do something")
    command.add_argument("text", help="what to do; use - to read it from stdin")
    command.add_argument("--to", default="", help="worker handle; omit to let any agent take it")
    command.add_argument("--item", default="", help="related issue as project-slug/ISSUE-ID")
    command.add_argument("--request-id", help="reuse this key when retrying the same command")
    command.add_argument("--wait", action="store_true", help="block until the command is done, failed or cancelled")
    inbox = actions.add_parser("inbox", help="list commands for this worker (or all with --all)")
    inbox.add_argument("--state", default="queued,accepted", help="comma-separated: queued, accepted, done, failed, cancelled")
    inbox.add_argument("--all", action="store_true", help="every worker's commands")
    inbox.add_argument("--sent", action="store_true", help="commands this worker sent")
    inbox.add_argument("--after", type=int, default=0)
    actions.add_parser("show-command", help="one command with its history").add_argument("id", type=int)
    actions.add_parser("accept", help="take a queued command").add_argument("id", type=int)
    progress = actions.add_parser("progress", help="report progress on an accepted command")
    progress.add_argument("id", type=int)
    progress.add_argument("text")
    finish = actions.add_parser("finish", help="complete an accepted command with its result")
    finish.add_argument("id", type=int)
    finish.add_argument("result", nargs="?", default="", help="result text; use - to read it from stdin")
    finish.add_argument("--failed", action="store_true")
    actions.add_parser("cancel", help="withdraw a command you sent").add_argument("id", type=int)
    wait = actions.add_parser("wait", help="block until a queued command arrives for this worker, then print it")
    wait.add_argument("--timeout", type=float, default=0, help="seconds; 0 waits indefinitely")
    listen = actions.add_parser("listen", help="serve commands: accept each one and run a local agent on it")
    listen.add_argument("--exec", dest="program", required=True,
                        help='program that receives the command on stdin, for example "claude -p" or "codex exec -"')
    listen.add_argument("--allow-from", required=True,
                        help="comma-separated worker handles whose commands may run here")
    listen.add_argument("--cwd", type=Path, default=Path.cwd(), help="directory the program runs in")
    listen.add_argument("--timeout", type=float, default=3600, help="seconds before a run is stopped and marked failed")
    listen.add_argument("--once", action="store_true", help="handle one command, then exit")
    maintain_args(actions)
    operate_args(actions)
    api = actions.add_parser("api", help="call any board JSON endpoint on the host")
    api.add_argument("method", choices=["GET", "POST", "PATCH", "DELETE"])
    api.add_argument("path", help="path starting with /api/")
    api.add_argument("body", nargs="?", default="{}", help="JSON object, or - to read stdin")


COMMANDS = "/api/workspace/commands"
FINAL = ("done", "failed", "cancelled")


def need_worker(args):
    if not args.worker:
        raise BoardError("Set BOARD_AUTHOR or pass team --worker HANDLE")
    return args.worker


def text_arg(value):
    import sys
    return sys.stdin.read() if value == "-" else value


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def next_command(args, timeout=0, after=0):
    """Long-poll the host until a queued command for this worker (with an id above after) arrives."""
    import time
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        left = 50 if deadline is None else max(0.0, min(50, deadline - time.monotonic()))
        query = urllib.parse.urlencode({"to": need_worker(args), "state": "queued", "timeout": left, "after": after})
        try:
            found = request_json(args, "GET", f"{COMMANDS}/wait?{query}", timeout=left + 15)
        except BoardError as error:
            if "Cannot reach" not in str(error):
                raise
            time.sleep(5)  # host restarting (for example during an update)
            found = []
        if found:
            return found[0]
        if deadline is not None and time.monotonic() >= deadline:
            return None


def listen(args):
    import shlex
    import subprocess
    import sys
    allowed = {name.strip().lower() for name in args.allow_from.split(",") if name.strip()}
    program = shlex.split(args.program)
    # Join the workspace so others can address commands to this handle.
    request_json(args, "POST", "/api/workspace/team/join", {"worker": need_worker(args), "kind": "agent"})
    skipped = 0  # commands are handled in id order; anything at or below this was refused here
    while True:
        command = next_command(args, after=skipped)
        if command["author"] not in allowed:
            print(f"board: leaving command #{command['id']} from {command['author']} queued (not in --allow-from)", file=sys.stderr)
            skipped = command["id"]
            continue
        try:
            request_json(args, "POST", f"{COMMANDS}/{command['id']}/accept", {"worker": args.worker})
        except BoardError as error:
            print(f"board: could not accept #{command['id']}: {error}", file=sys.stderr)
            skipped = max(skipped, command["id"])
            continue
        emit({"running": command["id"], "from": command["author"], "text": command["text"]})
        prompt = (f"Command #{command['id']} from {command['author']} via AI Issue Board"
                  + (f" (issue {command['item']})" if command["item"] else "") + ":\n\n" + command["text"])
        try:
            run = subprocess.run(program, input=prompt, capture_output=True, text=True, cwd=args.cwd,
                                 timeout=args.timeout, encoding="utf-8", errors="replace")
            ok, output = run.returncode == 0, (run.stdout + ("\n" + run.stderr if run.returncode else "")).strip()
            if not ok:
                output += f"\n(exit status {run.returncode})"
        except subprocess.TimeoutExpired:
            ok, output = False, f"Stopped after {args.timeout:g} seconds"
        except OSError as error:
            ok, output = False, f"Could not start {program[0]}: {error}"
        result = request_json(args, "POST", f"{COMMANDS}/{command['id']}/finish",
                              {"worker": args.worker, "ok": ok, "result": output[-60000:] or "(no output)"})
        emit({"finished": result["id"], "state": result["state"]})
        if args.once:
            return 0


def run_commands(args):
    import time
    action = args.action
    if action == "command":
        body = {"worker": need_worker(args), "to": args.to, "text": text_arg(args.text), "item": args.item,
                "request_id": args.request_id}
        result = request_json(args, "POST", COMMANDS, body)
        while args.wait and result["state"] not in FINAL:
            time.sleep(3)
            result = request_json(args, "GET", f"{COMMANDS}/{result['id']}")
        emit(result)
        return 0 if result["state"] != "failed" else 2
    if action == "inbox":
        query = {"state": args.state, "after": args.after}
        if args.sent:
            query["from"] = need_worker(args)
        elif not args.all:
            query["to"] = need_worker(args)
        emit(request_json(args, "GET", COMMANDS + "?" + urllib.parse.urlencode(query)))
        return 0
    if action == "show-command":
        emit(request_json(args, "GET", f"{COMMANDS}/{args.id}"))
        return 0
    if action == "wait":
        found = next_command(args, args.timeout)
        emit(found or [])
        return 0 if found else 3
    if action == "listen":
        return listen(args)
    body = {"worker": need_worker(args)}
    if action == "progress":
        body["text"] = args.text
    if action == "finish":
        body.update(ok=not args.failed, result=text_arg(args.result))
    emit(request_json(args, "POST", f"{COMMANDS}/{args.id}/{action}", body))
    return 0


def access_token(token):
    if not token and os.environ.get("BOARD_TOKEN_FILE"):
        return Path(os.environ["BOARD_TOKEN_FILE"]).expanduser().read_text(encoding="utf-8").strip()
    return token


def run_team(args):
    args.token = access_token(args.token)
    if args.action == "maintain":
        need_worker(args)
        return Maintainer(args, lambda method, path, body=None: request_json(args, method, path, body, timeout=90)).loop()
    if args.action == "operate":
        need_worker(args)
        return Operator(args, lambda method, path, body=None: request_json(args, method, path, body, timeout=90)).loop()
    if args.action in ("command", "inbox", "show-command", "accept", "progress", "finish", "cancel", "wait", "listen"):
        return run_commands(args)
    path = "/api/workspace/team" if args.workspace else "/api/team"
    method, body = "GET", None
    if args.action == "api":
        import sys
        if not args.path.startswith("/api/"):
            raise BoardError("Use a path starting with /api/")
        method, path = args.method, args.path
        if method != "GET":
            try:
                body = json.loads(sys.stdin.read() if args.body == "-" else args.body)
            except ValueError as error:
                raise BoardError("Expected JSON input") from error
    elif args.action == "messages":
        path += "/messages?" + urllib.parse.urlencode({k: getattr(args, k) for k in ("after", "before", "recipient", "item")})
    elif args.action != "status":
        if not args.worker:
            raise BoardError("Set BOARD_AUTHOR or pass team --worker HANDLE")
        method = "POST"
        path += "/" + ("messages" if args.action == "send" else args.action)
        body = {k: getattr(args, k) for k in ("kind", "worker", "item", "recipient", "text", "request_id") if hasattr(args, k)}
    if args.action == "send" and args.image:
        prefix = (request_json(args, "GET", "/api/workspace")["current"] + "/") if args.workspace else ""
        body["images"] = []
        for filename in args.image:
            file = Path(filename)
            if not file.is_file() or file.stat().st_size > MAX_IMAGE:
                raise BoardError(f"Choose a picture of up to 15 MB: {filename}")
            data = base64.b64encode(file.read_bytes()).decode("ascii")
            uploaded = request_json(args, "POST", "/api/images", {"data": data})
            body["images"].append(prefix + uploaded["file"])
    print(json.dumps(request_json(args, method, path, body), ensure_ascii=False))
    return 0


def request_json(args, method, path, body=None, timeout=60):
    headers = {"Content-Type": "application/json", "X-Board-Worker": args.worker or "agent"}
    if getattr(args, "token", None):
        headers["Authorization"] = "Bearer " + args.token
    request = urllib.request.Request(args.url.rstrip("/") + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise BoardError(f"HTTP {error.code}: {error.read().decode(errors='replace')}") from error
    except OSError as error:
        raise BoardError(f"Cannot reach board host: {error}") from error


class RemoteBoard:
    """Board operations used by the network CLI."""

    light = staticmethod(Board.light)
    images_dir = None

    def __init__(self, url):
        self.url = url
        self.worker = os.environ.get("BOARD_AUTHOR", "agent")
        self.token = access_token(os.environ.get("BOARD_TOKEN"))

    def select(self, status=None, source=None, bundle=None, area=None, priority=None, text=None, open_only=False,
               *, author=None):
        filters = {"status": status, "source": source, "bundle": bundle, "area": area,
                   "priority": priority, "text": text, "open": "true" if open_only else None, "author": author}
        query = urllib.parse.urlencode({key: value for key, value in filters.items() if value is not None})
        return request_json(self, "GET", "/api/items?" + query)

    def item(self, ident):
        return request_json(self, "GET", self.item_path(ident))

    def set_item(self, ident, *, actor="", **changes):
        # The transport uses BOARD_AUTHOR, the same author the CLI passes locally.
        return request_json(self, "PATCH", self.item_path(ident), changes)

    def add_note(self, ident, text, by="", images=None):
        return request_json(self, "POST", self.item_path(ident) + "/notes",
                            {"text": text, "by": by, "images": images})

    def store_image_file(self, path):
        file = Path(path)
        if not file.is_file() or file.stat().st_size > MAX_IMAGE:
            raise BoardError(f"Choose a picture of up to 15 MB: {path}")
        return request_json(self, "POST", "/api/images",
                            {"data": base64.b64encode(file.read_bytes()).decode("ascii")})["file"]

    @staticmethod
    def item_path(ident):
        return "/api/items/" + urllib.parse.quote(ident, safe="")
