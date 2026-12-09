"""HTTP API and web application for local and network workspaces."""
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

from .export_board import snapshot as export_snapshot
from .access import Access
from .boardlib import MAX_FILE, Board, BoardError, HERE, IMAGE_TYPES, MAX_IMAGE, SECRET_NAMES, TEXT_SUFFIXES, is_text_attachment
from .boardlib import STATUSES, canon_status
from .team import Conflict, handle
from .workspace import Workspace
from .mcp import Endpoint
from .worker_setup import cli_version, cli_zip, worker_markdown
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
  const next = new URL(new URLSearchParams(location.search).get('next') || '/', location.href);
  if (r.ok) location.replace(next.origin === location.origin ? next.href : '/');
  else document.getElementById('e').textContent = 'That token was not accepted.';
});
</script>"""
COOKIE = "board_token"


class Handler(BaseHTTPRequestHandler):
    board: Board
    hosts: set[str]
    token: str | None = None
    networks: tuple = ()
    access: Access | None = None
    principal = None
    server_version = "IssueBoard/1"

    def log_message(self, *args):  # quiet: the board is a background tool
        pass

    def reply(self, status: int, body: bytes, kind: str, disposition: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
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

    def presented_token(self, query_token="") -> str:
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        if query_token:
            return query_token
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
        """Check host and origin before handling JSON writes."""
        host = self.headers.get("Host", "")
        if not (self.access or self.token or self.networks) and host not in self.hosts:
            return False
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if origin is not None and origin != f"http://{host}":
            # Browsers on HTTPS reverse proxies can attest to the full public origin.
            if fetch_site != "same-origin" or origin != f"https://{host}":
                return False
        if write and fetch_site not in (None, "same-origin", "none"):
            return False
        return not write or self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() == "application/json"

    def payload(self, limit: int = 1_000_000) -> dict:
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 <= size <= limit:
            raise BoardError("request too large")
        data = json.loads(self.rfile.read(size).decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise BoardError("a JSON object is expected")
        return data

    def handle_request(self, method: str) -> None:
        try:
            url = urllib.parse.urlsplit(self.path)
            parts = [urllib.parse.unquote(part) for part in url.path.strip("/").split("/") if part]
            query = urllib.parse.parse_qs(url.query)
            if not self.allowed(write=method != "GET"):
                return self.json({"error": "request refused"}, 403)
            if parts == ["login"] and method == "GET":
                return self.reply(200, LOGIN_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if parts == ["api", "login"] and method == "POST":
                return self.login()
            if method == "GET" and parts in (["connect"], ["setup.md"]):
                return self.setup_page(parts[0])
            if self.access and method == "GET" and parts == ["health"] and self.local():
                ready = (DIST / "index.html").is_file()
                return self.json({"ok": ready}, 200 if ready else 503)
            if self.access:
                query_token = query.get("token", [""])[0] if parts == ["mcp"] and method == "POST" else ""
                bearer = self.headers.get("Authorization", "").lower().startswith("bearer ")
                self.principal = self.access.authenticate(self.presented_token(query_token))
                if self.principal and method != "GET" and not (bearer or query_token or self.headers.get("Origin")):
                    return self.json({"error": "browser writes require a same-origin request"}, 403)
            if not (self.principal if self.access else self.authorized()):
                if method == "GET" and parts not in (["mcp"], ["health"]) and parts[:1] != ["api"] and "api" not in parts[2:3]:
                    return self.redirect(303, "/login?next=" + urllib.parse.quote(self.path, safe=""))
                return self.json({"error": "an access token is required"}, 401)
            result = self.route(method, parts, query)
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
        needs_token = bool(self.access) or not (on_host or self.trusted_network())
        where = places(self.server.server_address[1], bool(self.access or self.token or self.networks), on_host)
        if page == "setup.md":
            return self.reply(200, setup_markdown(where, needs_token, private=bool(self.access)).encode("utf-8"), "text/markdown; charset=utf-8")
        return self.reply(200, connect_page(where, needs_token, private=bool(self.access)).encode("utf-8"), "text/html; charset=utf-8")

    def login(self) -> None:
        offered = str(self.payload().get("token", ""))
        principal = self.access.authenticate(offered) if self.access else None
        valid = principal.kind == "human" if principal else (
            not self.access and self.token and hmac.compare_digest(offered.encode(), self.token.encode())
        )
        if not valid:
            time.sleep(1)  # slow down guessing
            return self.json({"error": "token not accepted"}, 401)
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        secure = "; Secure" if self.headers.get("Origin", "").startswith("https://") else ""
        value = urllib.parse.quote(offered, safe="")
        self.send_header("Set-Cookie", f"{COOKIE}={value}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict{secure}")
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
        limit = query.get("filing_limit", [""])[0]
        if limit and not limit.isdigit():
            raise BoardError("filing_limit must be a whole number")
        on_host = self.local()
        where = places(self.server.server_address[1], bool(self.access or self.token or self.networks), on_host)
        needs_token = bool(self.access) or not (on_host or self.trusted_network())
        endpoint = Endpoint(self.workspace, self.principal, int(limit) if limit else None, where["url"], needs_token)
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

    def redirect(self, status, location):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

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
        principal = self.principal
        if not self.scoped and method == "GET" and parts == ["api", "workspace"]:
            return self.catalog(key)
        if principal and not principal.permits(key, write=method != "GET"):
            if not self.scoped and method == "GET" and not parts:
                first = next((p["slug"] for p in self.workspace.projects() if principal.permits(p["slug"])), None)
                if first:
                    search = urllib.parse.urlsplit(self.path).query
                    return self.redirect(303, f"/p/{first}/" + ("?" + search if search else ""))
            return self.json({"error": "project access denied"}, 403)
        if self.scoped and not parts and not urllib.parse.urlsplit(self.path).path.endswith("/"):
            suffix = "?" + urllib.parse.urlsplit(self.path).query if query else ""
            return self.redirect(308, "/p/" + urllib.parse.quote(key, safe="") + "/" + suffix)
        self.board, self.team = self.workspace.resolve(key)
        board = self.board
        if parts[:2] == ["api", "workspace"]:
            action = parts[2:]
            if not action and method == "GET":
                return self.catalog(key)
            if principal and not principal.workspace_admin:
                # The board polls this alongside project data. Shared chat can contain
                # arbitrary project data, so scoped credentials receive no shared content.
                if action == ["team"] and method == "GET":
                    return {"workers": [], "messages": []}
                return self.json({"error": "workspace access denied"}, 403)
            if action == ["projects"] and method == "POST":
                data = self.payload()
                return self.workspace.create(data.get("name"), data.get("prefix","TASK"))
            if action[:1] == ["commands"]:
                return self.workspace.commands.route(method, action[1:], query, self.team_payload)
            if action in (["team"], ["team","messages"], ["team","join"], ["team","rename"]):
                return self.workspace.conversation(method, action[1:], query, self.team_payload)
            return self.json({"error":"Unknown workspace operation"},404)
        if parts[:2] == ["api", "team"]:
            if method == "POST":
                body = self.team_payload()
                worker = handle(body.get("worker"))
                if parts[2:] == ["join"]:
                    self.workspace.chat.register(worker,body.get("kind","agent"))
                elif principal:
                    self.team.register(worker, principal.kind)
                else:
                    self.workspace.admit(self.team, worker)
                return self.team.route(method, parts[2:], query, lambda: body)
            return self.team.route(method, parts[2:], query, self.payload)
        if method == "GET" and parts == ["classic"]:
            return self.reply(200, (HERE / "classic.html").read_bytes(), "text/html; charset=utf-8")
        if method == "GET" and (not parts or parts[0] not in ("api", "images", "file", "files", "board-cli.zip", "worker-setup.md")):
            asset = DIST.joinpath(*(parts or ["index.html"])).resolve()
            if not asset.is_relative_to(DIST.resolve()) or not asset.is_file():
                if not parts:
                    return self.reply(503, b"Build the application with npm ci and npm run build.", "text/plain")
                return self.json({"error": "not found"}, 404)
            kind = mimetypes.guess_type(asset.name)[0] or "application/octet-stream"
            return self.reply(200, asset.read_bytes(), kind)
        if method == "GET" and parts == ["file"]:
            return self.file_page(query.get("path", [""])[0])
        if method == "GET" and not self.scoped and parts == ["board-cli.zip"]:
            return self.reply(200, cli_zip(), "application/zip", 'attachment; filename="board-cli.zip"')
        if method == "GET" and not self.scoped and parts == ["api", "cli-version"]:
            return {"version": cli_version()}
        if method == "GET" and parts == ["worker-setup.md"]:
            on_host = self.local()
            needs_token = bool(self.access) or not (on_host or self.trusted_network())
            where = places(self.server.server_address[1], bool(self.access or self.token or self.networks), on_host)
            name = next(p["name"] for p in self.workspace.projects() if p["slug"] == key)
            text = worker_markdown(key, name, board.worker_recipe(), where["url"], needs_token)
            return self.reply(200, text.encode("utf-8"), "text/markdown; charset=utf-8")
        if method == "GET" and len(parts) == 2 and parts[0] == "images":
            path = board.image_path(parts[1])
            return self.reply(200, path.read_bytes(), IMAGE_TYPES[path.suffix[1:]])
        if method == "GET" and len(parts) >= 2 and parts[0] == "files":
            path = board.attachment_path("/".join(parts[1:]))
            if is_text_attachment(path):
                return self.reply(200, path.read_bytes(), "text/plain; charset=utf-8")
            filename = urllib.parse.quote(re.sub(r"^[0-9a-f]{12,64}-", "", path.name), safe="")
            return self.reply(200, path.read_bytes(), "application/octet-stream",
                              f"attachment; filename*=UTF-8''{filename}")
        if not parts or parts[0] != "api":
            return self.json({"error": "not found"}, 404)
        rest = parts[1:]
        if method != "GET" and rest[:1] in (["items"], ["questions"], ["bundles"]):
            worker = self.actor(self.headers.get("X-Board-Worker", ""))
            if worker:
                self.team.touch(worker.lower())
        if method == "GET" and rest == ["board"]:
            snapshot = board.snapshot()
            snapshot["meta"]["project"] = next(p["name"] for p in self.workspace.projects() if p["slug"] == key)
            return snapshot
        if method == "GET" and rest == ["export"]:
            try:
                return export_snapshot(board, self.team, activity=query.get("activity") == ["true"])
            except OSError as error:
                raise BoardError("Could not read the project snapshot") from error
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
        if rest == ["worker"]:
            if method == "GET":
                return board.worker_recipe()
            if method == "PATCH":  # replaces the whole recipe
                return board.save_worker_recipe(self.payload())
        if rest == ["github"]:
            if method == "GET":
                return board.github_settings()
            if method == "PATCH":
                body = self.payload()
                return board.save_github(body.get("repo", ""), body.get("sync_minutes"), body.get("token"),
                                         body.get("clear_token") is True)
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
                filters = {name: query[name][0] for name in ("source", "bundle", "area", "text", "author") if name in query}
                if "priority" in query:
                    filters["priority"] = int(query["priority"][0])
                    if filters["priority"] not in (1, 2, 3, 4):
                        raise BoardError("priority must be 1 to 4")
                return board.select(status=status, open_only=query.get("open") == ["true"], **filters)
            if method == "POST" and len(rest) == 1:
                body = self.payload()
                item = board.add_manual(body.get("title", ""), body.get("body", ""), body.get("type", "task"),
                                        body.get("area", ""), priority=body.get("priority"), bundle=body.get("bundle"),
                                        images=body.get("images"), by=self.actor(body.get("by", "")))
                return board.light(item)
            if len(rest) == 1:
                return self.json({"error": "not found"}, 404)
            ident = rest[1]
            if method == "GET" and len(rest) == 2:
                return {**board.item(ident), "similar": board.similar(ident)}
            if method == "PATCH" and len(rest) == 2:
                fields = self.payload()
                fields.pop("actor", None)
                return self.full(board.set_item(ident, actor=self.actor(self.headers.get("X-Board-Worker", "board")), **fields))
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
                return self.full(board.add_note(ident, body.get("text", ""), self.actor(body.get("by", "")), body.get("images")))
            if method == "POST" and rest[2:] == ["images"]:
                body = self.payload()
                return self.full(board.add_images(ident, body.get("files", []), self.actor(body.get("by", ""))))
            if method == "DELETE" and rest[2:3] == ["images"] and len(rest) == 4:
                return self.full(board.remove_image(ident, int(rest[3])))
        if rest[:1] == ["questions"]:
            if method == "GET" and len(rest) == 1:
                return board.questions(query.get("state", [""])[0])
            if method == "POST" and len(rest) == 1:
                body = self.payload()
                return board.ask(body.get("title", ""), body.get("context", ""), body.get("items", []),
                                 body.get("links", []), body.get("options", []), self.actor(body.get("by", "")),
                                 body.get("images", []))
            if method == "GET" and len(rest) == 2:
                return board.question(rest[1])
            if method == "POST" and rest[2:] == ["replies"]:
                body = self.payload()
                role = {"human": "owner", "agent": "agent"}[principal.kind] if principal else body.get("role", "owner")
                if role not in ("owner", "agent"):
                    raise BoardError("Question reply role must be owner or agent")
                return board.reply_question(rest[1], body.get("text", ""), role, self.actor(body.get("by", "") or role),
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

    def catalog(self, key):
        projects = self.workspace.catalog(self.principal)
        if self.principal and not self.principal.permits(key):
            key = projects[0]["slug"] if projects else ""
        result = {"current": key, "projects": projects}
        if self.principal:
            result["actor"] = self.principal.worker
        return result

    def actor(self, fallback):
        return self.principal.worker if self.principal else fallback

    def team_payload(self):
        body = self.payload()
        if self.principal:
            body.update(worker=self.principal.worker, kind=self.principal.kind)
        return body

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
        if not path.exists():
            # Evidence often names files or commits of a repository this host has no copy of; open them on GitHub.
            elsewhere = self.board.code_url(relative)
            if elsewhere:
                return self.redirect(302, elsewhere)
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
                token: str | None = None, networks=(), access=None) -> ThreadingHTTPServer:
    """Bind to loopback by default. Network listeners require an access configuration."""
    try:
        networks = tuple(ipaddress.ip_network(n, strict=False) for n in networks)
    except ValueError as error:
        raise BoardError(f"Invalid network: {error}") from error
    if any(n.prefixlen == 0 for n in networks):
        raise BoardError("Trust a specific network such as 192.168.0.0/24, not every address")
    if access is not None and (token or networks):
        raise BoardError("Private access cannot be combined with shared tokens or trusted networks")
    if not loopback(host) and not token and not networks and access is None:
        raise BoardError("Serving beyond this machine needs --access-file, --token-file or --allow-network")
    if token is not None and len(token) < 16:
        raise BoardError("Use an access token of at least 16 characters")
    policy = Access(access) if access is not None else None
    attrs = {"workspace": Workspace(board, workspace, additional), "token": token, "networks": networks,
             "access": policy}
    server = ThreadingHTTPServer((host, port), type("BoardHandler", (Handler,), attrs))
    server.daemon_threads = True
    actual = server.server_address[1]
    server.RequestHandlerClass.hosts = {f"127.0.0.1:{actual}", f"localhost:{actual}"}
    return server


def serve(board: Board, port: int, minutes: float, sync_first: bool, workspace=None, additional=(),
          host: str = "127.0.0.1", token: str | None = None, networks=(), access_file=None) -> None:
    access = None
    if access_file is not None:
        try:
            access = json.loads(access_file.read_text(encoding="utf-8"))
            if access is None:
                raise BoardError("Access configuration must map worker handles to credentials")
        except ValueError as error:
            raise BoardError("Invalid access configuration JSON") from error
    server = make_server(board, port, workspace, additional, host, token, networks, access)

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

    def keep_github(project_board, tick=15):
        """Follow the project's own repository and interval; a changed repository is fetched at the next tick."""
        def refresh():
            try:
                project_board.sync()
            except (BoardError, OSError) as error:
                print(error, file=sys.stderr)
        repo, last = project_board.config().get("github", {}).get("repo", ""), time.monotonic()
        if repo and sync_first:
            refresh()
        while True:
            time.sleep(tick)
            current, interval = project_board.config().get("github", {}).get("repo", ""), project_board.github_minutes(minutes)
            if current and interval > 0 and (current != repo or time.monotonic() - last >= interval * 60):
                repo, last = current, time.monotonic()
                refresh()

    registry = server.RequestHandlerClass.workspace
    if access_file is not None and registry.contains(access_file.resolve()):
        server.server_close()
        raise BoardError("Keep the access file outside all project roots and the workspace directory")
    for project in registry.projects():
        project_board, _ = registry.resolve(project["slug"])
        if minutes > 0:
            threading.Thread(target=keep_github, args=(project_board,), daemon=True).start()
        elif sync_first and project_board.config().get("github", {}).get("repo"):
            threading.Thread(target=keep_synced, args=(project_board.sync,), daemon=True).start()
        if project_board.config().get("record_checkout"):
            threading.Thread(target=keep_synced, args=(project_board.refresh_records,), daemon=True).start()
    print(f"Issue board: http://127.0.0.1:{server.server_address[1]}/  (Ctrl+C stops it)", flush=True)
    if access:
        print("Private workspace: named credentials required", flush=True)
    elif not loopback(host):
        trusted = ", ".join(map(str, server.RequestHandlerClass.networks))
        print(f"Network: listening on {host}:{server.server_address[1]}; "
              + (f"open to {trusted} by IP or .local name; " if trusted else "") + "others need the access token", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
