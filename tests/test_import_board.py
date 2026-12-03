import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from issue_lab.boardlib import Board
from issue_lab.cli import main


class ImportBoardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        legacy = root / "legacy"
        self.source = legacy / "tools" / "issue_board" / "board.json"
        self.source.parent.mkdir(parents=True)
        self.board = Board(root / "imported")
        config = {
            "prefix": "CL",
            "github": {"parse_game_titles": False},
            "records": [{"prefix": "AUD", "label": "Audit", "path": "audit.md", "shapes": ["numbered"]}],
        }
        (self.source.parent / "sources.json").write_text(json.dumps(config), encoding="utf-8")
        self.before = Board(legacy)
        for board in (self.before, self.board):
            board.config_path.parent.mkdir(parents=True, exist_ok=True)
            board.config_path.write_text(json.dumps(config), encoding="utf-8")
            (board.root / "audit.md").write_text("# Audit\n\n1. A recorded finding\n", encoding="utf-8")
        self.image = self.before.store_image(b"\x89PNG\r\n\x1a\nlegacy picture")
        file = self.source.parent / "files" / "result.txt"
        file.parent.mkdir()
        file.write_bytes(b"legacy result")
        self.at = "2024-01-02T03:04:05Z"
        self.link = {"url": "audit.md", "title": "Audit"}
        self.snapshot = {
            "schema": 1,
            "items": {
                "CL-548": {"status": "verified", "status_from": "new", "priority": 2, "bundle": "audit",
                           "tags": ["packaged"], "links": [self.link], "files": [{"file": file.name}],
                           "images": [{"file": self.image, "at": self.at, "by": "agent"}],
                           "notes": [{"at": self.at, "by": "packaged_checks", "text": "Passed",
                                      "images": [self.image]}]},
                "GH-196": {"status": "fixed", "status_from": "closed"},
                "AUD-1": {"status": "tested", "status_from": "new"},
                "FIX-53": {"tags": ["historic"]},
            },
            "manual": [{"id": "CL-548", "title": "Check package", "created": self.at, "updated": self.at}],
            "bundles": [{"id": "audit", "title": "Audit", "description": "Review", "links": [self.link]}],
            "questions": [{"id": "Q-39", "title": "Accept?", "asked_at": self.at, "asked_by": "agent",
                           "items": ["CL-548", "GH-196"], "options": ["yes"], "links": [self.link],
                           "images": [self.image], "closed": self.at, "replies": [
                               {"role": "owner", "by": "owner", "at": self.at, "text": "Yes"},
                               {"role": "agent", "by": "agent", "at": self.at, "text": "Done",
                                "asks": False, "images": [self.image]},
                           ]}],
            "activity": [{"at": self.at, "actor": "agent", "text": "Imported history", "item": "CL-548"}],
        }
        self.write_source()

    def write_source(self):
        self.source.write_text(json.dumps(self.snapshot), encoding="utf-8")

    def cli(self, *args, board=None, status=0):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(args, board=board or self.board), status, err.getvalue())
        return out.getvalue(), err.getvalue()

    def run_import(self, *args, status=0):
        return self.cli("import", str(self.source), *args, status=status)

    def test_import_preserves_snapshot_and_stats(self):
        preview = json.loads(self.run_import("--dry-run")[0])
        self.assertEqual(preview["collections"]["items"]["added"], 4)
        self.assertEqual(preview["attachments"]["files"]["added"], 1)
        self.assertEqual(list(self.board.data.parent.iterdir()), [self.board.config_path])
        self.assertFalse(self.board.cache_dir.exists())

        for board in (self.before, self.board):
            board.cache_dir.mkdir(parents=True)
            issue = {
                "number": 196, "state": "closed", "url": "https://example.test/issues/196",
                "title": "Closed source issue", "created": self.at, "updated": self.at, "closed": self.at,
                "author": "owner", "comments": 0, "state_reason": "completed", "labels": [], "body": "",
                "thread": [],
            }
            (board.cache_dir / "github.json").write_text(json.dumps({"issues": [issue]}), encoding="utf-8")
        self.run_import()
        self.assertEqual(json.loads(self.board.data.read_text(encoding="utf-8")), self.snapshot)
        self.assertEqual(self.cli("stats", board=self.before), self.cli("stats"))
        self.assertEqual(self.board.item("CL-548"), self.before.item("CL-548"))
        self.assertEqual(self.board.item("CL-548")["files"], [{"file": "result.txt"}])
        self.assertEqual(self.board.item("GH-196")["status"], "fixed")
        self.assertEqual(self.board.question("Q-39"), self.before.question("Q-39"))
        self.assertEqual(self.board.question("Q-39")["options"], ["yes"])
        self.assertEqual(self.board.question("Q-39")["state"], "closed")
        self.assertEqual(self.board.image_path(self.image).read_bytes(), self.before.image_path(self.image).read_bytes())
        self.assertEqual((self.board.data.parent / "files" / "result.txt").read_bytes(), b"legacy result")
        rev = self.board.rev()
        repeat = json.loads(self.run_import()[0])
        self.assertFalse(repeat["board_changed"])
        self.assertEqual(repeat["attachments"]["images"]["added"], 0)
        self.assertEqual(self.board.rev(), rev)
        self.assertEqual(self.board.add_manual("Next task")["id"], "CL-549")
        self.assertEqual(self.board.ask("Next question")["id"], "Q-40")

    def test_reimport_reports_changes_and_protects_existing_data(self):
        self.run_import()
        self.snapshot["manual"][0]["title"] = "Updated task"
        self.write_source()
        preview = json.loads(self.run_import("--dry-run")[0])
        self.assertEqual(preview["collections"]["manual"]["changed"], 1)
        self.assertIn("--replace", self.run_import(status=1)[1])
        self.assertEqual(self.board.item("CL-548")["title"], "Check package")

        source_file = self.source.parent / "files" / "result.txt"
        source_file.write_bytes(b"changed result")
        preview = json.loads(self.run_import("--dry-run")[0])
        self.assertEqual(preview["attachment_conflicts"], ["files/result.txt"])
        self.assertIn("Attachment conflicts", self.run_import("--replace", status=1)[1])
        self.assertEqual(self.board.item("CL-548")["title"], "Check package")

        shutil.copyfile(self.board.data.parent / "files" / "result.txt", source_file)
        self.run_import("--replace")
        self.assertEqual(self.board.item("CL-548")["title"], "Updated task")
