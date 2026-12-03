"""Create an isolated board for a migration rehearsal."""
import contextlib
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .boardlib import BoardError, IMAGE_NAME


def stage(board, destination):
    destination = Path(destination).resolve()
    if destination.exists() or destination.is_relative_to(board.root):
        raise BoardError("Choose a new directory outside the source project")
    if not board.data.is_file() and not board.config_path.is_file():
        raise BoardError("No board configuration or task file in the source project")
    config = board.config()
    paths = [board.data, board.config_path, board.cache_dir / "github.json",
             board.data.parent / "issue-board-ids.json"]
    paths.extend(board.root / name for name in (config.get("changelog"), config.get("test_catalog")) if name)
    if config.get("record_checkout"):
        paths.append(board.record_cache)
    else:
        paths.extend(board.root / entry["path"] for entry in config.get("records", []))
    paths.extend(path for path in board.images_dir.glob("*") if IMAGE_NAME.fullmatch(path.name))
    rev = board.rev()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".issue-lab-stage-") as temp:
        staged = Path(temp) / "project"
        staged.mkdir()
        for path in paths:
            if not path.resolve().is_relative_to(board.root):
                raise BoardError(f"Source outside project: {path.name}")
            if path.is_file():
                target = staged / path.relative_to(board.root)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        db_path = board.data.parent / "team.sqlite3"
        if db_path.is_file():
            if not db_path.resolve().is_relative_to(board.root):
                raise BoardError("Team database outside project")
            with contextlib.closing(sqlite3.connect(db_path.as_uri()+"?mode=ro", uri=True)) as source, \
                 contextlib.closing(sqlite3.connect(staged / db_path.relative_to(board.root))) as target:
                source.backup(target)
        if rev != board.rev():
            raise BoardError("The source board changed while copying. Run stage again.")
        staged.rename(destination)
    return destination
