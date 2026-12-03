"""HTTP API and web application: loopback by default, or the local network with a shared token."""
from __future__ import annotations

import base64
import contextlib
import hmac
import html
import ipaddress
import json
import mimetypes
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .boardlib import ATTACHMENT_TEXT_SUFFIXES, MAX_FILE, Board, BoardError, HERE, IMAGE_TYPES, MAX_IMAGE, SECRET_NAMES, TEXT_SUFFIXES
from .boardlib import STATUSES, canon_status
from .team import Conflict, handle
from .workspace import Workspace
from .mcp import Endpoint
from .connect import connect_page, places, setup_markdown

DIST = HERE.parent / "dist" / "issue-lab" / "browser"
FILE_PAGE = """<!doctype html><meta charset="utf-8"><title>%(title)s</title>
<script>document.documentElement.style.colorScheme=({dark:'dark',light:'light'})[localStorage.getItem('board-theme')] || 'light dark'</script>
<style>
body{margin:0;font:13px/1.5 ui-monospace,Consolas,monospace;background:light-dark(#fff,#14171c);color:light-dark(#1c2330,#d9dee7)}
header{position:sticky;top:0;padding:8px 14px;background:inherit;border-bottom:1px solid #8884;font-family:system-ui,sans-serif}
.l{display:flex;white-space:pre-wrap;word-break:break-word;padding-right:14px}
.l i{flex:0 0 5.5ch;text-align:right;padding-right:1.5ch;color:#98a2b3;font-style:normal;user-select:none}
.hl{background:light-dark(#fff3bf,#454029)}
</style><header>%(title)s</header>%(rows)s
<script>
function mark(){const m=/^#L(\\d+)(?:-L?(\\d+))?$/.exec(location.hash);if(!m)return;
document.querySelectorAll('.hl').forEach(e=>e.classList.remove('hl'));
const a=+m[1],b=+(m[2]||m[1]);for(let n=a;n<=b;n++){const e=document.getElementById('L'+n);if(e)e.classList.add('hl')}
const first=document.getElementById('L'+a);if(first)first.scrollIntoView({block:'center'})}
addEventListener('hashchange',mark);mark();
</script>"""


