"""Loopback HTTP API and web application."""
from __future__ import annotations

import base64
import contextlib
import html
import json
import mimetypes
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .boardlib import Board, BoardError, HERE, IMAGE_TYPES, MAX_IMAGE, SECRET_NAMES, TEXT_SUFFIXES
from .team import Conflict, handle
from .workspace import Workspace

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


class Handler(BaseHTTPRequestHandler):
    board: Board
    hosts: set[str]
    server_version = "IssueBoard/1"

    def log_message(self, *args):  # quiet: the board is a background tool
        pass

    def reply(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def json(self, payload, status: int = 200) -> None:
        self.reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def allowed(self, write: bool) -> bool:
        """Local pages only: refuse other hosts (DNS rebinding) and cross-site writes."""
        if self.headers.get("Host", "") not in self.hosts:
            return False
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc not in self.hosts:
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

    def route(self, method: str, parts: list[str], query: dict):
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
        if method == "GET" and (not parts or parts[0] not in ("api", "images", "file")):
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
        if method == "POST" and rest == ["sync"]:
            return {**board.sync(), "rev": board.rev()}
        if method == "POST" and rest == ["images"]:
            # JSON with base64 keeps the rule that every write is application/json (no cross-site form can send it).
            data = str(self.payload(MAX_IMAGE * 4 // 3 + 4096).get("data", ""))
            name = board.store_image(base64.b64decode(data.split(",", 1)[-1], validate=True))
            return {"file": name, "url": (f"/p/{key}" if self.scoped else "") + f"/images/{name}"}
        if rest[:1] == ["items"]:
            if method == "POST" and len(rest) == 1:
                body = self.payload()
                item = board.add_manual(body.get("title", ""), body.get("body", ""), body.get("type", "task"),
                                        body.get("area", ""), priority=body.get("priority"), bundle=body.get("bundle"),
                                        images=body.get("images"), by=body.get("by", ""))
                return board.light(item)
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
        root = self.board.root
        path = (root / relative).resolve()
        inside = path.is_relative_to(root) and path.is_file()
        parts = path.relative_to(root).parts if inside else ()
        if (not inside or self.workspace.private_path(root, path) or ".git" in parts or any(SECRET_NAMES.search(part) for part in parts)
                or path.suffix.lower() not in TEXT_SUFFIXES or path.stat().st_size > 4_000_000):
            return self.json({"error": "this file is not shown"}, 404)
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        rows = "".join(f'<div class="l" id="L{n}"><i>{n}</i><span>{html.escape(line)}</span></div>'
                       for n, line in enumerate(lines, 1))
        page = FILE_PAGE % {"title": html.escape("/".join(parts)), "rows": rows}
        return self.reply(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def do_PATCH(self):
        self.handle_request("PATCH")

    def do_DELETE(self):
        self.handle_request("DELETE")


def make_server(board: Board, port: int = 8791, workspace=None, additional=()) -> ThreadingHTTPServer:
    """Bound to this machine only. Port 0 picks a free port (tests)."""
    server = ThreadingHTTPServer(("127.0.0.1", port), type("BoardHandler", (Handler,), {"workspace": Workspace(board, workspace, additional)}))
    actual = server.server_address[1]
    server.RequestHandlerClass.hosts = {f"127.0.0.1:{actual}", f"localhost:{actual}"}
    return server


def serve(board: Board, port: int, minutes: float, sync_first: bool, workspace=None, additional=()) -> None:
    server = make_server(board, port, workspace, additional)

    def keep_synced(board):
        first = True
        while True:
            if not first or sync_first:
                try:
                    board.sync()
                except BoardError as error:
                    print(error, file=sys.stderr)
            first = False
            if minutes <= 0:
                return
            time.sleep(minutes * 60)

    registry = server.RequestHandlerClass.workspace
    for project in registry.projects():
        project_board, _ = registry.resolve(project["slug"])
        if project_board.config().get("github", {}).get("repo"):
            threading.Thread(target=keep_synced, args=(project_board,), daemon=True).start()
    print(f"Issue board: http://127.0.0.1:{server.server_address[1]}/  (Ctrl+C stops it)", flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
