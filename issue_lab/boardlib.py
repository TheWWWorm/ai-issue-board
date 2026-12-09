#!/usr/bin/env python3
"""Issue board: what was caught, what was addressed, which reports belong together.

The board shows three kinds of entries side by side:

* GitHub issues of the public tracker (fetched with `gh`, or the public REST
  API when `gh` is absent) and kept in the ignored cache `.dev/board/`;
* findings parsed straight from the audit and fix records listed in
  `sources.json` (the Markdown stays the source of truth and is never edited);
* entries added on the board itself.

Everything people or agents decide on the board (status, priority, bundle,
tags, links, notes, own entries) lives in the tracked `board.json`, one entry
per line so concurrent edits merge. A new sync or a changed record never
discards those decisions; a status set by hand holds until the source itself
changes state.

See README.md and python board.py --help for the workflow. Standard library only.
"""
from __future__ import annotations

import base64
import contextlib
import copy
import difflib
from uuid import uuid4
from .locking import exclusive
from .record_checkout import fetch_records, record_path
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Work moves new -> active -> fixed (in source, its regression passes) -> tested (passed in an editor
# or development game run) -> verified (passed on a packaged build) -> closed. A fix that has no
# packaged form (tools, docs) may go from fixed or tested straight to closed.
STATUSES = ("new", "active", "fixed", "tested", "verified", "closed")
ADDRESSED = ("fixed", "tested", "verified", "closed")
# The board had one "resolved" state before the three checks were told apart; it means "fixed".
LEGACY_STATUSES = {"resolved": "fixed"}
# A packaged check names the package it ran on; verified needs that SHA-256 in a note.
PACKAGE_DIGEST = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", re.I)


def canon_status(status):
    return LEGACY_STATUSES.get(status, status)


TYPES = ("bug", "feature", "finding", "issue", "task")
# A question waits for the owner (open) until they reply (answered); the asker closes it once acted on.
QUESTION_STATES = ("open", "answered", "closed")
OPEN_SECTIONS = r"still open|still to port|remaining|not fixed|todo"
TEXT_SUFFIXES = {
    ".md", ".txt", ".json", ".py", ".cpp", ".h", ".hpp", ".inl", ".c", ".cs", ".gd", ".gdshader", ".glsl",
    ".usf", ".ush", ".ini", ".toml", ".yml", ".yaml", ".cfg", ".js", ".mjs", ".cjs", ".ps1", ".sh", ".html",
    ".css", ".t", ".csv", ".xml",
}
# Pictures attached to entries, questions and replies: kept in images/ beside board.json under their content hash,
# so a screenshot from a report stays with the entry for later reference (Q-13 asked for one that was never kept).
IMAGE_KINDS = ((b"\x89PNG\r\n\x1a\n", "png", "image/png"), (b"\xff\xd8\xff", "jpg", "image/jpeg"),
               (b"GIF87a", "gif", "image/gif"), (b"GIF89a", "gif", "image/gif"))
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
IMAGE_NAME = re.compile(r"^[0-9a-f]{20}\.(png|jpg|gif|webp)$")
MAX_IMAGE = 15_000_000
MAX_FILE = 25_000_000
ATTACHMENT_TEXT_SUFFIXES = TEXT_SUFFIXES | {".log", ".runtime-xml", ".tsv", ".svg", ".sql", ".jsonl"}


def is_text_attachment(path: Path) -> bool:
    return (path.suffix.lower() in ATTACHMENT_TEXT_SUFFIXES
            or (mimetypes.guess_type(path.name)[0] or "").startswith("text/"))


def image_kind(data: bytes) -> str:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    for magic, kind, _ in IMAGE_KINDS:
        if data.startswith(magic):
            return kind
    raise BoardError("an image is a PNG, JPEG, GIF or WebP file")


def code_digest() -> str:
    """What the server's code on disk is now; a server compares it with what it started with. The page is left out:
    it is read from disk on every load, so a page-only change needs no restart."""
    return hashlib.sha1(b"".join(p.read_bytes() for p in sorted(HERE.glob("*.py")))).hexdigest()


SECRET_NAMES = re.compile(r"(^\.env)|credential|secret|\.(pem|p12|pfx|jks|keystore|key)$", re.I)
STOP_WORDS = {
    "the", "and", "can", "for", "with", "not", "are", "was", "its", "that", "this", "from", "when", "after",
    "before", "into", "bug", "при", "или", "для", "что", "это", "как", "его", "все", "без", "над", "под",
}


class BoardError(Exception):
    """A request the board refuses; the message is shown to the caller."""


class Conflict(BoardError):
    """Another worker holds this task."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def claim_time(decided):
    if not decided.get("worker"):
        return ""
    return decided.get("claimed_at") or next(
        (note["at"] for note in reversed(decided.get("notes", []))
         if note["by"] == decided["worker"] and note["text"] == "Claimed task"), "")


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return 0


def norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def slug(text: str, limit: int = 48) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def digest(text: str) -> str:
    return hashlib.sha1(norm(text).encode("utf-8")).hexdigest()


def stems(text: str) -> set[str]:
    """Crude word stems, enough to pair inflected Russian and English titles."""
    return {word[:5] for word in norm(text).split() if len(word) >= 3 and word not in STOP_WORDS}


def plain(text: str) -> str:
    return re.sub(r"[*`]", "", text).strip()


def first_sentence(text: str, limit: int = 110) -> str:
    """The lead of an entry: up to the first `. ` or `: ` that is not inside quotes or brackets."""
    cut = text.strip()
    for match in re.finditer(r"(?<=[^.])[.:]\s", text):
        lead = text[: match.start()]
        if lead.count('"') % 2 == 0 and lead.count("(") == lead.count(")"):
            cut = lead.strip()
            break
    return cut if len(cut) <= limit else cut[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Records: findings read from Markdown audits and fix records
# ---------------------------------------------------------------------------

HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
PRIORITY_HEADING = re.compile(r"^(?:(Fixed)\s+)?P([1-4])\s+(.+)$")
PRIORITY_CELL = re.compile(r"^P([1-4])\s+(.+)$")
NUMBERED = re.compile(r"^(\d+)\.\s+(.*)$")
BULLET = re.compile(r"^[-*]\s+(.*)$")
RECORD_DATE = re.compile(r"(\d{4})-?(\d{2})-?(\d{2})")


def blocks(text: str) -> list[dict]:
    """One block per heading with its body lines; headings inside code fences are text."""
    found, current, fence, parent = [], None, False, ""
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fence = not fence
        match = None if fence else HEADING.match(line)
        if match:
            level, title = len(match[1]), match[2].strip()
            if level <= 2:
                parent = title if level == 2 else ""
            current = {"level": level, "title": title, "line": number, "body": [], "parent": parent}
            found.append(current)
        elif current is not None:
            current["body"].append((number, line))
    return found


def table_rows(body: list[tuple[int, str]]) -> list[tuple[int, list[str], list[str]]]:
    """(line, header cells, row cells) for every data row of every pipe table."""
    rows, header, expect_rule = [], None, False
    for number, line in body:
        if not line.lstrip().startswith("|"):
            header = None
            continue
        cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if header is None:
            header, expect_rule = cells, True
        elif expect_rule:
            expect_rule = False
            if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                rows.append((number, header, cells))
        else:
            rows.append((number, header, cells))
    return rows


def grouped(body: list[tuple[int, str]], start: re.Pattern, hanging: bool) -> list[tuple[int, re.Match, str]]:
    """List entries with their continuation lines joined: (line, first-line match, full text)."""
    out, current = [], None
    for number, line in body:
        match = start.match(line)
        if match:
            current = [number, match, [match[match.lastindex]]]
            out.append(current)
        elif current is not None and line.strip() and (not hanging or line[:1] in " \t"):
            current[2].append(line.strip())
        else:
            current = None
    return [(number, match, " ".join(parts)) for number, match, parts in out]


def parse_record(record: dict, text: str) -> list[dict]:
    """Findings of one Markdown record, in document order. See sources.json for the shapes."""
    shapes = set(record.get("shapes", []))
    only = re.compile(record["sections"], re.I) if record.get("sections") else None
    open_sections = re.compile(record.get("open", OPEN_SECTIONS), re.I)
    bullet_sections = re.compile(record["bullet_sections"], re.I) if record.get("bullet_sections") else None
    done = re.compile(record.get("done", r"^DONE\b"))
    date = RECORD_DATE.search(Path(record["path"]).name)
    stamp = f"{date[1]}-{date[2]}-{date[3]}T00:00:00Z" if date else ""
    items, taken = [], set()

    def add(ident, title, status, body, line, area="", priority=None, hashed=True):
        if hashed:
            full, size = digest(ident), 7
            while f"{record['prefix']}-{full[:size]}" in taken and size < len(full):
                size += 1
            ident = full[:size]
        key = f"{record['prefix']}-{ident}"
        if key in taken:
            return
        taken.add(key)
        items.append({
            "id": key, "source": "record", "record": record["prefix"], "record_label": record.get("label", record["prefix"]),
            "title": plain(title).rstrip("."), "type": "finding", "area": area, "priority": priority,
            "source_status": canon_status(status), "path": record["path"], "line": line, "body": body.strip(),
            "created": stamp, "updated": stamp,
        })

    for block in blocks(text):
        if "priority-headings" in shapes:
            match = PRIORITY_HEADING.match(block["title"])
            if match:
                body = "\n".join(line for _, line in block["body"])
                add(match[3], match[3], "fixed" if match[1] else "new", body, block["line"],
                    area=block["parent"], priority=int(match[2]))
            continue
        if block["level"] < 2 or (only and not only.search(block["title"])):
            continue
        fallback = "new" if open_sections.search(block["title"]) else record.get("default_status", "fixed")
        if "numbered" in shapes:
            area = re.sub(r"\s*\(owner:.*\)\s*$", "", block["parent"] or block["title"])
            for line, match, entry in grouped(block["body"], NUMBERED, hanging=False):
                rest = re.sub(r"^DONE\b\s*(\([^)]*\))?[.:;,]?\s*", "", entry)
                add(f"{slug(area).split('-')[0]}-{match[1]}", first_sentence(rest),
                    "fixed" if done.search(entry) else "new", entry, line, area=area, hashed=False)
        if "tables" in shapes:
            for line, header, cells in table_rows(block["body"]):
                title, priority = cells[0], None
                match = PRIORITY_CELL.match(plain(title))
                if match:
                    priority, title = int(match[1]), match[2]
                body = "\n\n".join(f"**{name}:** {cell}" for name, cell in zip(header[1:], cells[1:]) if cell)
                add(title, title, fallback, body, line, area=record.get("area", ""), priority=priority)
        if "bullets" in shapes and (bullet_sections is None or bullet_sections.search(block["title"])):
            for line, _, entry in grouped(block["body"], BULLET, hanging=True):
                lead = re.match(r"\*\*(.+?)\*\*\s*(.*)$", entry)
                title = lead[1].rstrip(".: ") if lead else first_sentence(entry)
                add(title, title, fallback, entry, line, area=record.get("area", ""))
    return items


def merge_resolutions(records: list[dict], by_prefix: dict[str, list[dict]]) -> None:
    """Attach a fix record's rows to the audit findings they answer (`resolves` in sources.json)."""
    for record in records:
        target = by_prefix.get(record.get("resolves", ""))
        rows = by_prefix.get(record["prefix"])
        if not target or not rows:
            continue
        by_title = {norm(item["title"]): item for item in target}
        kept = []
        for row in rows:
            key = norm(row["title"])
            finding = by_title.get(key)
            if finding is None:
                close = difflib.get_close_matches(key, list(by_title), n=1, cutoff=0.9)
                finding = by_title[close[0]] if close else None
            if finding is None:
                kept.append(row)
                continue
            if row["source_status"] == "fixed":
                finding["source_status"] = "fixed"
            finding["fix"] = {"label": row["record_label"], "path": row["path"], "line": row["line"], "body": row["body"]}
        by_prefix[record["prefix"]] = kept


# ---------------------------------------------------------------------------
# GitHub issues
# ---------------------------------------------------------------------------

TITLE_KIND = re.compile(r"^(BUGS SUMMARY|BUG|FEATURE REQUEST|SUGGESTION|UNREAL ENGINE REVIEW)\b\s*[:\-]?\s*")
TITLE_AREA = re.compile(r"^(GAMEPLAY|MULTIPLAYER|UI|GRAPHICS|AUDIO|PERFORMANCE)\b\s*[:\-]\s*")
TITLE_BUILD = re.compile(r"\s*-\s*CursedLands-(\S+)\s*$")
KINDS = {"BUG": "bug", "FEATURE REQUEST": "feature", "SUGGESTION": "feature"}
ISSUE_LINK = re.compile(r"\[#(\d+)\]\(https://github\.com/[^)]+/issues/\1\)")
GH_FIELDS = "number,title,state,stateReason,labels,createdAt,updatedAt,closedAt,url,author,comments,body"


def read_title(raw: str, suffixes=()) -> dict:
    """Split the tracker's `KIND - AREA - text - <campaign> - CursedLands-<build>` convention."""
    title, build, kind, area = raw.strip(), "", "issue", ""
    match = TITLE_BUILD.search(title)
    if match:
        build, title = match[1], title[: match.start()]
    for suffix in suffixes:
        title = re.sub(rf"\s*-\s*{re.escape(suffix)}\s*$", "", title)
    match = TITLE_KIND.match(title)
    if match:
        kind, rest = KINDS.get(match[1], "issue"), title[match.end():]
        match = TITLE_AREA.match(rest)
        if match:
            area = match[1] if match[1] == "UI" else match[1].capitalize()
            rest = rest[match.end():]
        title = rest.strip() or title
    return {"title": title.strip(), "build": build, "type": kind, "area": area}


GITHUB_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
# An abbreviated or full Git commit ID: hexadecimal with at least one digit and one letter.
COMMIT_ID = re.compile(r"(?=[0-9a-f]*[a-f])(?=[a-f]*[0-9])[0-9a-f]{7,40}")
GITHUB_TOKEN = re.compile(r"[A-Za-z0-9_]{20,255}")
GITHUB_MINUTES = 7 * 24 * 60


def github_get(url: str, token: str = "") -> list:
    """One page of a read-only GitHub REST request; only GET is ever sent."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "issue-board"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(request, timeout=60) as reply:
        return json.loads(reply.read().decode("utf-8"))


def fetch_github(repo: str, token: str = "") -> tuple[list[dict], str]:
    """All issues of `repo`, newest first, in the cache's own shape. Returns (issues, how).

    With a project token, issues and their comments come from the REST API. Without one, `gh` (with comments)
    or the anonymous REST API (without comments) is used. Nothing is ever written to GitHub."""
    gh = None if token else shutil.which("gh")
    if gh:
        run = subprocess.run(
            [gh, "issue", "list", "--repo", repo, "--state", "all", "--limit", "5000", "--json", GH_FIELDS],
            capture_output=True, text=True, encoding="utf-8", timeout=180)
        if run.returncode == 0:
            return [{
                "number": i["number"], "title": i["title"], "state": i["state"].lower(),
                "state_reason": (i.get("stateReason") or "").lower(), "labels": [l["name"] for l in i.get("labels", [])],
                "created": i.get("createdAt") or "", "updated": i.get("updatedAt") or "", "closed": i.get("closedAt") or "",
                "url": i["url"], "author": (i.get("author") or {}).get("login", ""), "body": i.get("body") or "",
                "comments": len(i.get("comments") or []),
                "thread": [{"author": (c.get("author") or {}).get("login", ""), "at": c.get("createdAt", ""),
                            "body": c.get("body", "")} for c in i.get("comments") or []],
            } for i in json.loads(run.stdout)], "gh"
    issues, page = [], 1
    while True:
        batch = github_get(f"https://api.github.com/repos/{repo}/issues?state=all&per_page=100&page={page}", token)
        issues += [{
            "number": i["number"], "title": i["title"], "state": i["state"],
            "state_reason": i.get("state_reason") or "", "labels": [l["name"] for l in i.get("labels", [])],
            "created": i.get("created_at") or "", "updated": i.get("updated_at") or "", "closed": i.get("closed_at") or "",
            "url": i["html_url"], "author": (i.get("user") or {}).get("login", ""), "body": i.get("body") or "",
            "comments": i.get("comments", 0), "thread": [],
        } for i in batch if "pull_request" not in i]
        if len(batch) < 100:
            break
        page += 1
    if not token:
        return issues, "rest"
    threads: dict[int, list[dict]] = {}
    page = 1
    while True:
        batch = github_get(f"https://api.github.com/repos/{repo}/issues/comments"
                           f"?sort=created&direction=asc&per_page=100&page={page}", token)
        for comment in batch:
            number = str(comment.get("issue_url", "")).rsplit("/", 1)[-1]
            threads.setdefault(number, []).append({"author": (comment.get("user") or {}).get("login", ""),
                                                   "at": comment.get("created_at") or "", "body": comment.get("body") or ""})
        if len(batch) < 100:
            break
        page += 1
    for issue in issues:
        issue["thread"] = threads.get(str(issue["number"]), [])
    return issues, "token"


# ---------------------------------------------------------------------------
# The board
# ---------------------------------------------------------------------------

class Board:
    def __init__(self, root: Path | None = None, data: Path | None = None, cache_dir: Path | None = None,
                 config: Path | None = None, fetch=fetch_github):
        self.root = Path(root or Path.cwd()).resolve()
        folder = self.root / ".issue-board"
        legacy = self.root / "tools" / "issue_board"
        if (legacy / "sources.json").is_file() and not (folder / "sources.json").is_file():
            folder = legacy
        self.legacy = folder == legacy
        self.data = Path(data) if data else folder / "board.json"
        self.images_dir = self.data.parent / "images"
        self.files_dir = self.data.parent / "files"
        self.started_code = code_digest()
        self.cache_dir = Path(cache_dir) if cache_dir else self.root / ".dev" / "board"
        self.config_path = Path(config) if config else folder / "sources.json"
        self.fetch = fetch
        self.sync_error = ""
        self._memo: dict = {}
        self._record_memo: dict = {}
        self._merged: tuple | None = None

    # -- cached reads -------------------------------------------------------

    def _read(self, path: Path, loader, default):
        """`loader(text)` of a file, recomputed only when the file changes."""
        try:
            stat = path.stat()
        except OSError:
            return default
        key = (stat.st_mtime_ns, stat.st_size)
        hit = self._memo.get(path)
        if hit and hit[0] == key:
            return hit[1]
        value = loader(path.read_text(encoding="utf-8"))
        self._memo[path] = (key, value)
        return value

    @property
    def prefix(self) -> str:
        prefix = self.config().get("prefix", "CL" if self.legacy else "TASK")
        reserved = {"Q", "GH", *(r["prefix"] for r in self.config().get("records", []))}
        if not isinstance(prefix, str) or not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}", prefix) or prefix in reserved:
            raise BoardError("Use a distinct manual prefix of 1–16 uppercase letters or digits, starting with a letter")
        return prefix

    def config(self) -> dict:
        return self._read(self.config_path, json.loads, {})

    @property
    def record_cache(self) -> Path:
        return self.cache_dir / "records.json"

    def record_snapshot(self, config: dict) -> dict:
        if not config.get("record_checkout"):
            return {}
        snapshot = self._read(self.record_cache, json.loads, {})
        return snapshot if snapshot.get("checkout") == config["record_checkout"] else {}

    def record_settings(self) -> dict:
        config = self.config()
        snapshot = self.record_snapshot(config)
        records = config.get("records", [])
        checkout = config.get("record_checkout")
        public_checkout = {k: checkout[k] for k in ("repo", "branch") if k in checkout} if isinstance(checkout, dict) else None
        version = hashlib.sha256(json.dumps([checkout, records], sort_keys=True).encode()).hexdigest()
        return {"records": records, "version": version, "checkout": public_checkout, "commit": snapshot.get("commit", "")}

    def save_records(self, records, version, private_path) -> dict:
        with self._write_lock():
            config = self.config()
            if version != self.record_settings()["version"]:
                raise BoardError("The source list changed. Reload it before saving.")
            if not isinstance(records, list):
                raise BoardError("Records must be a JSON array")
            prefixes = {"Q", "GH", self.prefix}
            for record in records:
                if not isinstance(record, dict):
                    raise BoardError("Each record must be a JSON object")
                path, prefix = record.get("path"), record.get("prefix")
                if not record_path(path) or any(SECRET_NAMES.search(part) for part in path.split("/")):
                    raise BoardError("Use a repository-relative Markdown path for each record")
                if not config.get("record_checkout"):
                    target = (self.root / path).resolve()
                    if (not target.is_relative_to(self.root) or private_path(self.root, target)
                            or any(part == ".git" or SECRET_NAMES.search(part)
                                   for part in target.relative_to(self.root).parts)
                            or not record_path(target.relative_to(self.root).as_posix())
                            or target.is_dir()):
                        raise BoardError("Record paths must name Markdown files inside this project")
                    if target.is_file() and target.stat().st_size > 4_000_000:
                        raise BoardError("Markdown records must be at most 4 MB")
                if not isinstance(prefix, str) or not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}", prefix) or prefix in prefixes:
                    raise BoardError("Each record needs a distinct uppercase prefix, separate from the manual prefix, GH and Q")
                prefixes.add(prefix)
                shapes = record.get("shapes", [])
                if not isinstance(shapes, list) or not all(
                    shape in ("priority-headings", "tables", "numbered", "bullets") for shape in shapes
                ):
                    raise BoardError(f"Invalid record shapes for {prefix}")
                for key in ("label", "sections", "open", "bullet_sections", "done", "resolves", "area", "default_status"):
                    if key in record and not isinstance(record[key], str):
                        raise BoardError(f"{prefix} {key} must be a string")
                try:
                    parse_record(record, "")
                except re.error as error:
                    raise BoardError(f"Invalid pattern for {prefix}: {error}") from error
            config = {**config, "records": records}
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self._replace(self.config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
            return self.record_settings()

    def refresh_records(self) -> dict:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with exclusive(self.cache_dir / "records.guard"):
            config = self.config()
            checkout = config.get("record_checkout")
            if not checkout:
                raise BoardError("No Markdown checkout configured")
            paths = {record["path"] for record in config.get("records", [])}
            extras = self.checkout_extras(config)
            try:
                commit, files = fetch_records(self.cache_dir / "records.git", checkout, paths, extras)
            except ValueError as error:
                raise BoardError(str(error)) from error
            except (OSError, subprocess.SubprocessError) as error:
                raise BoardError("Markdown checkout refresh failed. Check Git, repository access and branch on the host.") from error
            with self._write_lock():
                current = self.config()
                if (current.get("record_checkout") != checkout or {r["path"] for r in current.get("records", [])} != paths
                        or self.checkout_extras(current) != extras):
                    raise BoardError("Markdown sources changed during refresh. Refresh again.")
                snapshot = {"checkout": checkout, "commit": commit, "files": files}
                if snapshot != self.record_snapshot(current):
                    self._replace(self.record_cache, json.dumps(snapshot, ensure_ascii=False))
            return {"commit": commit}

    def changelog(self) -> dict[int, list[str]]:
        def scan(text):
            release, found = "Unreleased", {}
            for line in text.splitlines():
                if line.startswith("## "):
                    release = line[3:].split(" ")[0]
                for match in ISSUE_LINK.finditer(line):
                    releases = found.setdefault(int(match[1]), [])
                    if release not in releases:
                        releases.append(release)
            return found
        return self._catalog("changelog", scan)

    def tests(self) -> dict[int, list[str]]:
        def scan(text):
            found = {}
            for row in json.loads(text).get("tests", []):
                for issue in row.get("issues") or []:
                    found.setdefault(int(issue), []).append(row["id"])
            return found
        return self._catalog("test_catalog", scan)

    @staticmethod
    def checkout_extras(config: dict) -> set[str]:
        """The changelog and test catalog, fetched with the records when they come from a checkout."""
        return {config[k] for k in ("changelog", "test_catalog") if config.get(k)}

    def _catalog(self, key: str, scan):
        config = self.config()
        name = config.get(key)
        if not name:
            return {}
        if not config.get("record_checkout"):
            return self._read(self.root / name, scan, {})
        text = self.record_snapshot(config).get("files", {}).get(name)
        hit = self._memo.get(key)
        if hit and hit[0] is text:
            return hit[1]
        value = scan(text) if text is not None else {}
        self._memo[key] = (text, value)
        return value

    def records(self) -> tuple[list[dict], list[dict]]:
        """(findings, per-record summary). Missing record files are reported, not fatal."""
        config = self.config()
        records = config.get("records", [])
        snapshot = self.record_snapshot(config).get("files", {})
        by_prefix, summary = {}, []
        for record in records:
            name = record["path"]
            text = snapshot.get(name) if config.get("record_checkout") else self._read(self.root / name, str, None)
            # Key by prefix as multiple records may parse the same file with different options.
            key = record["prefix"]
            hit = self._record_memo.get(key)
            if hit and hit[0] == record and hit[1] is text:
                parsed = hit[2]
            else:
                parsed = parse_record(record, text) if text is not None else None
                self._record_memo[key] = (record, text, parsed)
            by_prefix[record["prefix"]] = [dict(item) for item in parsed or []]
            summary.append({"prefix": record["prefix"], "label": record.get("label", record["prefix"]),
                            "path": record["path"], "missing": parsed is None})
        merge_resolutions(records, by_prefix)
        for row in summary:
            row["count"] = len(by_prefix[row["prefix"]])
        return [item for record in records for item in by_prefix[record["prefix"]]], summary

    def github(self) -> dict:
        return self._read(self.cache_dir / "github.json", json.loads, {"issues": [], "at": "", "repo": ""})

    def overlay(self) -> dict:
        data = copy.deepcopy(self._read(self.data, json.loads, {}))  # callers edit their copy
        for decided in data.get("items", {}).values():
            for key in ("status", "status_from"):
                if key in decided:
                    decided[key] = canon_status(decided[key])
        return {**data, "schema": 1, "bundles": list(data.get("bundles", [])), "items": dict(data.get("items", {})),
                "manual": list(data.get("manual", [])), "questions": list(data.get("questions", []))}

    def rev(self) -> str:
        """Changes whenever anything the board shows could have changed."""
        paths = [self.data, self.cache_dir / "github.json", self.config_path]
        config = self.config()
        if config.get("record_checkout"):
            paths.append(self.record_cache)
        else:
            paths += [self.root / r["path"] for r in config.get("records", [])]
            paths += [self.root / config[k] for k in ("changelog", "test_catalog") if config.get(k)]
        parts = []
        for path in paths:
            try:
                stat = path.stat()
                parts.append(f"{stat.st_mtime_ns}:{stat.st_size}")
            except OSError:
                parts.append("-")
        return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]

    # -- the merged view ----------------------------------------------------

    def items(self) -> dict[str, dict]:
        """Every entry with the board's decisions applied, keyed by id. Read-only: the result is cached."""
        rev = self.rev()
        if self._merged and self._merged[0] == rev:
            return self._merged[1]
        overlay, changelog, tests = self.overlay(), self.changelog(), self.tests()
        merged: dict[str, dict] = {}
        suffixes = self.config().get("github", {}).get("title_suffixes", ())
        cached = self.github()
        repo = self.config().get("github", {}).get("repo", "")
        # Issues fetched for another repository stay out once the project names a different one.
        for issue in cached.get("issues", []) if cached.get("repo", "").casefold() == repo.casefold() else []:
            number = issue["number"]
            releases = changelog.get(number, [])
            status = "closed" if issue["state"] == "closed" else "fixed" if releases else "new"
            links = [{"title": f"GitHub #{number}", "url": issue["url"]}]
            links += [{"title": f"Changelog {release}", "url": self.config().get("changelog", "")} for release in releases]
            links += [{"title": f"Regression test {test}", "url": self.config().get("test_catalog", "")}
                      for test in tests.get(number, [])]
            merged[f"GH-{number}"] = {
                **(read_title(issue["title"], suffixes) if self.config().get("github", {}).get("parse_game_titles", self.legacy)
                   else {"title": issue["title"], "build": "", "area": "", "type": "issue"}), "id": f"GH-{number}", "source": "github", "number": number,
                "raw_title": issue["title"], "priority": None, "source_status": status, "url": issue["url"],
                "created": issue["created"], "updated": issue["updated"], "closed": issue["closed"],
                "author": issue["author"], "comments": issue["comments"], "state_reason": issue["state_reason"],
                "labels": issue["labels"], "releases": releases, "body": issue["body"], "thread": issue["thread"],
                "auto_links": links,
            }
        for item in self.records()[0]:
            links = [{"title": item["record_label"], "url": f"{item['path']}#L{item['line']}"}]
            if item.get("fix"):
                links.append({"title": item["fix"]["label"], "url": f"{item['fix']['path']}#L{item['fix']['line']}"})
            merged[item["id"]] = {**item, "auto_links": links}
        for entry in overlay["manual"]:
            merged[entry["id"]] = {"type": "task", "area": "", "priority": None, "body": "", **entry,
                                   "source": "manual", "source_status": "new", "auto_links": []}
        for ident, decided in overlay["items"].items():
            if ident not in merged:
                # The source entry went away (retitled or removed); keep what was decided visible.
                merged[ident] = {"id": ident, "source": "gone", "title": decided.get("title", "(source entry is gone)"),
                                 "type": "issue", "area": "", "priority": None, "source_status": "new",
                                 "body": "", "auto_links": [], "created": "", "updated": ""}
        bundles = {bundle["id"] for bundle in overlay["bundles"]}
        for ident, item in merged.items():
            decided = overlay["items"].get(ident, {})
            held = decided.get("status") in STATUSES and decided.get("status_from") == item["source_status"]
            item["status"] = decided["status"] if held else item["source_status"]
            item["overridden"] = held
            if decided.get("priority"):
                item["priority"] = decided["priority"]
            item["bundle"] = decided.get("bundle") if decided.get("bundle") in bundles else None
            item["worker"] = decided.get("worker", "")
            item["claimed_at"] = claim_time(decided)
            item["tags"] = decided.get("tags", [])
            item["links"] = decided.get("links", [])
            item["notes"] = decided.get("notes", [])
            item["images"] = decided.get("images", [])
            if "files" in decided:
                item["files"] = decided["files"]
        self._merged = (rev, merged)
        return merged

    @staticmethod
    def light(item: dict) -> dict:
        """The fields lists and cards need; bodies and threads stay out of the overview."""
        skip = {"body", "thread", "fix", "notes", "links", "auto_links", "labels", "images", "files"}
        row = {key: value for key, value in item.items() if key not in skip}
        row["links_count"] = len(item["links"]) + len(item["auto_links"])
        row["notes_count"] = len(item["notes"])
        row["images_count"] = len(item["images"]) + len(item.get("files", []))
        row["has_fix"] = bool(item.get("fix"))
        return row

    def snapshot(self) -> dict:
        rev = self.rev()
        github, (_, records) = self.github(), self.records()
        return {
            "rev": rev, "items": [self.light(item) for item in self.items().values()],
            "bundles": self.overlay()["bundles"], "questions": self.questions(),
            "meta": {"project": self.config().get("name", self.root.name), "repo": self.config().get("github", {}).get("repo", ""),
                     "code_repo": self.code_repository()[0], "synced": github.get("at", ""),
                     "via": github.get("via", ""), "sync_error": self.sync_error, "records": records,
                     "record_commit": self.record_snapshot(self.config()).get("commit", ""),
                     "stale_server": code_digest() != self.started_code,
                     "statuses": STATUSES, "types": TYPES, "claim_limit": self.claim_limit,
                     "claim_stale_seconds": self.claim_stale_seconds},
        }

    def item(self, ident: str) -> dict:
        items = self.items()
        if ident not in items:
            raise BoardError(f"no entry {ident}")
        return items[ident]

    def similar(self, ident: str, limit: int = 8, floor: float = 0.34) -> list[dict]:
        return self.similar_title(self.item(ident)["title"], exclude=ident, limit=limit, floor=floor)

    def similar_title(self, title: str, *, exclude=None, limit: int = 8, floor: float = 0.34) -> list[dict]:
        mine = stems(title)
        scored = []
        for other in self.items().values():
            theirs = stems(other["title"])
            if other["id"] == exclude or not mine or not theirs:
                continue
            score = len(mine & theirs) / len(mine | theirs)
            if score >= floor:
                scored.append({"id": other["id"], "score": round(score, 2)})
        return sorted(scored, key=lambda row: -row["score"])[:limit]

    def stats(self):
        counts = {}
        for item in self.items().values():
            name = item.get("record_label") or {"github": "GitHub issues", "manual": "Board entries"}.get(item["source"], "Source gone")
            counts.setdefault(name, dict.fromkeys(STATUSES, 0))[item["status"]] += 1
        return counts

    def select(self, status=None, source=None, bundle=None, area=None, priority=None, text=None, open_only=False,
               *, type=None, claimed_by=None, tag=None, author=None):
        """Entries matching every given filter, most urgent first."""
        out = []
        status = canon_status(status)
        for item in self.items().values():
            if status and item["status"] != status:
                continue
            if open_only and item["status"] == "closed":
                continue
            if source and source.lower() not in (item["source"], (item.get("record") or "").lower()):
                continue
            if bundle and item["bundle"] != (None if bundle == "-" else bundle):
                continue
            if area and area.lower() not in item["area"].lower():
                continue
            if priority is not None and (item["priority"] or 0) != priority:
                continue
            if type and item["type"] != type:
                continue
            if claimed_by and item["worker"] != ("" if claimed_by == "-" else claimed_by):
                continue
            if tag and tag not in item["tags"]:
                continue
            if author and (item.get("author") or "") != author:
                continue
            if text and not all(word in f"{item['id']} {item['title']} {item['area']}".lower()
                                for word in text.lower().split()):
                continue
            out.append(item)
        out.sort(key=lambda i: i.get("updated") or "", reverse=True)
        return sorted(out, key=lambda i: i["priority"] or 9)

    # -- sync ---------------------------------------------------------------

    @property
    def github_token_path(self) -> Path:
        # Kept in the ignored cache, never in sources.json; the name keeps it out of the file viewer.
        return self.cache_dir / "github.credential"

    def github_token(self) -> str:
        try:
            return self.github_token_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def github_minutes(self, default: float) -> float:
        """The project's refresh interval in minutes; 0 means no periodic refresh."""
        minutes = self.config().get("github", {}).get("sync_minutes")
        return default if minutes is None else minutes

    def worker_recipe(self) -> dict:
        """How a machine runs an unattended worker for this project (see worker_setup)."""
        from .worker_setup import clean_recipe
        stored = self.config().get("worker")
        try:
            return clean_recipe(stored) if isinstance(stored, dict) else clean_recipe({})
        except BoardError:
            return clean_recipe({})

    def save_worker_recipe(self, recipe) -> dict:
        from .worker_setup import clean_recipe
        recipe = clean_recipe(recipe)
        with self._write_lock():
            config = {k: v for k, v in self.config().items() if k != "worker"}
            if recipe["repo"]:
                config["worker"] = recipe
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self._replace(self.config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        return recipe

    def github_settings(self) -> dict:
        github = self.config().get("github", {})
        return {"repo": github.get("repo", ""), "sync_minutes": github.get("sync_minutes"),
                "token_set": bool(self.github_token())}

    def code_repository(self) -> tuple[str, str]:
        """The GitHub repository and branch that repository-relative links and commit IDs belong to.

        A private record checkout names the code repository; otherwise the project's issue repository on main."""
        config = self.config()
        checkout = config.get("record_checkout")
        if isinstance(checkout, dict) and GITHUB_REPO.fullmatch(str(checkout.get("repo", ""))):
            branch = checkout.get("branch") or "main"
            if isinstance(branch, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch):
                return checkout["repo"], branch
        repo = config.get("github", {}).get("repo", "")
        return (repo, "main") if isinstance(repo, str) and GITHUB_REPO.fullmatch(repo) else ("", "")

    def code_url(self, relative: str) -> str:
        """GitHub's page for a commit ID or a repository path the host does not have; empty without a repository."""
        repo, branch = self.code_repository()
        if not repo or not relative or relative.startswith(("/", "\\")) or ".." in relative.split("/") \
                or re.match(r"^[a-zA-Z][\w+.-]*:", relative):
            return ""
        if COMMIT_ID.fullmatch(relative):
            return f"https://github.com/{repo}/commit/{relative}"
        return f"https://github.com/{repo}/blob/{urllib.parse.quote(branch)}/{urllib.parse.quote(relative)}"

    def save_github(self, repo, sync_minutes=None, token=None, clear_token=False) -> dict:
        """Set the project's GitHub source. The read-only token stays on the host and is never returned."""
        if not isinstance(repo, str) or (repo.strip() and not GITHUB_REPO.fullmatch(repo.strip())):
            raise BoardError("Use an owner/name GitHub repository, or leave it empty")
        if sync_minutes is not None and (isinstance(sync_minutes, bool) or not isinstance(sync_minutes, (int, float))
                                         or not 0 <= sync_minutes <= GITHUB_MINUTES):
            raise BoardError(f"Use a sync interval from 0 (off) to {GITHUB_MINUTES} minutes, or none for the host default")
        if token is not None and (not isinstance(token, str)
                                  or (token.strip() and not GITHUB_TOKEN.fullmatch(token.strip()))):
            raise BoardError("A GitHub token has 20 to 255 letters, digits or underscores")
        with self._write_lock():
            config = self.config()
            github = {k: v for k, v in config.get("github", {}).items() if k not in ("repo", "sync_minutes")}
            if repo.strip():
                github["repo"] = repo.strip()
            if sync_minutes is not None:
                github["sync_minutes"] = sync_minutes
            config = {k: v for k, v in config.items() if k != "github"}
            if github:
                config["github"] = github
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self._replace(self.config_path, json.dumps(config, ensure_ascii=False, indent=2) + "\n")
            if clear_token:
                self.github_token_path.unlink(missing_ok=True)
            elif token and token.strip():
                temp = self.github_token_path.with_name(f"{self.github_token_path.name}.{uuid4().hex}.tmp")
                with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
                    file.write(token.strip())
                os.replace(temp, self.github_token_path)
        return self.github_settings()

    def sync(self) -> dict:
        """Refresh the GitHub issues cache. Only reads from GitHub."""
        repo = self.config().get("github", {}).get("repo")
        if not repo:
            raise BoardError("sources.json names no GitHub repository")
        token = self.github_token()
        try:
            issues, via = self.fetch(repo, token) if token else self.fetch(repo)
        except (OSError, subprocess.SubprocessError, urllib.error.URLError, ValueError) as error:
            self.sync_error = f"GitHub sync failed: {error}".replace(token, "***") if token else f"GitHub sync failed: {error}"
            raise BoardError(self.sync_error) from error
        self.sync_error = ""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {"repo": repo, "at": utc_now(), "via": via,
                   "issues": sorted(issues, key=lambda issue: -issue["number"])}
        self._replace(self.cache_dir / "github.json", json.dumps(payload, ensure_ascii=False))
        return {"issues": len(issues), "via": via, "at": payload["at"]}

    # -- writes -------------------------------------------------------------

    def _replace(self, path: Path, text: str) -> None:
        temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
        temp.write_text(text, encoding="utf-8", newline="\n")
        # On Windows a replace is refused while another process (the board server, an editor, a scanner) has the
        # file open for a moment; wait that out rather than lose the edit (2026-11-23: a bulk release stopped
        # half way on WinError 5).
        deadline = time.time() + 10
        while True:
            try:
                os.replace(temp, path)
                break
            except PermissionError as error:
                if time.time() > deadline:
                    with contextlib.suppress(OSError):
                        temp.unlink()
                    raise BoardError(f"{path.name} stayed locked by another process; nothing was written") from error
                time.sleep(0.1)
        self._memo.pop(path, None)  # never trust a timestamp for our own write
        self._merged = None

    @contextlib.contextmanager
    def _write_lock(self):
        """Serialize board.json writes across sessions sharing the tree."""
        self.data.parent.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            with exclusive(self.cache_dir / "board.guard"):
                yield
        except TimeoutError as error:
            raise BoardError(str(error)) from error

    @contextlib.contextmanager
    def _edit(self):
        with self._write_lock():
            overlay = self.overlay()
            yield overlay
            self._replace(self.data, dump_overlay(overlay))

    def _decided(self, overlay: dict, ident: str) -> dict:
        if ident not in self.items():
            raise BoardError(f"no entry {ident}")
        return overlay["items"].setdefault(ident, {})

    def _claim_setting(self, key, default):
        value = self.config().get(key, default)
        if type(value) is not int or value < 1:
            raise BoardError(f"{key} must be a positive integer")
        return value

    @property
    def claim_limit(self):
        return self._claim_setting("claim_limit", 3)

    @property
    def claim_stale_seconds(self):
        return self._claim_setting("claim_stale_seconds", 86400)

    @staticmethod
    def claim_slots(overlay, worker):
        bundles = {bundle["id"] for bundle in overlay["bundles"]}
        return {("bundle", item["bundle"]) if item.get("bundle") in bundles else ("issue", ident)
                for ident, item in overlay["items"].items() if item.get("worker") == worker}

    def check_claim_limit(self, overlay, worker, previous):
        count = len(self.claim_slots(overlay, worker))
        limit = self.claim_limit
        if count > limit and count > previous:
            raise Conflict(f"{worker} may hold at most {limit} claims (a bundle counts as one)")

    def assign(self, ident: str, worker: str, release: bool = False, *, stale=None):
        """Check the current claim and change ownership under the project write lock."""
        if not isinstance(ident, str) or not ident:
            raise BoardError("Specify one issue ID")
        with self._edit() as overlay:
            decided = self._decided(overlay, ident)
            current = self.items()[ident]
            owner = decided.get("worker")
            now = datetime.now(timezone.utc)
            if stale is not None:
                expected_owner, expected_at, last_activity = stale
                claimed_at = claim_time(decided)
                if (owner != expected_owner or not claimed_at or claimed_at != expected_at):
                    raise Conflict(f"The claim on {ident} changed. Refresh and try again.")
                claimed = timestamp(claimed_at)
                last = max(claimed, timestamp(last_activity(owner)))
                if not claimed or now.timestamp() - last < self.claim_stale_seconds:
                    raise Conflict(f"The claim on {ident} is still active")
            elif owner and owner != worker:
                raise Conflict(f"{ident} is claimed by {owner}")

            # Active means someone holds the issue: a claim starts new work, and a release hands active work back.
            moves = {"new": "active"} if not release else {"active": "new"}
            if release and owner:
                decided.pop("worker")
                decided.pop("claimed_at", None)
                action = "Released stale claim" if stale is not None else "Released task"
            elif not release and not owner:
                previous = len(self.claim_slots(overlay, worker))
                decided["worker"] = worker
                self.check_claim_limit(overlay, worker, previous)
                decided["claimed_at"] = now.isoformat().replace("+00:00", "Z")
                action = "Claimed task"
            else:
                return {"item": ident, "worker": owner or "", "status": current["status"]}
            status = current["status"]
            if status in moves:
                status = moves[status]
                decided["status"], decided["status_from"] = status, current["source_status"]
                overlay.setdefault("activity", []).append({"at": utc_now(), "actor": worker[:60],
                    "text": f"{current['status']} → {status}", "item": ident})
            decided.setdefault("notes", []).append({"text": action, "at": utc_now(), "by": worker})
        return {"item": ident, "worker": "" if release else worker, "status": status}

    def set_item(self, ident: str, *, actor: str = "", **changes) -> dict:
        """Change board fields. `status=None` returns the entry to its source's status."""
        _, updated = self.edit_item(ident, actor=actor, **changes)
        if updated is None:
            raise BoardError(f"no entry {ident}")
        return updated

    def edit_item(self, ident: str, *, actor: str = "", **changes) -> tuple[dict, dict | None]:
        """Return the issue before and after the edit under the same write lock."""
        with self._write_lock():
            overlay = self.overlay()
            decided = self._decided(overlay, ident)
            current = self.items()[ident]
            if "add_tags" in changes or "remove_tags" in changes:
                tags = _normalized_tags(changes.get("tags", current["tags"]))
                tags |= _normalized_tags(changes.pop("add_tags", None))
                tags -= _normalized_tags(changes.pop("remove_tags", None))
                changes["tags"] = tags
            for key, value in changes.items():
                if key == "status":
                    value = canon_status(value)
                    if (value == "verified" and self.config().get("require_package_digest", True)
                            and not any(PACKAGE_DIGEST.search(note.get("text", ""))
                                        for note in decided.get("notes", []))):
                        raise BoardError(f"{ident}: to mark verified, first add a note with the package SHA-256 "
                                         "from the packaged build that passed")
                    if value in (None, "", "auto"):
                        decided.pop("status", None)
                        decided.pop("status_from", None)
                    elif value in STATUSES:
                        decided["status"], decided["status_from"] = value, current["source_status"]
                    else:
                        raise BoardError(f"status must be one of {', '.join(STATUSES)}")
                    after = decided.get("status", current["source_status"])
                    if actor and after != current["status"]:
                        overlay.setdefault("activity", []).append({"at": utc_now(), "actor": actor[:60],
                            "text": f"{current['status']} → {after}", "item": ident})
                elif key == "priority":
                    if value in (None, "", 0):
                        decided.pop("priority", None)
                    elif value in (1, 2, 3, 4):
                        decided["priority"] = value
                    else:
                        raise BoardError("priority must be 1 to 4")
                elif key == "bundle":
                    owner = decided.get("worker")
                    previous = len(self.claim_slots(overlay, owner)) if owner else 0
                    if value in (None, ""):
                        decided.pop("bundle", None)
                    elif any(bundle["id"] == value for bundle in overlay["bundles"]):
                        decided["bundle"] = value
                    else:
                        raise BoardError(f"no bundle {value}")
                    if owner:
                        self.check_claim_limit(overlay, owner, previous)
                elif key == "tags":
                    tags = sorted(_normalized_tags(value))
                    decided["tags"] = tags
                    if not tags:
                        decided.pop("tags")
                elif key in ("title", "body", "area", "type"):
                    entry = next((e for e in overlay["manual"] if e["id"] == ident), None)
                    if entry is None:
                        raise BoardError(f"{key} of {ident} comes from its source; change it there")
                    if key == "title" and not str(value).strip():
                        raise BoardError("a title is required")
                    if key == "type" and value not in TYPES:
                        raise BoardError(f"type must be one of {', '.join(TYPES)}")
                    entry[key], entry["updated"] = str(value).strip(), utc_now()
                else:
                    raise BoardError(f"unknown field {key}")
            if not decided:
                overlay["items"].pop(ident, None)
            self._replace(self.data, dump_overlay(overlay))
            return current, self.items().get(ident)

    def add_link(self, ident: str, url: str, title: str = "") -> dict:
        url = check_link(url)
        with self._edit() as overlay:
            links = self._decided(overlay, ident).setdefault("links", [])
            if not any(link["url"] == url for link in links):
                links.append({"title": title.strip() or url, "url": url})
        return self.item(ident)

    def remove_link(self, ident: str, index: int | str) -> dict:
        url = check_link(index) if isinstance(index, str) else None
        with self._edit() as overlay:
            decided = self._decided(overlay, ident)
            links = decided.get("links", [])
            if url is not None:
                index = next((position for position, link in enumerate(links) if link["url"] == url), -1)
            if not 0 <= index < len(links):
                raise BoardError("no such link")
            links.pop(index)
            if not links:
                decided.pop("links", None)
            if not decided:
                overlay["items"].pop(ident, None)
        return self.item(ident)

    def store_image(self, data: bytes) -> str:
        """Keep a picture under its content hash and return its file name; the same picture is stored once."""
        if not data or len(data) > MAX_IMAGE:
            raise BoardError(f"an image is 1 byte to {MAX_IMAGE // 1_000_000} MB")
        name = f"{hashlib.sha256(data).hexdigest()[:20]}.{image_kind(data)}"
        path = self.images_dir / name
        if not path.exists():
            self.images_dir.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(f"{name}.{uuid4().hex}.tmp")
            temp.write_bytes(data)
            os.replace(temp, path)
        return name

    def store_image_file(self, path) -> str:
        path = Path(path)
        if not path.is_file():
            raise BoardError(f"no image file {path}")
        return self.store_image(path.read_bytes())

    def store_attachment(self, filename: str, encoded: str) -> str:
        if (not isinstance(filename, str) or not filename.strip() or filename in (".", "..")
                or re.search(r'[/\\:\x00-\x1f\x7f]', filename) or len(filename.encode()) > 180):
            raise BoardError("invalid attachment filename")
        if SECRET_NAMES.search(filename) or re.match(
                r"^(?:id_(?:rsa|dsa|ecdsa|ed25519)|(?:api|private)[_-]?key|(?:access[_-]?)?token)(?:\.|$)",
                filename, re.I):
            raise BoardError("credential filenames are not allowed")
        if self.files_dir.is_symlink():
            raise BoardError("invalid attachment directory")
        if not isinstance(encoded, str):
            raise BoardError("base64 attachment data is required")
        data = base64.b64decode(encoded.split(",", 1)[-1], validate=True)
        if len(data) > MAX_FILE:
            raise BoardError("a file must be 25 MB or smaller")
        try:
            image_kind(data)
        except BoardError:
            pass
        else:
            return self.store_image(data)
        if len(data) > MAX_IMAGE and (mimetypes.guess_type(filename)[0] or "").startswith("image/"):
            raise BoardError("a picture must be 15 MB or smaller")
        digest = hashlib.sha256(data).hexdigest()
        with self._write_lock():
            self.files_dir.mkdir(parents=True, exist_ok=True)
            for path in sorted(self.files_dir.glob(f"{digest[:12]}*-*")):
                if (digest.startswith(path.name.split("-", 1)[0]) and not path.is_symlink()
                        and path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data):
                    return f"files/{path.name}"
            name = f"{digest}-{filename}"
            path = self.files_dir / name
            temp = path.with_name(f".{uuid4().hex}.tmp")
            try:
                temp.write_bytes(data)
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
        return f"files/{name}"

    def attachment_path(self, name: str) -> Path:
        path = self.files_dir / name
        if (not name or any(part in ('', '.', '..') for part in name.split('/'))
                or re.search(r'[\\\x00-\x1f\x7f]', name) or not path.resolve().is_relative_to(self.files_dir.resolve())
                or path.is_symlink() or not path.is_file() or self.files_dir.is_symlink()):
            raise BoardError(f"no stored file {name}")
        return path

    def validate_attachments(self, names) -> list[str]:
        if names is not None and not isinstance(names, (list, tuple)):
            raise BoardError("attachments must be a list")
        # Keep legacy image names and use a files/ prefix to distinguish generic attachment references.
        refs = list(dict.fromkeys(str(name) for name in names or ()))
        for ref in refs:
            if ref.startswith("files/"):
                self.attachment_path(ref[6:])
            else:
                self.image_path(ref)
        return refs

    def image_path(self, name: str) -> Path:
        if not IMAGE_NAME.match(name or "") or not (self.images_dir / name).is_file():
            raise BoardError(f"no stored image {name}")
        return self.images_dir / name

    def validate_images(self, names) -> list[str]:
        if names is not None and not isinstance(names, (list, tuple)):
            raise BoardError("images must be a list")
        return list(dict.fromkeys(self.image_path(str(name)).name for name in names or ()))

    @staticmethod
    def _attach_images(decided, names, by):
        if names:
            images = decided.setdefault("images", [])
            existing = {image["file"] for image in images}
            images.extend({"file": name, "at": utc_now(), "by": by.strip()[:60] or "unnamed"}
                          for name in names if name not in existing)

    def add_images(self, ident: str, names, by: str = "") -> dict:
        names = self.validate_attachments(names)
        if not names:
            raise BoardError("no attachment given")
        with self._edit() as overlay:
            self._attach_images(self._decided(overlay, ident), names, by)
        return self.item(ident)

    def remove_image(self, ident: str, index: int) -> dict:
        """Takes the picture off the entry; the file stays, since a question or another entry may show it too."""
        with self._edit() as overlay:
            decided = self._decided(overlay, ident)
            images = decided.get("images", [])
            if not 0 <= index < len(images):
                raise BoardError("no such image")
            images.pop(index)
            if not images:
                decided.pop("images", None)
            if not decided:
                overlay["items"].pop(ident, None)
        return self.item(ident)

    def add_note(self, ident: str, text: str, by: str = "", images=None) -> dict:
        names = self.validate_attachments(images)
        if not text.strip() and not names:
            raise BoardError("a note needs text or an attachment")
        with self._edit() as overlay:
            decided = self._decided(overlay, ident)
            note = {"at": utc_now(), "by": by.strip()[:60] or "unnamed", "text": text.strip()}
            if names:
                note["images"] = names
                self._attach_images(decided, names, by)
            decided.setdefault("notes", []).append(note)
        return self.item(ident)

    # -- questions to the owner ------------------------------------------------

    @staticmethod
    def _question_view(question: dict) -> dict:
        """A stored question with its state worked out: who spoke last decides whether it waits for the owner. An
        agent's note (a progress or result update, `asks: false`) does not ask again, so it leaves the state as it was
        (2026-11-24: "Working on it" put Q-14 back to waiting for the owner)."""
        view = copy.deepcopy(question)
        view.setdefault("images", [])
        replies = view.setdefault("replies", [])
        for reply in replies:
            reply.setdefault("images", [])
        owner = [reply for reply in replies if reply.get("role") == "owner"]
        view["answered_at"] = owner[-1]["at"] if owner else ""
        if view.get("closed"):
            view["state"] = "closed"
        elif [r for r in replies if r.get("asks", True)][-1:] == owner[-1:] != []:
            view["state"] = "answered"
        else:
            view["state"] = "open"
        return view

    def questions(self, state: str = "") -> list[dict]:
        found = [self._question_view(q) for q in self.overlay()["questions"]]
        return [q for q in found if not state or q["state"] == state]

    def question(self, ident: str) -> dict:
        for question in self.questions():
            if question["id"] == ident:
                return question
        raise BoardError(f"no question {ident}")

    def _question_items(self, given, text: str = "", have=()) -> list[str]:
        """Entries a question concerns: those given (comma lists allowed) plus every entry its text names."""
        known = self.items()
        wanted = list(have)
        for ident in (part.strip() for value in given for part in str(value).split(",")):
            if not ident:
                continue
            if ident not in known:
                raise BoardError(f"no entry {ident}")
            wanted.append(ident)
        # "CL-150/CL-153" in the title is about both, even if only one was passed (Q-18).
        wanted += [ident for ident in re.findall(r"\b[A-Z][A-Z0-9]{0,15}-\d+\b", text) if ident in known]
        return list(dict.fromkeys(wanted))

    def ask(self, title: str, context: str = "", items=(), links=(), options=(), by: str = "", images=()) -> dict:
        """A question for the owner, answered on the page's Questions tab."""
        if not title.strip():
            raise BoardError("a question needs a title")
        items = self._question_items(items, f"{title}\n{context}")
        links = [{"url": check_link(link.get("url", "")), "title": (link.get("title") or "").strip()[:200]}
                 for link in links]
        options = [option.strip()[:300] for option in options if option.strip()]
        images = self.validate_attachments(images)
        with self._edit() as overlay:
            used = [int(q["id"][2:]) for q in overlay["questions"] if re.fullmatch(r"Q-\d+", q["id"])]
            ident = f"Q-{max(used, default=0) + 1}"
            overlay["questions"].append({"id": ident, "title": title.strip(), "context": context.strip(),
                                         "items": items, "links": links, "options": options,
                                         "asked_at": utc_now(), "asked_by": by.strip()[:60] or "agent",
                                         "replies": [], **({"images": images} if images else {})})
        return self.question(ident)

    @contextlib.contextmanager
    def _edit_question(self, ident: str):
        with self._edit() as overlay:
            for question in overlay["questions"]:
                if question["id"] == ident:
                    yield question
                    return
            raise BoardError(f"no question {ident}")

    def reply_question(self, ident: str, text: str, role: str = "agent", by: str = "", images=(),
                       asks: bool = True) -> dict:
        """The owner's reply (from the page) answers it; the asker's follow-up returns it to the owner. A note
        (`asks=False`, agents only) reports progress or the outcome without asking anything."""
        images = self.validate_attachments(images)
        if not text.strip() and not images:
            raise BoardError("a reply needs text or an attachment")
        if role not in ("owner", "agent"):
            raise BoardError("role is owner or agent")
        if not asks and role != "agent":
            raise BoardError("only an agent's reply can be a note")
        with self._edit_question(ident) as question:
            question.setdefault("replies", []).append(
                {"at": utc_now(), "role": role, "by": by.strip()[:60] or role, "text": text.strip()[:20000],
                 **({"images": images} if images else {}), **({} if asks else {"asks": False})})
            if asks:
                question.pop("closed", None)
        return self.question(ident)

    def attach_question(self, ident: str, add=(), remove=()) -> dict:
        """Attach entries to an asked question, or take them off."""
        gone = {part.strip() for value in remove for part in str(value).split(",") if part.strip()}
        with self._edit_question(ident) as stored:
            items = self._question_items(add, have=stored["items"])
            stored["items"] = [item for item in items if item not in gone]
        return self.question(ident)

    def close_question(self, ident: str, closed: bool = True) -> dict:
        with self._edit_question(ident) as question:
            if closed:
                question["closed"] = utc_now()
            else:
                question.pop("closed", None)
        return self.question(ident)

    # -- numbering own entries across worktrees ---------------------------------------------

    def _git(self, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(["git", "-C", str(self.root), *args], input=stdin, capture_output=True, timeout=60,
                                  check=False)
        except (OSError, subprocess.SubprocessError):
            return None

    def _taken_elsewhere(self) -> int:
        """The highest CL number in the other worktrees' boards and on every local branch.

        Each worktree numbers its own entries, and all of them merge into one board.json (2026-11-23: two
        worktrees both added CL-230), so a new number must be free in every one of them.
        """
        try:
            relative = self.data.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return 0
        texts = []
        listed = self._git("worktree", "list", "--porcelain")
        if listed and listed.returncode == 0:
            for line in listed.stdout.decode("utf-8", "replace").splitlines():
                if line.startswith("worktree "):
                    path = Path(line[len("worktree "):]) / relative
                    with contextlib.suppress(OSError):
                        if path.resolve() != self.data.resolve():
                            texts.append(path.read_text(encoding="utf-8", errors="replace"))
        refs = self._git("for-each-ref", "--format=%(refname)", "refs/heads")
        if refs and refs.returncode == 0:
            wanted = "".join(f"{ref}:{relative}\n" for ref in refs.stdout.decode("utf-8", "replace").split())
            blobs = self._git("cat-file", "--batch", stdin=wanted.encode("utf-8"))
            if blobs and blobs.returncode == 0:
                texts.append(blobs.stdout.decode("utf-8", "replace"))
        return max((int(n) for text in texts for n in re.findall(rf'"{self.prefix}-(\d+)"', text)), default=0)

    def _allocate_number(self, local_max: int) -> int:
        """The next own-entry number, one counter for every worktree of the repository (in its common git dir)."""
        common = self._git("rev-parse", "--path-format=absolute", "--git-common-dir")
        top = self._git("rev-parse", "--show-toplevel") if common and common.returncode == 0 else None
        if top and top.returncode == 0 and Path(top.stdout.decode("utf-8").strip()).resolve() == self.root:
            folder = Path(common.stdout.decode("utf-8", "replace").strip())
        else:
            # Independent projects may live inside another checkout. Their IDs stay with their data.
            state = self.data.parent / "issue-board-ids.json"
            last = json.loads(state.read_text(encoding="utf-8"))["last"] if state.exists() else 0
            number = max(local_max, last) + 1
            self._replace(state, json.dumps({"last": number}) + "\n")
            return number
        state = folder / "issue-board-ids.json"
        with exclusive(folder / "issue-board-ids.guard"):
            try:
                last = int(json.loads(state.read_text(encoding="utf-8")).get("last", 0))
            except (OSError, ValueError, AttributeError):
                last = 0
            number = max(local_max, last, self._taken_elsewhere()) + 1
            self._replace(state, json.dumps({"last": number}) + "\n")
            return number

    def add_manual(self, title: str, body: str = "", kind: str = "task", area: str = "", **fields) -> dict:
        if not title.strip():
            raise BoardError("a title is required")
        if kind not in TYPES:
            raise BoardError(f"type must be one of {', '.join(TYPES)}")
        with self._edit() as overlay:
            ids = [e["id"] for e in overlay["manual"]] + list(overlay["items"])
            pattern = re.compile(rf"{self.prefix}-(\d+)")
            used = [int(m[1]) for ident in ids if (m := pattern.fullmatch(ident))]
            ident = f"{self.prefix}-{self._allocate_number(max(used, default=0))}"
            entry = {"id": ident, "title": title.strip(), "body": body.strip(), "type": kind,
                     "area": area.strip(), "created": utc_now(), "updated": utc_now()}
            if str(fields.get("by") or "").strip():
                entry["author"] = str(fields["by"]).strip()[:60]  # who filed it, so agents' filing can be limited
            overlay["manual"].append(entry)
            if fields.get("priority") not in (None, "", 1, 2, 3, 4):
                raise BoardError("priority must be 1 to 4")
            if fields.get("bundle") and fields["bundle"] not in {b["id"] for b in overlay["bundles"]}:
                raise BoardError(f"no bundle {fields['bundle']}")
            decided = {k: fields[k] for k in ("priority", "bundle") if fields.get(k)}
            self._attach_images(decided, self.validate_attachments(fields.get("images")), fields.get("by", ""))
            if decided:
                overlay["items"][ident] = decided
        return self.item(ident)

    def delete_item(self, ident: str) -> None:
        """Only own entries and leftovers of vanished source entries can be deleted."""
        with self._edit() as overlay:
            source = self.item(ident)["source"]
            if source not in ("manual", "gone"):
                raise BoardError(f"{ident} comes from its source and cannot be deleted here")
            overlay["manual"] = [e for e in overlay["manual"] if e["id"] != ident]
            overlay["items"].pop(ident, None)

    def add_bundle(self, title: str, description: str = "", ident: str = "") -> dict:
        if not title.strip():
            raise BoardError("a bundle needs a title")
        with self._edit() as overlay:
            taken = {bundle["id"] for bundle in overlay["bundles"]}
            base = slug(ident or title) or f"bundle-{digest(title)[:6]}"
            ident, count = base, 2
            while ident in taken:
                ident, count = f"{base}-{count}", count + 1
            bundle = {"id": ident, "title": title.strip(), "description": description.strip(), "links": [],
                      "created": utc_now()}
            overlay["bundles"].append(bundle)
        return bundle

    def set_bundle(self, ident: str, title=None, description=None, add_link=None, remove_link=None) -> dict:
        with self._edit() as overlay:
            bundle = next((b for b in overlay["bundles"] if b["id"] == ident), None)
            if bundle is None:
                raise BoardError(f"no bundle {ident}")
            if title is not None:
                if not title.strip():
                    raise BoardError("a bundle needs a title")
                bundle["title"] = title.strip()
            if description is not None:
                bundle["description"] = description.strip()
            if add_link:
                url = check_link(add_link["url"])
                bundle.setdefault("links", []).append({"title": add_link.get("title", "").strip() or url, "url": url})
            if remove_link is not None:
                if not 0 <= remove_link < len(bundle.get("links", [])):
                    raise BoardError("no such link")
                bundle["links"].pop(remove_link)
        return bundle

    def delete_bundle(self, ident: str) -> None:
        with self._edit() as overlay:
            if not any(bundle["id"] == ident for bundle in overlay["bundles"]):
                raise BoardError(f"no bundle {ident}")
            owners = {item["worker"] for item in overlay["items"].values()
                      if item.get("bundle") == ident and item.get("worker")}
            previous = {owner: len(self.claim_slots(overlay, owner)) for owner in owners}
            overlay["bundles"] = [bundle for bundle in overlay["bundles"] if bundle["id"] != ident]
            for owner, count in previous.items():
                self.check_claim_limit(overlay, owner, count)
            for key in [k for k, decided in overlay["items"].items() if decided.get("bundle") == ident]:
                overlay["items"][key].pop("bundle")
                if not overlay["items"][key]:
                    overlay["items"].pop(key)


def _normalized_tags(tags) -> set[str]:
    return {str(tag).strip()[:40] for tag in tags or [] if str(tag).strip()}


def check_link(url: str) -> str:
    """Accept http(s) URLs and repository-relative paths; nothing a browser would execute."""
    url = url.strip()
    if re.match(r"^https?://\S+$", url):
        return url
    if url and not re.match(r"^[a-zA-Z][\w+.-]*:", url) and not url.startswith(("/", "\\")) and ".." not in url.split("/"):
        return url.replace("\\", "/")
    raise BoardError("a link is an http(s) URL or a path inside the repository")


def dump_overlay(overlay: dict) -> str:
    """board.json with one bundle, entry or own item per line, so edits merge line by line."""
    def line(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    bundles = ",\n".join(line(bundle) for bundle in overlay["bundles"])
    items = ",\n".join(f"{json.dumps(key)}: {line(overlay['items'][key])}" for key in sorted(overlay["items"]))
    manual = ",\n".join(line(entry) for entry in overlay["manual"])
    questions = ",\n".join(line(entry) for entry in overlay.get("questions", []))
    extras = "".join(',\n' + json.dumps(key) + ': ' + line(value)
                     for key, value in overlay.items() if key not in ("schema", "bundles", "items", "manual", "questions"))
    return ('{\n"schema": 1,\n"bundles": [\n' + bundles + '\n],\n"items": {\n' + items
            + '\n},\n"manual": [\n' + manual + '\n],\n"questions": [\n' + questions + '\n]' + extras + '\n}\n')
