"""Transfer the editable board and its attachments to a checkout."""
import base64
import json
import re
import tempfile
from pathlib import Path, PureWindowsPath

from .boardlib import BoardError, dump_overlay
from .import_board import attachment_files, collections, compare_and_import, read_snapshot

UPLOAD_TEMP = re.compile(r"(?:.*\.)?[0-9a-f]{32}\.tmp")


def snapshot(board, team, *, activity=False):
    with board._write_lock():
        data = read_snapshot(board.data)[1] if board.data.exists() else {"schema": 1}
        result = {"board": data, "attachments": {}}
        for name in ("images", "files"):
            result["attachments"][name] = {
                relative: base64.b64encode(path.read_bytes()).decode("ascii")
                for relative, path in sorted(attachment_files(board.data.parent / name).items())
                if not UPLOAD_TEMP.fullmatch(path.name)
            }
        if activity:
            result["activity"] = team.activity(full=True)
        return result


def write_checkout(board, exported, *, activity=False):
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        source = folder / "board.json"
        data = {"items": {}, "manual": [], "questions": [], "bundles": [], **exported["board"]}
        if type(data.get("schema")) is not int or data["schema"] != 1:
            raise BoardError("Expected a schema-1 export")
        collections(data)
        source.write_text(dump_overlay(data), encoding="utf-8", newline="\n")
        for name in ("images", "files"):
            for relative, encoded in exported["attachments"][name].items():
                parts = relative.split("/")
                if any(part in ("", ".", "..") or "\\" in part or ":" in part
                       or PureWindowsPath(part).is_reserved() for part in parts):
                    raise BoardError(f"Invalid exported attachment name: {relative}")
                target = folder.joinpath(name, *parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(base64.b64decode(encoded, validate=True))
        history = json.dumps(exported["activity"], ensure_ascii=False, indent=2) + "\n" if activity else None
        with board._write_lock():
            report = compare_and_import(board, source, False, True)
            if history is not None:
                target = board.data.with_name("activity.json")
                if not target.is_file() or target.read_text(encoding="utf-8") != history:
                    board._replace(target, history)
        return report
