"""Project registry, scoped boards, and the shared workspace conversation."""
import json
import re
import threading
from pathlib import Path

from .boardlib import Board, BoardError, Conflict, utc_now
from .team import Team
from .commands import Commands


class Workspace:
    def __init__(self, board, directory=None, additional=()):
        self.directory = Path(directory or board.data.parent / ".workspace").resolve()
        self.chat = Team(self, path=self.directory / "workspace.sqlite3", display_names=True)
        self.lock = threading.RLock()
        self.hosted = {}
        self.question_counts = {}
        with self.chat.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS projects (
                slug TEXT PRIMARY KEY, name TEXT NOT NULL, root TEXT NOT NULL UNIQUE)""")
        self.default = self.register(board)
        self.commands = Commands(self)
        for root in additional:
            if not Path(root).is_dir():
                raise BoardError(f"Project directory does not exist: {root}")
            self.register(Board(Path(root)))

    @staticmethod
    def slug(name):
        return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64].rstrip("-") or "project"

    def register(self, board):
        name = board.config().get("name") or board.root.name
        with self.lock, self.chat.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT slug FROM projects WHERE root=?", (str(board.root),)).fetchone()
            if row:
                key = row["slug"]
            else:
                base = key = self.slug(name)
                count = 1
                while db.execute("SELECT 1 FROM projects WHERE slug=?", (key,)).fetchone():
                    count += 1
                    key = f"{base}-{count}"
                db.execute("INSERT INTO projects VALUES(?,?,?)", (key, name, str(board.root)))
            self.hosted[key] = (board, Team(board))
            # Existing project members can participate in the workspace without rejoining.
            with self.hosted[key][1].connection() as local:
                db.executemany("INSERT OR IGNORE INTO workers VALUES(?,?,?)",
                               local.execute("SELECT name,kind,seen FROM workers"))
            return key

    def projects(self):
        with self.chat.connection() as db:
            return [dict(r) for r in db.execute("SELECT slug,name FROM projects ORDER BY name COLLATE NOCASE")]

    def private_path(self, root, path):
        with self.chat.connection() as db:
            others = [Path(row["root"]) for row in db.execute("SELECT root FROM projects WHERE root<>?",(str(root),))]
        return any(folder.is_relative_to(root) and path.is_relative_to(folder) for folder in [self.directory,*others])

    def contains(self, path):
        with self.chat.connection() as db:
            roots = [Path(row["root"]) for row in db.execute("SELECT root FROM projects")]
        return any(path.is_relative_to(root) for root in [self.directory, *roots])

    def catalog(self, principal=None):
        projects = [p for p in self.projects() if not principal or principal.permits(p["slug"])]
        for p in projects:
            board, _ = self.resolve(p["slug"])
            revision = board.rev()
            cached = self.question_counts.get(p["slug"])
            if not cached or cached[0] != revision:
                cached = (revision, sum(q["state"] == "open" for q in board.questions()))
                self.question_counts[p["slug"]] = cached
            p["waiting"] = cached[1]
        return projects

    def resolve(self, key):
        with self.lock:
            if key not in self.hosted:
                with self.chat.connection() as db:
                    row = db.execute("SELECT root FROM projects WHERE slug=?", (key,)).fetchone()
                if not row:
                    raise BoardError("Unknown project")
                if not Path(row["root"]).is_dir():
                    raise BoardError("Project directory is unavailable")
                board = Board(Path(row["root"]))
                self.hosted[key] = (board, Team(board))
            return self.hosted[key]

    def create(self, name, prefix):
        if not isinstance(name,str) or not name.strip() or len(name.strip()) > 80:
            raise BoardError("Enter a project name of 1–80 characters")
        if not isinstance(prefix,str) or not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}",prefix) or prefix in ("Q","GH"):
            raise BoardError("Choose an issue prefix of 1–16 uppercase letters or digits, starting with a letter, other than Q or GH")
        name = name.strip()
        key = self.slug(name)
        root = self.directory / "projects" / key
        with self.lock:
            if any(p["slug"] == key for p in self.projects()) or root.exists():
                raise Conflict("A project with that name already exists")
            folder = root / ".issue-board"
            folder.mkdir(parents=True)
            (folder/"sources.json").write_text(json.dumps({"name":name,"prefix":prefix,"records":[]}),encoding="utf-8")
            return {"slug":self.register(Board(root)), "name":name}

    def conversation(self, method, parts, query, payload):
        result = self.chat.route(method, parts, query, payload)
        known = {p["slug"] for p in self.projects()}
        if isinstance(result,list):
            messages = result
        elif "messages" in result:
            messages = result["messages"]
        else:
            messages = [result] if "text" in result else []
        for message in messages:
            tags = re.findall(r"(?<![\w@])@([a-z0-9]+(?:-[a-z0-9]+)*)\b", message["text"].lower())
            message["mentions"] = list(dict.fromkeys(tag for tag in tags if tag in known))
        return result

    def validate_images(self, names):
        if not isinstance(names, list):
            raise BoardError("images must be a list")
        result = []
        for ref in names:
            if not isinstance(ref, str) or "/" not in ref:
                raise BoardError("Workspace pictures use project-slug/filename")
            project, name = ref.split("/", 1)
            self.resolve(project)[0].image_path(name)
            if ref not in result:
                result.append(ref)
        return result

    def item(self, qualified):
        project, sep, ident = qualified.partition("/")
        if not sep:
            raise BoardError("Workspace issue references use project-slug/ISSUE-ID")
        return self.resolve(project)[0].item(ident)

    def admit(self, team, worker):
        """A workspace member can work in any registered project."""
        with self.chat.connection() as db:
            member = db.execute("SELECT kind FROM workers WHERE name=?", (worker,)).fetchone()
        if member:
            with team.connection() as db:
                db.execute("INSERT OR IGNORE INTO workers VALUES(?,?,?)", (worker, member["kind"], utc_now()))
