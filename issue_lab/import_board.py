"""Import a schema-1 snapshot without replaying its edits."""
from __future__ import annotations

import filecmp
import json
import os
import shutil
import tempfile

from .boardlib import BoardError


def read_snapshot(path):
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except ValueError as error:
        raise BoardError(f"{path}: invalid JSON") from error
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1:
        raise BoardError(f"{path}: expected a schema-1 board")
    return text, data


def collections(data):
    items = data.get("items", {})
    if not isinstance(items, dict) or any(not isinstance(value, dict) for value in items.values()):
        raise BoardError("Board items must be decisions keyed by entry ID")
    result = {"items": items}
    for name in ("manual", "questions", "bundles"):
        rows = data.get(name, [])
        if not isinstance(rows, list):
            raise BoardError(f"Board {name} must be a list")
        indexed = {}
        for row in rows:
            ident = row.get("id") if isinstance(row, dict) else None
            if not isinstance(ident, str) or not ident or ident in indexed:
                raise BoardError(f"Board {name} contains a missing or duplicate ID: {ident!r}")
            indexed[ident] = row
        result[name] = indexed
    return result


def attachment_files(folder):
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise BoardError(f"Expected an attachment directory at {folder}")
    found = {}
    if folder.exists():
        for path in folder.iterdir():
            if path.is_symlink():
                raise BoardError(f"Unexpected attachment symlink: {path}")
            if path.is_dir():
                found.update({path.name + "/" + name: file for name, file in attachment_files(path).items()})
            elif path.is_file():
                found[path.name] = path
            else:
                raise BoardError(f"Expected a regular attachment file at {path}")
    return found


def differences(source, target, equal):
    common = source.keys() & target.keys()
    return {
        "source": len(source),
        "destination": len(target),
        "added": len(source.keys() - target.keys()),
        "changed": sum(not equal(source[key], target[key]) for key in common),
        "destination_only": len(target.keys() - source.keys()),
    }


def import_board(board, source, *, dry_run=False, replace=False):
    if dry_run:
        return compare_and_import(board, source, dry_run, replace)
    with board._write_lock():
        return compare_and_import(board, source, dry_run, replace)


def compare_and_import(board, source, dry_run, replace):
    text, incoming = read_snapshot(source)
    current = read_snapshot(board.data)[1] if board.data.exists() else {}
    source_rows, target_rows = collections(incoming), collections(current)
    report = {
        "board_changed": incoming != current,
        "collections": {
            name: differences(rows, target_rows[name], lambda a, b: a == b)
            for name, rows in source_rows.items()
        },
        "metadata": differences(
            {key: value for key, value in incoming.items() if key not in source_rows},
            {key: value for key, value in current.items() if key not in target_rows},
            lambda a, b: a == b,
        ),
        "attachments": {},
        "attachment_conflicts": [],
    }
    additions = {}
    # Force byte comparisons, including on files with identical stat information.
    filecmp.clear_cache()
    for name in ("images", "files"):
        source_files = attachment_files(source.parent / name)
        target_files = attachment_files(board.data.parent / name)
        stats = differences(source_files, target_files, lambda a, b: filecmp.cmp(a, b, shallow=False))
        report["attachments"][name] = stats
        for relative, path in source_files.items():
            dest = board.data.parent / name / relative
            if relative in target_files:
                if not filecmp.cmp(path, target_files[relative], shallow=False):
                    report["attachment_conflicts"].append(f"{name}/{relative}")
            elif dest.exists() or any(parent.is_file() for parent in dest.parents if parent != board.data.parent):
                report["attachment_conflicts"].append(f"{name}/{relative}")
            else:
                additions[dest] = path
    report["attachment_conflicts"].sort()

    if dry_run:
        return report
    if report["attachment_conflicts"]:
        raise BoardError("Attachment conflicts: " + ", ".join(report["attachment_conflicts"]))
    if current and report["board_changed"] and not replace:
        raise BoardError("Destination board differs. Review --dry-run before using --replace.")

    if additions:
        # Stage before publishing anything. A failed publish can leave complete,
        # unreferenced files that a retry will recognize by content.
        with tempfile.TemporaryDirectory(dir=board.data.parent, prefix=".board-import-") as temp:
            for index, path in enumerate(additions.values()):
                shutil.copyfile(path, os.path.join(temp, str(index)))
            for index, dest in enumerate(additions):
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.link(os.path.join(temp, str(index)), dest)
    if report["board_changed"]:
        board._replace(board.data, text)
    return report
