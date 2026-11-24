"""Network commands for development workers using the shared host."""
import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path

from .boardlib import BoardError, MAX_IMAGE


def team_args(sub):
    team = sub.add_parser("team", help="collaborate through the running project server")
    team.add_argument("--url", default=os.environ.get("BOARD_URL", "http://127.0.0.1:8791"))
    team.add_argument("--worker", default=os.environ.get("BOARD_AUTHOR"))
    team.add_argument("--workspace", action="store_true", help="use workspace-wide messaging and worker directory")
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
    api = actions.add_parser("api", help="call any board JSON endpoint on the host")
    api.add_argument("method", choices=["GET", "POST", "PATCH", "DELETE"])
    api.add_argument("path", help="path starting with /api/")
    api.add_argument("body", nargs="?", default="{}", help="JSON object, or - to read stdin")


def run_team(args):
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


def request_json(args, method, path, body=None):
    request = urllib.request.Request(args.url.rstrip("/") + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-Board-Worker": args.worker or "agent"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise BoardError(f"HTTP {error.code}: {error.read().decode(errors='replace')}") from error
    except OSError as error:
        raise BoardError(f"Cannot reach board host: {error}") from error
