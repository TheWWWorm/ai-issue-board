"""Manage a project issue board."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
from pathlib import Path

from .boardlib import Board, BoardError, STATUSES, LEGACY_STATUSES, QUESTION_STATES, ADDRESSED, TYPES
from .export_board import write_checkout
from .import_board import import_board
from .server import serve
from .staging import stage
from .client import RemoteBoard, request_json, team_args, run_team

def row_text(item: dict) -> str:
    priority = f"P{item['priority']}" if item["priority"] else "--"
    return f"{item['id']:<12} {item['status']:<8} {priority:<3} {(item['bundle'] or '-'):<18.18} {item['title'][:96]}"


def attachment_text(name: str, images_dir: Path | None) -> str:
    if name.startswith("files/"):
        return f"file: {images_dir.parent / name if images_dir else name}"
    return f"image: {images_dir / name if images_dir else name}"


def question_text(question: dict, full: bool = False, images_dir: Path | None = None) -> str:
    """Pictures print as full paths, so an agent can open the owner's screenshot."""
    head = f"{question['id']:<6} {question['state']:<9} {question['title']}"
    lines = [head]
    if question["items"]:
        lines.append("  entries: " + ", ".join(question["items"]))
    if full:
        if question["context"]:
            lines += ["", question["context"], ""]
        for link in question["links"]:
            lines.append(f"  link: {link['url']}")
        for option in question["options"]:
            lines.append(f"  option: {option}")
        lines += [f"  {attachment_text(name, images_dir)}" for name in question.get("images", [])]
    for reply in question["replies"] if full else [r for r in question["replies"] if r["role"] == "owner"][-1:]:
        kind = reply["role"] if reply.get("asks", True) else f"{reply['role']} note"
        lines.append(f"  {reply['at']} {kind}: {reply['text']}")
        lines += [f"    {attachment_text(name, images_dir)}" for name in reply.get("images", [])]
    return "\n".join(lines)