LOGIN_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Join AI Issue Board</title>
<style>
:root{color-scheme:light dark;font:15px/1.5 system-ui,sans-serif}
main{max-width:26rem;margin:12vh auto;padding:0 1rem}
label{display:block;font-weight:600;margin-bottom:.35rem}
input{width:100%;box-sizing:border-box;padding:.55rem;font:inherit}
button{margin-top:.8rem;padding:.5rem 1rem;font:inherit}
:focus-visible{outline:3px solid #3b82f6;outline-offset:2px}
p[role=alert]{color:#c0392b}
</style>
<main><h1>AI Issue Board</h1>
<p>This host is shared on the local network. Enter the access token from the host machine.</p>
<form id="f"><label for="t">Access token</label><input id="t" type="password" autocomplete="current-password" required autofocus>
<button type="submit">Open the workspace</button><p id="e" role="alert"></p></form>
<p>Setting up another machine or an agent? See <a href="/connect">how to connect</a>.</p></main>
<script>
document.getElementById('f').addEventListener('submit', async (event) => {
  event.preventDefault();
  const r = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({token: document.getElementById('t').value})});
  if (r.ok) location.replace(new URLSearchParams(location.search).get('next') || '/');
  else document.getElementById('e').textContent = 'That token was not accepted.';
});
</script>"""
COOKIE = "board_token"


class Handler(BaseHTTPRequestHandler):
    board: Board
    hosts: set[str]
    token: str | None = None
    networks: tuple = ()
    server_version = "IssueBoard/1"

    def log_message(self, *args):  # quiet: the board is a background tool
        pass

    def reply(self, status: int, body: bytes, kind: str, disposition: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()
        self.wfile.write(body)

    def json(self, payload, status: int = 200) -> None:
        self.reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def client(self):
        try:
            address = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return None
        return getattr(address, "ipv4_mapped", None) or address

    def safe_host(self) -> bool:
        """Host names a DNS-rebinding page cannot carry: IP literals, localhost and .local names."""
        name = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname or ""
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return name == "localhost" or name.endswith(".local")

    def local(self) -> bool:
        """A request from this machine that names a loopback host (so not a rebound page)."""
        client = self.client()
        if not client or not client.is_loopback:
            return False
        # On a network host this machine's own .local name resolves to 127.0.0.1 too.
        return self.headers.get("Host", "") in self.hosts or (bool(self.token or self.networks) and self.safe_host())

    def presented_token(self) -> str:
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return urllib.parse.unquote(value)
        return ""

    def trusted_network(self) -> bool:
        """A device on an allowed network that addresses this host by IP or .local name.

        Other host names still need the token: a DNS-rebinding page arrives from a trusted
        device but carries the attacker's own domain in Host."""
        client = self.client()
        return bool(client) and any(client in network for network in self.networks) and self.safe_host()

    def authorized(self) -> bool:
        if self.local() or self.trusted_network():
            return True
        return bool(self.token) and hmac.compare_digest(self.presented_token().encode(), self.token.encode())

    def allowed(self, write: bool) -> bool:
        """Refuse other hosts (DNS rebinding), cross-site writes and, on the network, missing tokens."""
        host = self.headers.get("Host", "")
        if not (self.token or self.networks) and host not in self.hosts:
            return False
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc != host:
            return False
        return not write or self.headers.get("Content-Type", "").startswith("application/json")

    def payload(self, limit: int = 1_000_000) -> dict:
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 <= size <= limit:
            raise BoardError("request too large")
        data = json.loads(self.rfile.read(size).decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise BoardError("a JSON object is expected")
        return data

    def handle_request(self, method: str) -> None:
        url = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(part) for part in url.path.strip("/").split("/") if part]
        try:
            if not self.allowed(write=method != "GET"):
                return self.json({"error": "request refused"}, 403)
            if parts == ["login"] and method == "GET":
                return self.reply(200, LOGIN_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if parts == ["api", "login"] and method == "POST":
                return self.login()
            if method == "GET" and parts in (["connect"], ["setup.md"]):
                return self.setup_page(parts[0])
            if not self.authorized():
                if method == "GET" and parts[:1] != ["api"] and "api" not in parts[2:3]:
                    self.send_response(303)
                    self.send_header("Location", "/login?next=" + urllib.parse.quote(self.path, safe=""))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self.json({"error": "an access token is required"}, 401)
            result = self.route(method, parts, urllib.parse.parse_qs(url.query))
            if result is not None:
                self.json(result)
        except Conflict as error:
            self.json({"error": str(error)}, 409)
        except TimeoutError as error:
            self.json({"error": str(error)}, 503)
        except BoardError as error:
            self.json({"error": str(error)}, 400)
        except (ValueError, LookupError, TypeError, AttributeError) as error:
            self.json({"error": f"bad request: {error}"}, 400)

    def setup_page(self, page: str) -> None:
        """Public: connection steps hold addresses, never the token."""
        on_host = self.local()
        needs_token = not (on_host or self.trusted_network())
        where = places(self.server.server_address[1], bool(self.token or self.networks), on_host)
        if page == "setup.md":
            return self.reply(200, setup_markdown(where, needs_token).encode("utf-8"), "text/markdown; charset=utf-8")
        return self.reply(200, connect_page(where, needs_token).encode("utf-8"), "text/html; charset=utf-8")

    def login(self) -> None:
        offered = str(self.payload().get("token", ""))
        if not self.token or not hmac.compare_digest(offered.encode(), self.token.encode()):
            time.sleep(1)  # slow down guessing
            return self.json({"error": "token not accepted"}, 401)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", f"{COOKIE}={urllib.parse.quote(self.token, safe='')}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def mcp(self, method: str, query: dict) -> None:
        """MCP streamable HTTP: JSON-RPC over POST, answered with plain JSON (no server-initiated stream)."""
        if method != "POST":
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_FILE * 4 // 3 + 4096:
            raise BoardError("request too large")
        try:
            message = json.loads(self.rfile.read(size).decode("utf-8"))
        except ValueError:
            return self.json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, 400)
        worker = query.get("worker", [""])[0] or self.headers.get("X-Board-Worker", "")
        endpoint = Endpoint(self.workspace)
        if isinstance(message, list):
            answers = [a for a in (endpoint.respond(m, worker) for m in message) if a is not None]
        else:
            answers = endpoint.respond(message, worker)
        if not answers:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        return self.json(answers)

    def route(self, method: str, parts: list[str], query: dict):
        if parts == ["mcp"]:
            return self.mcp(method, query)
        key = self.workspace.default
        self.scoped = parts[:1] == ["p"]
        if self.scoped:
            if len(parts) < 2:
                raise BoardError("Missing project")
            key = parts[1]
            parts = parts[2:]
            if not parts and not urllib.parse.urlsplit(self.path).path.endswith("/"):
                self.send_response(308)
                self.send_header("Location", "/p/" + urllib.parse.quote(key, safe="") + "/" + ("?" + urllib.parse.urlsplit(self.path).query if query else ""))
                self.end_headers()
                return
        self.board, self.team = self.workspace.resolve(key)
        board = self.board
        if parts[:2] == ["api", "workspace"]:
            action = parts[2:]
            if not action and method == "GET":
                return {"current": key, "projects": self.workspace.catalog()}
            if action == ["projects"] and method == "POST":
                data = self.payload()
                return self.workspace.create(data.get("name"), data.get("prefix","TASK"))
            if action[:1] == ["commands"]:
                return self.workspace.commands.route(method, action[1:], query, self.payload)
            if action in (["team"], ["team","messages"], ["team","join"]):
                return self.workspace.conversation(method, action[1:], query, self.payload)
            return self.json({"error":"Unknown workspace operation"},404)
        if parts[:2] == ["api", "team"]:
            if method == "POST":
                body = self.payload()
                worker = handle(body.get("worker"))
                if parts[2:] == ["join"]:
                    self.workspace.chat.register(worker,body.get("kind","agent"))
                else:
                    self.workspace.admit(self.team, worker)
                return self.team.route(method, parts[2:], query, lambda: body)
            return self.team.route(method, parts[2:], query, self.payload)
        if method == "GET" and parts == ["classic"]:
            return self.reply(200, (HERE / "classic.html").read_bytes(), "text/html; charset=utf-8")
        if method == "GET" and (not parts or parts[0] not in ("api", "images", "file", "files")):
            asset = DIST.joinpath(*(parts or ["index.html"])).resolve()
            if not asset.is_relative_to(DIST.resolve()) or not asset.is_file():
                if not parts:
                    return self.reply(503, b"Build the application with npm ci and npm run build.", "text/plain")
                return self.json({"error": "not found"}, 404)
            kind = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
            return self.reply(200, asset.read_bytes(), kind)
        if method == "GET" and parts == ["file"]:
            return self.file_page(query.get("path", [""])[0])
        if method == "GET" and len(parts) == 2 and parts[0] == "images":
            path = board.image_path(parts[1])
            return self.reply(200, path.read_bytes(), IMAGE_TYPES[path.suffix[1:]])
        if method == "GET" and len(parts) == 2 and parts[0] == "files":
            path = board.attachment_path(parts[1])
            kind = mimetypes.guess_type(path.name)[0] or ""
            if path.suffix.lower() in ATTACHMENT_TEXT_SUFFIXES or kind.startswith("text/"):
                return self.reply(200, path.read_bytes(), "text/plain; charset=utf-8")
            filename = urllib.parse.quote(re.sub(r"^[0-9a-f]{12,64}-", "", path.name), safe="")
            return self.reply(200, path.read_bytes(), "application/octet-stream",
                              f"attachment; filename*=UTF-8''{filename}")
        if not parts or parts[0] != "api":
            return self.json({"error": "not found"}, 404)
        rest = parts[1:]
        if method == "GET" and rest == ["board"]:
            snapshot = board.snapshot()
            snapshot["meta"]["project"] = next(p["name"] for p in self.workspace.projects() if p["slug"] == key)
            return snapshot
        if method == "GET" and rest == ["activity"]:
            return self.team.activity()
        if method == "GET" and rest == ["rev"]:
            return {"rev": board.rev()}
        if rest == ["sources"]:
            if method == "GET":
                return board.record_settings()
            if method == "PATCH":
                body = self.payload()
                return board.save_records(body.get("records"), body.get("version"), self.workspace.private_path)
        if method == "POST" and rest == ["sources", "refresh"]:
            return board.refresh_records()
        if method == "POST" and rest == ["sync"]:
            return {**board.sync(), "rev": board.rev()}
        if method == "POST" and rest == ["files"]:
            body = self.payload(MAX_FILE * 4 // 3 + 4096)
            name = board.store_attachment(body.get("name", ""), body.get("data"))
            url = name if name.startswith("files/") else f"images/{name}"
            return {"file": name, "url": (f"/p/{key}" if self.scoped else "") + "/" + urllib.parse.quote(url)}
        if method == "POST" and rest == ["images"]:
            # JSON with base64 keeps the rule that every write is application/json (no cross-site form can send it).
            data = str(self.payload(MAX_IMAGE * 4 // 3 + 4096).get("data", ""))
            name = board.store_image(base64.b64decode(data.split(",", 1)[-1], validate=True))
            return {"file": name, "url": (f"/p/{key}" if self.scoped else "") + f"/images/{name}"}
        if rest[:1] == ["items"]:
            if method == "GET" and len(rest) == 1:
                status = query.get("status", [None])[0]
                if status is not None and canon_status(status) not in STATUSES:
                    raise BoardError(f"status must be one of {', '.join(STATUSES)}")
                filters = {name: query[name][0] for name in ("source", "bundle", "area", "text") if name in query}
                if "priority" in query:
                    filters["priority"] = int(query["priority"][0])
                    if filters["priority"] not in (1, 2, 3, 4):
                        raise BoardError("priority must be 1 to 4")
                return board.select(status=status, open_only=query.get("open") == ["true"], **filters)
            if method == "POST" and len(rest) == 1:
                body = self.payload()
                item = board.add_manual(body.get("title", ""), body.get("body", ""), body.get("type", "task"),
                                        body.get("area", ""), priority=body.get("priority"), bundle=body.get("bundle"),
                                        images=body.get("images"), by=body.get("by", ""))
                return board.light(item)
            if len(rest) == 1:
                return self.json({"error": "not found"}, 404)
            ident = rest[1]
            if method == "GET" and len(rest) == 2:
                return {**board.item(ident), "similar": board.similar(ident)}
            if method == "PATCH" and len(rest) == 2:
                fields = self.payload()
                fields.pop("actor", None)
                return self.full(board.set_item(ident, actor=self.headers.get("X-Board-Worker", "board"), **fields))
            if method == "DELETE" and len(rest) == 2:
                board.delete_item(ident)
                return {"deleted": ident}
            if method == "POST" and rest[2:] == ["links"]:
                body = self.payload()
                return self.full(board.add_link(ident, body.get("url", ""), body.get("title", "")))
            if method == "DELETE" and rest[2:3] == ["links"] and len(rest) == 4:
                return self.full(board.remove_link(ident, int(rest[3])))
            if method == "POST" and rest[2:] == ["notes"]:
                body = self.payload()
                return self.full(board.add_note(ident, body.get("text", ""), body.get("by", ""), body.get("images")))
            if method == "POST" and rest[2:] == ["images"]:
                body = self.payload()
                return self.full(board.add_images(ident, body.get("files", []), body.get("by", "")))
            if method == "DELETE" and rest[2:3] == ["images"] and len(rest) == 4:
                return self.full(board.remove_image(ident, int(rest[3])))
        if rest[:1] == ["questions"]:
            if method == "GET" and len(rest) == 1:
                return board.questions(query.get("state", [""])[0])
            if method == "POST" and len(rest) == 1:
                body = self.payload()
                return board.ask(body.get("title", ""), body.get("context", ""), body.get("items", []),
                                 body.get("links", []), body.get("options", []), body.get("by", ""),
                                 body.get("images", []))
            if method == "GET" and len(rest) == 2:
                return board.question(rest[1])
            if method == "POST" and rest[2:] == ["replies"]:
                body = self.payload()
                role = body.get("role", "owner")
                if role not in ("owner", "agent"):
                    raise BoardError("Question reply role must be owner or agent")
                return board.reply_question(rest[1], body.get("text", ""), role, body.get("by", "") or role,
                                            body.get("images", []), asks=bool(body.get("asks", True)))
            if method == "PATCH" and len(rest) == 2:
                body = self.payload()
                if "attach" in body or "detach" in body:
                    return board.attach_question(rest[1], body.get("attach", []), body.get("detach", []))
                return board.close_question(rest[1], bool(body.get("closed", True)))
        if rest[:1] == ["bundles"]:
            if method == "POST" and len(rest) == 1:
                body = self.payload()
                return board.add_bundle(body.get("title", ""), body.get("description", ""), body.get("id", ""))
            if method == "PATCH" and len(rest) == 2:
                body = self.payload()
                return board.set_bundle(rest[1], body.get("title"), body.get("description"),
                                        body.get("add_link"), body.get("remove_link"))
            if method == "DELETE" and len(rest) == 2:
                board.delete_bundle(rest[1])
                return {"deleted": rest[1]}
        return self.json({"error": "not found"}, 404)

    def full(self, item: dict) -> dict:
        return {**item, "similar": self.board.similar(item["id"])}

    def file_page(self, relative: str):
        """Read-only view of a text file inside the repository, with line anchors."""
        config = self.board.config()
        if config.get("record_checkout") and any(r["path"] == relative for r in config.get("records", [])):
            text = self.board.record_snapshot(config).get("files", {}).get(relative)
            if text is None:
                return self.json({"error": "this record is missing from the checkout"}, 404)
            return self.render_file(relative, text)
        root = self.board.root
        path = (root / relative).resolve()
        inside = path.is_relative_to(root) and path.is_file()
        parts = path.relative_to(root).parts if inside else ()
        # macOS and Windows may resolve differently cased names to the same cache.
        cache = (self.board.cache_dir / "records.git").resolve().as_posix().casefold()
        located = path.as_posix().casefold()
        if (not inside or self.workspace.private_path(root, path) or ".git" in parts
                or located == self.board.record_cache.resolve().as_posix().casefold()
                or located.startswith(cache + "/")
                or any(SECRET_NAMES.search(part) for part in parts)
                or path.suffix.lower() not in TEXT_SUFFIXES or path.stat().st_size > 4_000_000):
            return self.json({"error": "this file is not shown"}, 404)
        return self.render_file("/".join(parts), path.read_text(encoding="utf-8", errors="replace"))

    def render_file(self, title: str, text: str):
        lines = text.splitlines()
        rows = "".join(f'<div class="l" id="L{n}"><i>{n}</i><span>{html.escape(line)}</span></div>'
                       for n, line in enumerate(lines, 1))
        page = FILE_PAGE % {"title": html.escape(title), "rows": rows}
        return self.reply(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_PATCH(self):
        self.handle_request("PATCH")

    def do_DELETE(self):
        self.handle_request("DELETE")


def loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def make_server(board: Board, port: int = 8791, workspace=None, additional=(), host: str = "127.0.0.1",
                token: str | None = None, networks=()) -> ThreadingHTTPServer:
    """Bound to this machine by default. A network address needs a token or trusted networks.
    Port 0 picks a free port (tests)."""
    try:
        networks = tuple(ipaddress.ip_network(n, strict=False) for n in networks)
    except ValueError as error:
        raise BoardError(f"Invalid network: {error}") from error
    if any(n.prefixlen == 0 for n in networks):
        raise BoardError("Trust a specific network such as 192.168.0.0/24, not every address")
    if not loopback(host) and not token and not networks:
        raise BoardError("Serving beyond this machine needs an access token (--token-file) or --allow-network")
    if token is not None and len(token) < 16:
        raise BoardError("Use an access token of at least 16 characters")
    attrs = {"workspace": Workspace(board, workspace, additional), "token": token, "networks": networks}
    server = ThreadingHTTPServer((host, port), type("BoardHandler", (Handler,), attrs))
    server.daemon_threads = True
    actual = server.server_address[1]
    server.RequestHandlerClass.hosts = {f"127.0.0.1:{actual}", f"localhost:{actual}"}
    return server


def serve(board: Board, port: int, minutes: float, sync_first: bool, workspace=None, additional=(),
          host: str = "127.0.0.1", token: str | None = None, networks=()) -> None:
    server = make_server(board, port, workspace, additional, host, token, networks)

    def keep_synced(refresh):
        first = True
        while True:
            if not first or sync_first:
                try:
                    refresh()
                except (BoardError, OSError) as error:
                    print(error, file=sys.stderr)
            first = False
            if minutes <= 0:
                return
            time.sleep(minutes * 60)

    registry = server.RequestHandlerClass.workspace
    for project in registry.projects():
        project_board, _ = registry.resolve(project["slug"])
        if project_board.config().get("github", {}).get("repo"):
            threading.Thread(target=keep_synced, args=(project_board.sync,), daemon=True).start()
        if project_board.config().get("record_checkout"):
            threading.Thread(target=keep_synced, args=(project_board.refresh_records,), daemon=True).start()
    print(f"Issue board: http://127.0.0.1:{server.server_address[1]}/  (Ctrl+C stops it)", flush=True)
    if not loopback(host):
        trusted = ", ".join(map(str, server.RequestHandlerClass.networks))
        print(f"Network: listening on {host}:{server.server_address[1]}; "
              + (f"open to {trusted} by IP or .local name; " if trusted else "") + "others need the access token", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