def main(argv=None, board: Board | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    # @FILE reads arguments from FILE, one per line: how remote workers keep long commands without shell quoting.
    parser = argparse.ArgumentParser(prog="board.py", description=__doc__.split("\n\n")[0], fromfile_prefix_chars="@")
    parser.add_argument("--project", type=Path, default=Path.cwd(), help="project containing the task data")
    parser.add_argument("--url", dest="server_url", help="project server URL for list, show, note, set and export")
    sub = parser.add_subparsers(dest="command", required=True)

    cmd = sub.add_parser("serve", help="open the web board on this machine")
    cmd.add_argument("--workspace", type=Path, help="workspace directory for projects and shared messages")
    cmd.add_argument("--with-project", action="append", type=Path, default=[], help="register another existing project directory")
    cmd.add_argument("--port", type=int, default=8791)
    cmd.add_argument("--host", default="127.0.0.1", help="address to listen on; 0.0.0.0 shares it on the network; use --access-file for private projects")
    cmd.add_argument("--access-file", type=Path, help="JSON file with named credentials and project grants")
    cmd.add_argument("--token-file", type=Path, help="file holding the shared access token for network clients")
    cmd.add_argument("--allow-network", action="append", default=[], metavar="CIDR",
                     help="let devices on this network in without the token, for example 192.168.0.0/24 (repeatable)")
    cmd.add_argument("--sync-minutes", type=float, default=10, help="GitHub and Markdown checkout refresh interval; a project's own GitHub interval takes precedence; 0 turns it off")
    cmd.add_argument("--no-sync", action="store_true", help="skip GitHub and Markdown checkout refresh at start")

    sub.add_parser("sync", help="refresh GitHub issues now")
    sub.add_parser("sync-records", help="refresh Markdown from the configured GitHub checkout")
    sub.add_parser("stats", help="counts by source and status")

    cmd = sub.add_parser("import", help="import a schema-1 board.json and its attachment folders")
    cmd.add_argument("source", type=Path, help="path to the source board.json")
    cmd.add_argument("--dry-run", action="store_true", help="report differences without writing")
    cmd.add_argument("--replace", action="store_true", help="replace a different destination board.json")

    cmd = sub.add_parser("list", help="list entries")
    cmd.add_argument("--status", choices=STATUSES + tuple(LEGACY_STATUSES))
    cmd.add_argument("--open", action="store_true", help="everything not closed")
    cmd.add_argument("--source", help="github, record, manual, or a record prefix such as AUD")
    cmd.add_argument("--bundle")
    cmd.add_argument("--area")
    cmd.add_argument("--priority", type=int, choices=(1, 2, 3, 4))
    cmd.add_argument("--search", help="words that must all appear in the id, title or area")
    cmd.add_argument("--author", help="who filed the entry: worker handle or GitHub login")
    cmd.add_argument("--limit", type=int, default=60)
    cmd.add_argument("--json", action="store_true")

    cmd = sub.add_parser("show", help="one entry with its text, links, notes and similar entries")
    cmd.add_argument("id")
    cmd.add_argument("--json", action="store_true")

    cmd = sub.add_parser("set", help="change status, priority, bundle or tags")
    cmd.add_argument("id", nargs="+")
    cmd.add_argument("--status", choices=STATUSES + ("auto",) + tuple(LEGACY_STATUSES),
                     help="fixed: in source with a passing regression; tested: passed in an editor or development run; "
                          "verified: passed on a packaged build (needs a note with the package SHA-256); "
                          "auto follows the source again")
    cmd.add_argument("--priority", type=int, choices=(0, 1, 2, 3, 4), help="0 clears it")
    cmd.add_argument("--bundle", help="bundle id; an empty string removes the entry from its bundle")
    cmd.add_argument("--tags", help="comma-separated; replaces the entry's tags")

    cmd = sub.add_parser("link", help="attach a URL or repository path to an entry")
    cmd.add_argument("id")
    cmd.add_argument("url")
    cmd.add_argument("--title", default="")

    cmd = sub.add_parser("note", help="add a dated note to an entry")
    cmd.add_argument("id")
    cmd.add_argument("text", nargs="?", default="")
    cmd.add_argument("--image", action="append", default=[], metavar="FILE")
    cmd.add_argument("--by", default=os.environ.get("BOARD_AUTHOR", "agent"))

    cmd = sub.add_parser("add", help="add an entry of the board's own")
    cmd.add_argument("title")
    cmd.add_argument("--body", default="")
    cmd.add_argument("--type", default="task", choices=TYPES)
    cmd.add_argument("--area", default="")
    cmd.add_argument("--priority", type=int, choices=(1, 2, 3, 4))
    cmd.add_argument("--bundle")
    cmd.add_argument("--image", action="append", default=[],
                     help="the report's screenshot or picture, kept with the entry (repeatable)")

    cmd = sub.add_parser("similar", help="entries with a similar title, candidates for one bundle")
    cmd.add_argument("id")

    cmd = sub.add_parser("bundle", help="list, add, edit or delete bundles")
    cmd.add_argument("action", choices=("list", "add", "edit", "delete"))
    cmd.add_argument("name", nargs="?", help="title for add, bundle id for edit and delete")
    cmd.add_argument("--id", default="", help="id for a new bundle (default: from the title)")
    cmd.add_argument("--title")
    cmd.add_argument("--description")
    cmd.add_argument("--link", help="URL or repository path to attach")
    cmd.add_argument("--link-title", default="")

    cmd = sub.add_parser("image", help="attach screenshots or other pictures to an entry (kept in issue_board/images)")
    cmd.add_argument("id")
    cmd.add_argument("file", nargs="+", help="PNG, JPEG, GIF or WebP file")
    cmd.add_argument("--by", default=os.environ.get("BOARD_AUTHOR", "agent"))

    cmd = sub.add_parser("ask", help="put a question to the owner on the page's Questions tab")
    cmd.add_argument("title")
    cmd.add_argument("--context", default="", help="what the owner needs to decide; Markdown links and code work")
    cmd.add_argument("--item", action="append", default=[],
                     help="board entries the question concerns (repeatable or comma list; IDs named in the text "
                          "are attached too)")
    cmd.add_argument("--link", action="append", default=[], help="URL or repository path (repeatable)")
    cmd.add_argument("--option", action="append", default=[], help="a suggested answer (repeatable)")
    cmd.add_argument("--image", action="append", default=[], help="a picture to show with the question (repeatable)")
    cmd.add_argument("--by", default=os.environ.get("BOARD_AUTHOR", "agent"))

    cmd = sub.add_parser("questions", help="questions to the owner; answered ones carry the owner's replies")
    cmd.add_argument("--state", choices=QUESTION_STATES)
    cmd.add_argument("--all", action="store_true", help="include closed questions")
    cmd.add_argument("--json", action="store_true")

    cmd = sub.add_parser("question", help="show, reply to (a follow-up question for the owner), note on (progress "
                                          "or outcome, asks nothing), close, reopen one question, or attach/detach "
                                          "entries")
    cmd.add_argument("action", choices=("show", "reply", "note", "close", "reopen", "attach", "detach"))
    cmd.add_argument("id")
    cmd.add_argument("text", nargs="*", default=[], help="the reply, or the entries to attach or detach")
    cmd.add_argument("--image", action="append", default=[], help="a picture to add to the reply (repeatable)")
    cmd.add_argument("--by", default=os.environ.get("BOARD_AUTHOR", "agent"))

    init = sub.add_parser("init", help="create project-specific board configuration")
    init.add_argument("--name", required=True)
    init.add_argument("--prefix", default="TASK")
    staging = sub.add_parser("stage", help="copy board data into an independent rehearsal project")
    staging.add_argument("destination", type=Path)
    export = sub.add_parser("export", help="copy the server board and attachments into --project")
    export.add_argument("--activity", action="store_true", help="also write the full project activity feed")
    team_args(sub)
    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            if not args.server_url:
                raise BoardError("Export requires --url for the source project server")
            remote = RemoteBoard(args.server_url)
            path = "/api/export?activity=true" if args.activity else "/api/export"
            exported = request_json(remote, "GET", path)
            print(json.dumps(write_checkout(board or Board(root=args.project), exported, activity=args.activity), indent=2))
            return 0
        if args.server_url:
            if args.command not in ("list", "show", "note", "set"):
                raise BoardError("--url supports list, show, note, set and export")
            return run(RemoteBoard(args.server_url), args)
        board = board or Board(root=args.project)
        return run(board, args)
    except (BoardError, OSError, ValueError) as error:
        print(f"board: {error}", file=sys.stderr)
        return 1


def run(board: Board | RemoteBoard, args) -> int:
    if args.command == "import":
        print(json.dumps(import_board(board, args.source, dry_run=args.dry_run, replace=args.replace), indent=2))
        return 0
    if args.command == "stage":
        print(stage(board, args.destination))
        return 0
    if args.command == "init":
        if not args.name.strip() or not re.fullmatch(r"[A-Z][A-Z0-9]{0,15}", args.prefix) or args.prefix in ("GH", "Q"):
            raise BoardError("Give a name and an uppercase ID prefix distinct from GH and Q")
        board.config_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with board.config_path.open("x", encoding="utf-8") as file:
                json.dump({"name": args.name.strip(), "prefix": args.prefix, "records": []}, file, indent=2)
                file.write("\n")
        except FileExistsError as error:
            raise BoardError(f"Project already configured at {board.config_path}") from error
        print(board.config_path)
        return 0
    if args.command == "team":
        return run_team(args)
    if args.command == "serve":
        token = args.token_file.read_text(encoding="utf-8").strip() if args.token_file else None
        serve(board, args.port, args.sync_minutes, not args.no_sync, args.workspace, args.with_project, args.host, token, args.allow_network, args.access_file)
    elif args.command == "sync":
        result = board.sync()
        print(f"{result['issues']} GitHub issues at {result['at']} (via {result['via']})")
    elif args.command == "sync-records":
        print(board.refresh_records()["commit"])
    elif args.command == "stats":
        counts = board.stats()
        print(f"{'':<34}" + "".join(f"{status:>10}" for status in STATUSES))
        for name, row in counts.items():
            print(f"{name:<34.34}" + "".join(f"{row[status]:>10}" for status in STATUSES))
        for record in board.records()[1]:
            if record["missing"]:
                print(f"missing record: {record['path']}")
    elif args.command == "list":
        found = board.select(args.status, args.source, args.bundle, args.area, args.priority, args.search, args.open,
                             author=args.author)
        if args.json:
            print(json.dumps([board.light(item) for item in found[: args.limit]], ensure_ascii=False, indent=1))
        else:
            for item in found[: args.limit]:
                print(row_text(item))
            print(f"{min(len(found), args.limit)} of {len(found)} entries")
    elif args.command == "show":
        item = board.item(args.id)
        if not args.server_url:
            item = {**item, "similar": board.similar(args.id)}
        if args.json:
            print(json.dumps(item, ensure_ascii=False, indent=1))
        else:
            print(row_text(item))
            where = item.get("url") or (f"{item['path']}:{item['line']}" if item.get("path") else "")
            print(f"source: {item['source']} {where}  area: {item['area'] or '-'}  tags: {', '.join(item['tags']) or '-'}")
            for link in item["auto_links"] + item["links"]:
                print(f"link: {link['title']} -> {link['url']}")
            for image in item["images"]:
                print(f"{attachment_text(image['file'], board.images_dir)}  ({image['by']}, {image['at']})")
            if item["body"]:
                print("\n" + item["body"])
            if item.get("fix"):
                print(f"\nFix ({item['fix']['label']}):\n{item['fix']['body']}")
            for note in item["notes"]:
                print(f"\nnote {note['at']} {note['by']}: {note['text']}")
            for other in item["similar"]:
                print(f"similar {other['score']}: {row_text(board.item(other['id']))}")
    elif args.command == "set":
        changes = {}
        if args.status:
            changes["status"] = args.status
        if args.priority is not None:
            changes["priority"] = args.priority
        if args.bundle is not None:
            changes["bundle"] = args.bundle
        if args.tags is not None:
            changes["tags"] = args.tags.split(",")
        if not changes:
            raise BoardError("nothing to change; give --status, --priority, --bundle or --tags")
        for ident in args.id:
            print(row_text(board.set_item(ident, actor=os.environ.get("BOARD_AUTHOR", "agent"), **changes)))
    elif args.command == "link":
        board.add_link(args.id, args.url, args.title)
        print(f"linked {args.id} -> {args.url}")
    elif args.command == "image":
        names = [board.store_image_file(path) for path in args.file]
        board.add_images(args.id, names, args.by)
        for name in names:
            print(f"attached to {args.id}: {board.image_path(name)}")
    elif args.command == "note":
        board.add_note(args.id, args.text, args.by, [board.store_image_file(file) for file in args.image])
        print(f"noted on {args.id}")
    elif args.command == "add":
        images = [board.store_image_file(path) for path in args.image]  # all readable before the entry exists
        item = board.add_manual(args.title, args.body, args.type, args.area, priority=args.priority, bundle=args.bundle,
                                images=images, by=os.environ.get("BOARD_AUTHOR", "agent"))
        print(row_text(item))
        for image in item["images"]:
            print(f"{attachment_text(image['file'], board.images_dir)}")
    elif args.command == "ask":
        images = [board.store_image_file(path) for path in args.image]
        question = board.ask(args.title, args.context, args.item, [{"url": url} for url in args.link], args.option,
                             args.by, images)
        print(f"asked {question['id']}: {question['title']}")
    elif args.command == "questions":
        found = board.questions(args.state or "")
        if not args.state and not args.all:
            found = [q for q in found if q["state"] != "closed"]
        if args.json:
            print(json.dumps(found, ensure_ascii=False, indent=1))
        else:
            for question in found:
                print(question_text(question, images_dir=board.images_dir))
            print(f"{len(found)} questions")
    elif args.command == "question":
        if args.action == "show":
            question = board.question(args.id)
        elif args.action == "reply":
            images = [board.store_image_file(path) for path in args.image]
            question = board.reply_question(args.id, " ".join(args.text), "agent", args.by, images)
            # Say it plainly: a reply is a request to the owner, unlike a note (Q-14 got "Working on it" as a reply).
            print(f"{args.id} waits for the owner again. Progress or an outcome goes in `question note`, which asks "
                  "nothing.")
        elif args.action == "note":
            images = [board.store_image_file(path) for path in args.image]
            question = board.reply_question(args.id, " ".join(args.text), "agent", args.by, images, asks=False)
        elif args.action == "attach":
            question = board.attach_question(args.id, args.text)
        elif args.action == "detach":
            question = board.attach_question(args.id, remove=args.text)
        else:
            question = board.close_question(args.id, args.action == "close")
        print(question_text(question, full=True, images_dir=board.images_dir))
    elif args.command == "similar":
        for other in board.similar(args.id):
            print(f"{other['score']:.2f}  {row_text(board.item(other['id']))}")
    elif args.command == "bundle":
        if args.action == "list":
            items = board.items().values()
            for bundle in board.overlay()["bundles"]:
                members = [item for item in items if item["bundle"] == bundle["id"]]
                done = sum(item["status"] in ADDRESSED for item in members)
                print(f"{bundle['id']:<24} {done}/{len(members)} addressed  {bundle['title']}")
        elif not args.name:
            raise BoardError("name the bundle")
        elif args.action == "add":
            bundle = board.add_bundle(args.title or args.name, args.description or "", args.id)
            if args.link:
                board.set_bundle(bundle["id"], add_link={"url": args.link, "title": args.link_title})
            print(f"bundle {bundle['id']}: {bundle['title']}")
        elif args.action == "edit":
            link = {"url": args.link, "title": args.link_title} if args.link else None
            bundle = board.set_bundle(args.name, args.title, args.description, add_link=link)
            print(f"bundle {bundle['id']}: {bundle['title']}")
        else:
            board.delete_bundle(args.name)
            print(f"deleted bundle {args.name}; its entries are unbundled")
    return 0


if __name__ == "__main__":
    sys.exit(main())
