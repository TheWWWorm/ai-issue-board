#!/usr/bin/env python3
"""Regression checks for the shared issue board and its classic workflows.

The board joins GitHub issues, findings parsed from Markdown records and its own
entries. These checks pin the properties people and agents rely on: every record
shape is read, a sync never discards what was decided on the board, a status set
by hand follows the source once the source changes, bundles group entries, the
tracked file stays one entry per line, and the local server refuses requests
from other sites and files outside the repository. No network is used.
"""
import base64
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from issue_lab import boardlib
from issue_lab.cli import main
from issue_lab.server import make_server

# A 1x1 PNG.
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360f8cfc0000003010100c9fe92ef0000000049454e44ae426082")

AUDIT = """# Audit

## Saves

### Fixed P1 Loading an unreadable save can restart the campaign

*Fixed.* See [Quick Load](Source/Load.cpp#L10-L20).

### P2 A failed overwrite can destroy the save

Body two.

### Original media indexing result

Not a finding.

## Co-op

### P3 Guests see a stale clock

```
### P1 A heading inside a code fence
```
"""
FIXES = """# Fixes

## Fixed

| Audit finding | Cause | Change |
| --- | --- | --- |
| P2 A failed overwrite can destroy the save | `Move` deletes first \\| then moves | atomic replace |
| A rat on top of a fir | the trace hit the crown | a floor rule |

## Checks run

| Check | Result |
| --- | --- |
| the suite | passed |
"""
GAMEPLAY = """# Gameplay audit

## Combat (owner: EIUnitAI.cpp)

1. No action lock. G unit.gd:1856 stops orders.
2. DONE (tools/tests/test_x.py). XP split. G counts
   revivable members.

## AI (owner: EIUnitAIChoose.cpp)

1. Flee threshold. Differs.
"""
PLAYTEST = """# Playtest

## Fixed

| Report | Cause | Fix |
| --- | --- | --- |
| Hovered people show naked | the armour list | the built lists |

## Still open

- Orcs without weapons: not found yet;
  a view of the case is needed.
- "E: Loot" on a standing woman: not reproduced.
- **Dark board.** The tone differs.
"""
CONFIG = {"prefix": "CL", "require_package_digest": True,
    "github": {"parse_game_titles": True, "repo": "example/game", "title_suffixes": ["Проклятые земли"]},
    "changelog": "CHANGELOG.md",
    "test_catalog": "catalog.json",
    "records": [
        {"path": "audit-2026-11-10.md", "prefix": "AUD", "label": "Audit", "shapes": ["priority-headings"]},
        {"path": "fixes.md", "prefix": "FIX", "label": "Fixes", "shapes": ["tables"], "sections": "^Fixed",
         "resolves": "AUD"},
        {"path": "gameplay.md", "prefix": "GPA", "label": "Gameplay", "shapes": ["numbered"]},
        {"path": "playtest.md", "prefix": "WPT", "label": "Playtest", "shapes": ["tables", "bullets"],
         "bullet_sections": "still open"},
        {"path": "absent.md", "prefix": "NOPE", "label": "Not written yet", "shapes": ["tables"]},
    ],
}


def issue(number, title, state="open", body=""):
    return {"number": number, "title": title, "state": state, "state_reason": "", "labels": [],
            "created": "2026-11-01T00:00:00Z", "updated": f"2026-11-{number:02d}T00:00:00Z", "closed": "",
            "url": f"https://github.com/example/game/issues/{number}", "author": "reporter", "body": body,
            "comments": 0, "thread": []}


class BoardCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        for name, text in (("audit-2026-11-10.md", AUDIT), ("fixes.md", FIXES), ("gameplay.md", GAMEPLAY),
                           ("playtest.md", PLAYTEST)):
            (self.root / name).write_text(text, encoding="utf-8")
        (self.root / "CHANGELOG.md").write_text(
            "## 1.2.0 — 2026-01-01\n- Game speed [#7](https://github.com/example/game/issues/7)\n", encoding="utf-8")
        (self.root / "catalog.json").write_text(
            json.dumps({"tests": [{"id": "commands/clock", "issues": [7]}]}), encoding="utf-8")
        (self.root / "sources.json").write_text(json.dumps(CONFIG, ensure_ascii=False), encoding="utf-8")
        self.issues = [
            issue(7, "BUG - GAMEPLAY - Скорость игры - Проклятые земли - CursedLands-1.2.0-windows-x86_64"),
            issue(8, "Скорость игры 2 - Проклятые земли"),
            issue(9, "FEATURE REQUEST - UI: Dark theme - CursedLands-1.1.0-linux", state="closed"),
            issue(10, "BUG: Crash on load"),
        ]
        self.board = self.open_board()
        self.board.sync()

    def open_board(self):
        return boardlib.Board(root=self.root, data=self.root / "board.json", cache_dir=self.root / ".dev" / "board",
                              config=self.root / "sources.json", fetch=lambda repo: (list(self.issues), "test"))

    def by_title(self, title):
        found = [item for item in self.board.items().values() if item["title"] == title]
        self.assertEqual(len(found), 1, title)
        return found[0]


class RecordShapes(BoardCase):
    @unittest.skipUnless(shutil.which("git"), "Git is needed for the checkout")
    def test_private_record_checkout_refresh_matches_local_records(self):
        names = {r["path"] for r in CONFIG["records"]} | {CONFIG["changelog"], CONFIG["test_catalog"]}
        local, _ = self.board.records()
        issue = self.board.item("GH-7")
        self.assertEqual((issue["status"], issue["releases"]), ("fixed", ["1.2.0"]))
        stale = self.by_title("Guests see a stale clock")["id"]
        self.board.add_note(stale, "Imported decision")
        remote = self.root / "upstream"
        remote.mkdir()

        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                            *args], cwd=remote, stderr=subprocess.PIPE).decode().strip()

        git("init", "--initial-branch=main")
        for name in names:
            if (self.root / name).is_file():
                (self.root / name).rename(remote / name)
        git("add", ".")
        git("commit", "-m", "Original records")
        commit = git("rev-parse", "HEAD")
        (self.board.config_path).write_text(json.dumps({
            **CONFIG, "record_checkout": {"repo": "example/private"},
        }), encoding="utf-8")

        run = subprocess.run

        def local_remote(args, **kwargs):
            return run([remote.as_uri() if arg == "https://github.com/example/private.git" else arg
                        for arg in args], **kwargs)

        with mock.patch("issue_lab.record_checkout.subprocess.run", side_effect=local_remote):
            self.assertEqual(self.board.refresh_records(), {"commit": commit})
            self.assertEqual(self.board.records()[0], local)
            # The changelog and test catalog come from the same checkout, so a hosted copy keeps their statuses.
            self.assertFalse((self.root / "CHANGELOG.md").exists())
            self.assertEqual(self.board.item("GH-7"), issue)
            self.assertEqual(self.board.item(stale)["notes"][0]["text"], "Imported decision")

            (remote / "audit-2026-11-10.md").write_text(
                AUDIT.replace("Guests see a stale clock", "Guest clock dials go stale"), encoding="utf-8")
            (remote / "fixes.md").unlink()
            git("add", "-A")
            git("commit", "-m", "Rename finding and remove fix record")
            self.assertNotEqual(self.board.refresh_records()["commit"], commit)
            self.assertEqual(self.board.item(stale)["source"], "gone")
            self.assertNotEqual(self.by_title("Guest clock dials go stale")["id"], stale)
            self.assertEqual(self.by_title("A failed overwrite can destroy the save")["status"], "new")
            self.assertNotIn("fixes.md", self.board.record_snapshot(self.board.config())["files"])

            remote.rename(self.root / "offline")
            with self.assertRaisesRegex(boardlib.BoardError, "refresh failed"):
                self.board.refresh_records()
            self.assertEqual(self.by_title("Guest clock dials go stale")["source"], "record")
            self.assertEqual(self.open_board().item(stale)["source"], "gone")

    def test_source_settings_validate_edits_and_reparse_unchanged_files(self):
        settings = self.board.record_settings()
        records, version = settings["records"], settings["version"]
        audit = records[0]

        def save(records):
            return self.board.save_records(records, version, lambda root, path: False)

        with self.assertRaisesRegex(boardlib.BoardError, "repository-relative"):
            save([{**audit, "path": "../outside.md"}])
        with self.assertRaisesRegex(boardlib.BoardError, "Invalid pattern"):
            save([{**audit, "sections": "["}])
        save([{**audit, "label": "Updated audit"}, *records[1:]])
        self.assertEqual(self.by_title("Guests see a stale clock")["record_label"], "Updated audit")
        self.assertEqual(self.board.config()["github"], CONFIG["github"])
        with self.assertRaisesRegex(boardlib.BoardError, "source list changed"):
            save([])

    def test_priority_headings_become_findings(self):
        fixed = self.by_title("Loading an unreadable save can restart the campaign")
        self.assertEqual((fixed["status"], fixed["priority"], fixed["area"]), ("fixed", 1, "Saves"))
        self.assertTrue(fixed["id"].startswith("AUD-"))
        self.assertEqual(fixed["created"], "2026-11-10T00:00:00Z")  # dated by the record's file name
        stale = self.by_title("Guests see a stale clock")
        self.assertEqual((stale["status"], stale["priority"], stale["area"]), ("new", 3, "Co-op"))
        titles = {item["title"] for item in self.board.items().values()}
        self.assertNotIn("A heading inside a code fence", titles)
        self.assertNotIn("Original media indexing result", titles)

    def test_fix_record_resolves_the_finding_it_answers(self):
        finding = self.by_title("A failed overwrite can destroy the save")
        self.assertEqual(finding["record"], "AUD")
        self.assertEqual(finding["status"], "fixed")  # the audit heading is not marked Fixed
        self.assertIn("deletes first | then moves", finding["fix"]["body"])  # an escaped pipe stays in its cell
        self.assertEqual([link["title"] for link in finding["auto_links"]], ["Audit", "Fixes"])
        outside = self.by_title("A rat on top of a fir")
        self.assertEqual((outside["record"], outside["status"]), ("FIX", "fixed"))
        self.assertNotIn("the suite", {item["title"] for item in self.board.items().values()})  # other sections

    def test_numbered_and_bulleted_records(self):
        items = self.board.items()
        self.assertEqual((items["GPA-combat-1"]["title"], items["GPA-combat-1"]["status"]), ("No action lock", "new"))
        self.assertEqual((items["GPA-combat-2"]["title"], items["GPA-combat-2"]["status"]), ("XP split", "fixed"))
        self.assertIn("revivable members", items["GPA-combat-2"]["body"])  # continuation line
        self.assertEqual(items["GPA-ai-1"]["area"], "AI")
        self.assertEqual(self.by_title("Hovered people show naked")["status"], "fixed")
        self.assertEqual(self.by_title("Orcs without weapons")["status"], "new")
        self.assertIn("a view of the case", self.by_title("Orcs without weapons")["body"])
        self.assertEqual(self.by_title('"E: Loot" on a standing woman')["status"], "new")
        self.assertEqual(self.by_title("Dark board")["status"], "new")

    def test_missing_record_is_reported_not_fatal(self):
        summary = {row["prefix"]: row for row in self.board.snapshot()["meta"]["records"]}
        self.assertTrue(summary["NOPE"]["missing"])
        self.assertFalse(summary["AUD"]["missing"])
        self.assertEqual(summary["FIX"]["count"], 1)  # the merged row is not counted twice


class GitHubIssues(BoardCase):
    def test_titles_and_status(self):
        items = self.board.items()
        speed = items["GH-7"]
        self.assertEqual((speed["title"], speed["type"], speed["area"], speed["build"]),
                         ("Скорость игры", "bug", "Gameplay", "1.2.0-windows-x86_64"))
        self.assertEqual(speed["status"], "fixed")  # open on GitHub, but the changelog lists a fix
        self.assertEqual([link["title"] for link in speed["auto_links"]],
                         ["GitHub #7", "Changelog 1.2.0", "Regression test commands/clock"])
        self.assertEqual((items["GH-8"]["title"], items["GH-8"]["status"]), ("Скорость игры 2", "new"))
        self.assertEqual((items["GH-9"]["title"], items["GH-9"]["type"], items["GH-9"]["area"], items["GH-9"]["status"]),
                         ("Dark theme", "feature", "UI", "closed"))
        self.assertEqual((items["GH-10"]["title"], items["GH-10"]["type"]), ("Crash on load", "bug"))

    def test_similar_titles_are_offered_for_one_bundle(self):
        self.assertEqual(self.board.similar("GH-7")[0]["id"], "GH-8")
        self.assertEqual(self.board.similar("GH-10"), [])

    def test_project_settings_keep_the_token_on_the_host(self):
        token = "github_pat_" + "a" * 30
        seen = []
        self.board.fetch = lambda repo, token="": seen.append((repo, token)) or (list(self.issues), "token")
        settings = self.board.save_github("example/other", 30, token)
        self.assertEqual(settings, {"repo": "example/other", "sync_minutes": 30, "token_set": True})
        config = json.loads(self.board.config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["github"], {**CONFIG["github"], "repo": "example/other", "sync_minutes": 30})
        self.assertNotIn(token, self.board.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("GH-7", self.board.items())  # cached issues of the previous repository are not shown
        self.assertEqual(self.board.github_minutes(10), 30)
        self.board.sync()
        self.assertEqual(seen, [("example/other", token)])
        self.assertIn("GH-7", self.board.items())
        if sys.platform != "win32":
            self.assertEqual(self.board.github_token_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.board.save_github("example/other")["token_set"], True)  # an omitted token is kept
        self.assertEqual(self.board.github_minutes(10), 10)
        for bad in (("not a repo",), ("example/other", -1), ("example/other", True), ("example/other", None, "short"),
                    ("example/other", None, "has spaces in the token text")):
            with self.assertRaises(boardlib.BoardError):
                self.board.save_github(*bad)
        self.assertEqual(self.board.save_github("", None, None, True), {"repo": "", "sync_minutes": None, "token_set": False})
        self.assertEqual(json.loads(self.board.config_path.read_text(encoding="utf-8"))["github"],
                         {"parse_game_titles": True, "title_suffixes": ["Проклятые земли"]})

    def test_a_token_reads_comment_text_without_writing_to_github(self):
        requests = []

        def reply(request, timeout):
            requests.append(request)
            pages = {
                "/repos/example/game/issues?": [{**issue(5, "Crash"), "html_url": "https://github.com/example/game/issues/5",
                                                 "user": {"login": "reporter"}, "created_at": "", "updated_at": "",
                                                 "closed_at": None, "comments": 1},
                                                {"number": 6, "title": "A pull request", "pull_request": {}}],
                "/repos/example/game/issues/comments?": [{"issue_url": "https://api.github.com/repos/example/game/issues/5",
                                                          "user": {"login": "dev"}, "created_at": "2026-11-02T00:00:00Z",
                                                          "body": "Fixed in 1.3"}],
            }
            body = next(value for key, value in pages.items() if key in request.full_url)
            return contextlib.closing(io.BytesIO(json.dumps(body).encode()))

        with mock.patch("issue_lab.boardlib.shutil.which", return_value="gh"), \
                mock.patch("issue_lab.boardlib.subprocess.run") as run, \
                mock.patch("issue_lab.boardlib.urllib.request.urlopen", side_effect=reply):
            issues, via = boardlib.fetch_github("example/game", "ghp_" + "b" * 36)
        run.assert_not_called()
        self.assertEqual(via, "token")
        self.assertEqual([i["number"] for i in issues], [5])
        self.assertEqual(issues[0]["thread"], [{"author": "dev", "at": "2026-11-02T00:00:00Z", "body": "Fixed in 1.3"}])
        self.assertEqual({r.get_method() for r in requests}, {"GET"})
        self.assertEqual({r.get_header("Authorization") for r in requests}, {"Bearer ghp_" + "b" * 36})


class Decisions(BoardCase):
    def test_a_sync_keeps_what_was_decided(self):
        bundle = self.board.add_bundle("Game speed", "Repeat reports")
        self.board.set_item("GH-8", status="active", priority=2, bundle=bundle["id"], tags=["speed", " "])
        self.board.add_note("GH-8", "Reproduced in the foothills", by="tester")
        self.board.add_link("GH-8", "docs/speed.md", "Notes")
        self.issues.append(issue(11, "A new report"))
        self.board.sync()
        fresh = self.open_board()  # another process reading the same files
        item = fresh.item("GH-8")
        self.assertEqual((item["status"], item["priority"], item["bundle"], item["tags"]),
                         ("active", 2, "game-speed", ["speed"]))
        self.assertTrue(item["overridden"])
        self.assertEqual(item["notes"][0]["text"], "Reproduced in the foothills")
        self.assertEqual(item["links"], [{"title": "Notes", "url": "docs/speed.md"}])
        self.assertIn("GH-11", fresh.items())

    def test_a_status_set_here_follows_the_source_once_it_changes(self):
        self.board.set_item("GH-8", status="active")
        self.issues[1] = issue(8, "Скорость игры 2 - Проклятые земли", state="closed")
        self.board.sync()
        item = self.board.item("GH-8")
        self.assertEqual((item["status"], item["overridden"]), ("closed", False))

        finding = self.by_title("Guests see a stale clock")
        self.board.set_item(finding["id"], status="active")
        self.board.assign(finding["id"], "agent")
        self.assertEqual(self.board.item(finding["id"])["status"], "active")
        (self.root / "audit-2026-11-10.md").write_text(
            AUDIT.replace("### P3 Guests see", "### Fixed P3 Guests see"), encoding="utf-8")
        self.assertEqual(self.board.item(finding["id"])["status"], "fixed")  # same entry, now fixed at the source
        self.assertEqual(self.board.assign(finding["id"], "agent", release=True)["status"], "fixed")
        self.assertEqual(self.board.item(finding["id"])["status"], "fixed")

        self.board.set_item("GH-10", status="resolved")
        self.board.set_item("GH-10", status="auto")
        self.assertEqual(self.board.item("GH-10")["status"], "new")
        self.assertNotIn("GH-10", json.loads((self.root / "board.json").read_text(encoding="utf-8"))["items"])

    def test_fixed_tested_and_verified_are_separate_steps(self):
        # "resolved" used to mean all three; a fix in source is not yet a passing game or package.
        self.assertEqual(boardlib.STATUSES, ("new", "active", "fixed", "tested", "verified", "closed"))
        self.board.set_item("GH-8", status="fixed")
        self.board.set_item("GH-8", status="tested")
        self.assertEqual(self.board.item("GH-8")["status"], "tested")
        with self.assertRaisesRegex(boardlib.BoardError, "SHA-256"):
            self.board.set_item("GH-8", status="verified")  # no packaged check is recorded
        self.assertEqual(self.board.item("GH-8")["status"], "tested")
        self.board.add_note("GH-8", "Passed CursedLands.Clock on package 0123456789abcdef0123456789abcdef"
                                    "0123456789abcdef0123456789ABCDEF, source 7400eb023")
        self.board.set_item("GH-8", status="verified")
        self.assertEqual(self.board.item("GH-8")["status"], "verified")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["list", "--status", "verified"], board=self.board), 0)
        self.assertIn("GH-8", out.getvalue())

    def test_a_board_written_with_resolved_reads_as_fixed(self):
        finding = self.by_title("Guests see a stale clock")
        path = self.root / "board.json"
        data = {"schema": 1, "bundles": [], "items": {}, "manual": [], "questions": []}
        data["items"][finding["id"]] = {"status": "resolved", "status_from": "new"}
        data["items"]["GH-7"] = {"status": "active", "status_from": "resolved"}  # held against the old source name
        path.write_text(json.dumps(data), encoding="utf-8")
        fresh = self.open_board()
        self.assertEqual(fresh.item(finding["id"])["status"], "fixed")
        self.assertEqual((fresh.item("GH-7")["status"], fresh.item("GH-7")["overridden"]), ("active", True))
        self.assertEqual([item["id"] for item in fresh.select(status="resolved")],
                         [item["id"] for item in fresh.select(status="fixed")])
        fresh.set_item("GH-10", status="resolved")  # the old word still works and stores the new one
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["items"]["GH-10"]["status"], "fixed")
        self.assertNotIn('"resolved"', path.read_text(encoding="utf-8"))

    def test_a_retitled_finding_keeps_its_decisions_visible(self):
        finding = self.by_title("Guests see a stale clock")
        self.board.add_note(finding["id"], "Seen on the guest dial")
        (self.root / "audit-2026-11-10.md").write_text(
            AUDIT.replace("Guests see a stale clock", "Guest clock dials go stale"), encoding="utf-8")
        gone = self.board.item(finding["id"])
        self.assertEqual((gone["source"], gone["notes"][0]["text"]), ("gone", "Seen on the guest dial"))
        self.assertEqual(self.by_title("Guest clock dials go stale")["notes"], [])
        self.board.delete_item(finding["id"])
        self.assertNotIn(finding["id"], self.board.items())

    def test_bundles_and_own_entries(self):
        bundle = self.board.add_bundle("Game speed")
        self.assertEqual(self.board.add_bundle("Game speed")["id"], "game-speed-2")
        self.assertTrue(self.board.add_bundle("Скорость")["id"].startswith("bundle-"))  # no Latin letters to slug
        self.board.set_item("GH-7", bundle=bundle["id"])
        self.board.set_item("GH-8", bundle=bundle["id"])
        self.board.set_bundle(bundle["id"], description="Ticks", add_link={"url": "https://example.org/x"})
        own = self.board.add_manual("Check the tick rate", "From a playtest", "bug", "Gameplay", priority=1,
                                    bundle=bundle["id"])
        self.assertEqual((own["id"], own["status"], own["priority"], own["bundle"]), ("CL-1", "new", 1, "game-speed"))
        self.board.set_item("CL-1", title="Check the tick rate twice", status="closed")
        self.assertEqual(self.board.item("CL-1")["title"], "Check the tick rate twice")
        self.assertEqual(len(self.board.select(bundle="game-speed")), 3)
        self.assertEqual(sorted(item["id"] for item in self.board.select(bundle="game-speed", open_only=True)),
                         ["GH-7", "GH-8"])
        self.board.delete_bundle(bundle["id"])
        self.assertIsNone(self.board.item("GH-7")["bundle"])
        self.board.delete_item("CL-1")
        self.assertNotIn("CL-1", self.board.items())

    def test_refusals_leave_no_trace(self):
        before = (self.root / "board.json").read_text(encoding="utf-8") if (self.root / "board.json").exists() else ""
        refused = (
            lambda: self.board.set_item("GH-8", status="active", priority=9),  # second field is wrong
            lambda: self.board.set_item("GH-8", status="done"),
            lambda: self.board.set_item("GH-8", bundle="missing"),
            lambda: self.board.set_item("GH-8", title="Renamed here"),  # titles belong to the source
            lambda: self.board.set_item("GH-404", status="active"),
            lambda: self.board.add_link("GH-8", "javascript:alert(1)"),
            lambda: self.board.add_link("GH-8", "../outside.md"),
            lambda: self.board.add_link("GH-8", "/etc/passwd"),
            lambda: self.board.add_note("GH-8", "  "),
            lambda: self.board.delete_item("GH-8"),
            lambda: self.board.add_manual(""),
        )
        for attempt in refused:
            with self.assertRaises(boardlib.BoardError):
                attempt()
        self.assertEqual(self.board.item("GH-8")["status"], "new")
        after = (self.root / "board.json").read_text(encoding="utf-8") if (self.root / "board.json").exists() else ""
        self.assertEqual(json.loads(after or "{}").get("items", {}), json.loads(before or "{}").get("items", {}))

    def test_board_file_holds_one_entry_per_line(self):
        bundle = self.board.add_bundle("Game speed")
        self.board.set_item("GH-7", bundle=bundle["id"])
        self.board.set_item("GH-8", bundle=bundle["id"], status="active")
        self.board.add_manual("Own entry")
        lines = (self.root / "board.json").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum(line.startswith('"GH-') for line in lines), 2)
        self.assertEqual(sum(line.startswith('{"') and '"CL-1"' in line for line in lines), 1)
        data = json.loads("\n".join(lines))
        self.assertEqual(sorted(data), ["bundles", "items", "manual", "questions", "schema"])
        self.assertFalse((self.root / ".dev" / "board" / "board.lock").exists())

    def test_a_save_waits_while_another_process_holds_the_board_file(self):
        real, refusals = boardlib.os.replace, []

        def refuse_twice(source, target):
            if len(refusals) < 2:
                refusals.append(target)
                raise PermissionError(5, "Access is denied")
            return real(source, target)

        with mock.patch.object(boardlib.os, "replace", side_effect=refuse_twice):
            self.board.set_item("GH-7", status="active")
        self.assertEqual(len(refusals), 2)
        self.assertEqual(self.open_board().item("GH-7")["status"], "active")
        self.assertFalse((self.root / "board.json.tmp").exists())

    def test_a_save_that_stays_locked_fails_cleanly(self):
        before = (self.root / "board.json").read_bytes() if (self.root / "board.json").exists() else None
        clock = iter(range(0, 10_000, 5))
        with mock.patch.object(boardlib.os, "replace", side_effect=PermissionError(5, "Access is denied")), \
                mock.patch.object(boardlib.time, "time", side_effect=lambda: next(clock)), \
                mock.patch.object(boardlib.time, "sleep"):
            with self.assertRaises(boardlib.BoardError):
                self.board.set_item("GH-7", status="active")
        after = (self.root / "board.json").read_bytes() if (self.root / "board.json").exists() else None
        self.assertEqual(after, before)
        self.assertFalse((self.root / "board.json.tmp").exists())
        self.assertFalse((self.root / ".dev" / "board" / "board.lock").exists())

    def run_board(self, *command):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = main(list(command), self.board)
        return code, output.getvalue()

    def test_command_line(self):
        self.assertEqual(self.run_board("set", "GH-8", "GH-10", "--status", "active", "--priority", "2")[0], 0)
        self.assertEqual([self.board.item(key)["status"] for key in ("GH-8", "GH-10")], ["active", "active"])
        self.assertEqual(self.run_board("bundle", "add", "Crashes", "--link", "docs/crash.md")[0], 0)
        self.assertEqual(self.run_board("set", "GH-10", "--bundle", "crashes")[0], 0)
        self.assertEqual(self.run_board("note", "GH-10", "Stack captured")[0], 0)
        self.assertEqual(self.board.item("GH-10")["bundle"], "crashes")
        code, output = self.run_board("link", "GH-10", "javascript:alert(1)")
        self.assertEqual(code, 1)
        self.assertIn("a link is an http(s) URL or a path inside the repository", output)
        code, output = self.run_board("show", "GH-10")
        self.assertIn("Stack captured", output)
        self.assertIn("crashes", output)
        code, output = self.run_board("list", "--open", "--source", "github")
        self.assertIn("GH-8", output)
        self.assertNotIn("GH-9", output)  # closed
        for command in (["stats"], ["similar", "GH-7"], ["bundle", "list"], ["list", "--json"]):
            self.assertEqual(self.run_board(*command)[0], 0, command)

    def test_questions_wait_for_the_owner_until_they_reply(self):
        code, output = self.run_board("ask", "Keep the 10 m light?", "--context", "The original uses **10 m**.",
                                      "--item", "GH-8", "--link", "docs/crash.md", "--option", "Keep it")
        self.assertEqual((code, output.strip()), (0, "asked Q-1: Keep the 10 m light?"))
        self.assertEqual(self.run_board("ask", "About nothing", "--item", "GH-404")[0], 1)  # entries must exist
        self.assertEqual(self.run_board("ask", "Bad link", "--link", "javascript:alert(1)")[0], 1)
        self.assertEqual([q["id"] for q in self.board.questions()], ["Q-1"])
        question = self.board.question("Q-1")
        self.assertEqual((question["state"], question["items"], question["options"]), ("open", ["GH-8"], ["Keep it"]))
        # A reply from the page answers it and records when.
        answered = self.board.reply_question("Q-1", "Keep original 10 m", "owner")
        self.assertEqual(answered["state"], "answered")
        self.assertEqual(answered["answered_at"], answered["replies"][0]["at"])
        code, output = self.run_board("questions", "--state", "answered")
        self.assertIn("owner: Keep original 10 m", output)
        # A follow-up from the asker puts it back to the owner; closing hides it from the default list.
        self.assertEqual(self.run_board("question", "reply", "Q-1", "Night too?")[0], 0)
        self.assertEqual(self.board.question("Q-1")["state"], "open")
        self.assertEqual(self.run_board("question", "close", "Q-1")[0], 0)
        self.assertEqual(self.board.question("Q-1")["state"], "closed")
        self.assertIn("0 questions", self.run_board("questions")[1])
        self.assertIn("Q-1", self.run_board("questions", "--all")[1])
        self.assertEqual(self.run_board("question", "reopen", "Q-1")[0], 0)
        self.assertEqual(self.run_board("question", "reply", "Q-9", "x")[0], 1)
        self.assertEqual(self.board.question("Q-1")["state"], "open")
        lines = (self.root / "board.json").read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum(line.startswith('{"') and '"Q-1"' in line for line in lines), 1)

    def test_a_question_concerns_several_entries(self):
        # Q-18 named CL-150/CL-153 in its title but carried only the one passed with --item.
        self.assertEqual(self.run_board("ask", "GH-7/GH-8: keep both?", "--item", "GH-7")[0], 0)
        self.assertEqual(self.board.question("Q-1")["items"], ["GH-7", "GH-8"])
        self.assertEqual(self.run_board("ask", "Two at once", "--item", "GH-8,GH-7")[0], 0)
        self.assertEqual(self.board.question("Q-2")["items"], ["GH-8", "GH-7"])
        self.assertEqual(self.run_board("ask", "Unknown GH-404 is only text")[0], 0)
        self.assertEqual(self.board.question("Q-3")["items"], [])
        # Entries can be attached and taken off after asking, without duplicates.
        self.assertEqual(self.run_board("question", "attach", "Q-3", "GH-8", "GH-7,GH-8")[0], 0)
        self.assertEqual(self.board.question("Q-3")["items"], ["GH-8", "GH-7"])
        self.assertEqual(self.run_board("question", "attach", "Q-3", "GH-404")[0], 1)
        self.assertEqual(self.run_board("question", "detach", "Q-3", "GH-8")[0], 0)
        self.assertEqual(self.board.question("Q-3")["items"], ["GH-7"])
        code, output = self.run_board("question", "show", "Q-1")
        self.assertIn("entries: GH-7, GH-8", output)
        # A multi-word reply still reads as one reply.
        self.run_board("question", "reply", "Q-1", "one", "two?")
        self.assertEqual(self.board.question("Q-1")["replies"][-1]["text"], "one two?")

    def test_only_questions_wait_for_the_owner(self):
        # 2026-11-24: "Working on it under CL-189" was a reply, so Q-14 went back to waiting for the owner.
        self.board.ask("Which overlay?", items=["GH-7"])
        self.board.reply_question("Q-1", "creature hover tooltip", "owner")
        self.assertEqual(self.run_board("question", "note", "Q-1", "Working on it under GH-7.")[0], 0)
        question = self.board.question("Q-1")
        self.assertEqual((question["state"], question["replies"][-1]["asks"]), ("answered", False))
        self.assertIn("agent note: Working on it", self.run_board("question", "show", "Q-1")[1])
        # A note on a question nobody answered yet leaves it waiting.
        self.board.ask("Second?")
        self.assertEqual(self.board.reply_question("Q-2", "Looking", asks=False)["state"], "open")
        # A real follow-up asks again, question mark or not (Q-12 asks "tell me what was picked up").
        code, output = self.run_board("question", "reply", "Q-1", "Tell me where it was.")
        self.assertEqual((code, self.board.question("Q-1")["state"]), (0, "open"))
        self.assertIn("waits for the owner again", output)
        # A note does not reopen a closed question; only the agent writes notes.
        self.board.close_question("Q-2")
        self.assertEqual(self.board.reply_question("Q-2", "Done in abc", asks=False)["state"], "closed")
        with self.assertRaises(boardlib.BoardError):
            self.board.reply_question("Q-1", "x", "owner", asks=False)
        page = (boardlib.HERE / "classic.html").read_text(encoding="utf-8")
        self.assertIn("reply.asks === false ? ' · update, no answer needed'", page)

    def test_pictures_stay_with_entries_questions_and_replies(self):
        # Q-13 asked for a playtest screenshot that was never kept with CL-219; the board now keeps the picture.
        shot = self.root / "shot.png"
        shot.write_bytes(PNG)
        code, output = self.run_board("add", "Ground shine looks wrong", "--image", str(shot))
        self.assertEqual(code, 0)
        item = self.board.item("CL-1")
        self.assertEqual(len(item["images"]), 1)
        stored = self.root / "images" / item["images"][0]["file"]
        self.assertEqual(stored.read_bytes(), PNG)
        self.assertIn(f"image: {stored}", output)
        self.assertEqual(self.board.light(item)["images_count"], 1)
        self.assertNotIn("images", self.board.light(item))
        # The same picture again is stored once and attached once; other entries take it too.
        self.assertEqual(self.run_board("image", "CL-1", str(shot))[0], 0)
        self.assertEqual(len(self.board.item("CL-1")["images"]), 1)
        self.assertEqual(self.run_board("image", "GH-7", str(shot))[0], 0)
        self.assertEqual(len(list((self.root / "images").iterdir())), 1)
        self.assertIn(f"image: {stored}", self.run_board("show", "GH-7")[1])
        # Only pictures are taken, and missing files fail before anything is written.
        text = self.root / "notes.txt"
        text.write_text("not a picture", encoding="utf-8")
        self.assertEqual(self.run_board("image", "GH-8", str(text))[0], 1)
        self.assertEqual(self.run_board("add", "Lost", "--image", str(self.root / "gone.png"))[0], 1)
        self.assertNotIn("CL-2", self.board.items())
        self.assertEqual(self.board.item("GH-8")["images"], [])
        # Questions and replies carry pictures; a reply may be a picture alone.
        self.assertEqual(self.run_board("ask", "Which camp?", "--image", str(shot))[0], 0)
        self.assertEqual(self.board.question("Q-1")["images"], [stored.name])
        self.assertEqual(self.board.reply_question("Q-1", "", "owner", images=[stored.name])["state"], "answered")
        with self.assertRaises(boardlib.BoardError):
            self.board.reply_question("Q-1", "  ", "owner")
        with self.assertRaises(boardlib.BoardError):
            self.board.reply_question("Q-1", "x", "owner", images=["0123456789abcdef0123.png"])  # not stored
        listed = self.run_board("questions", "--state", "answered")[1]
        self.assertIn(f"    image: {stored}", listed)  # the agent sees where the owner's picture is
        self.assertEqual(self.board.remove_image("CL-1", 0)["images"], [])
        self.assertTrue(stored.exists())  # GH-7 and Q-1 still show it


class Stay(urllib.request.HTTPRedirectHandler):
    """Hands a redirect back to the caller instead of following it."""
    def redirect_request(self, *args):
        return None


class Server(BoardCase):
    def setUp(self):
        super().setUp()
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config.txt").write_text("secret", encoding="utf-8")
        (self.root / "credentials.txt").write_text("secret", encoding="utf-8")
        self.server = make_server(self.board, 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, headers=None):
        if headers is None:
            headers = {} if method == "GET" else {"Content-Type": "application/json"}
        data = None if method == "GET" else json.dumps(body or {}).encode("utf-8")
        request = urllib.request.Request(self.base + path, method=method, data=data, headers=headers)
        try:  # redirects are returned, never followed: the tests must not reach other hosts
            with urllib.request.build_opener(Stay).open(request, timeout=20) as reply:
                return reply.status, reply.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode("utf-8")

    def test_github_settings_never_return_the_token(self):
        token = "ghp_" + "c" * 36
        status, text = self.call("PATCH", "/api/github", {"repo": "example/game", "sync_minutes": 5, "token": token})
        self.assertEqual((status, json.loads(text)), (200, {"repo": "example/game", "sync_minutes": 5, "token_set": True}))
        for path in ("/api/github", "/api/board", "/api/sources", "/api/export"):
            self.assertNotIn(token, self.call("GET", path)[1], path)
        self.assertEqual(self.call("GET", "/file?path=.dev/board/github.credential")[0], 404)

        def fail(repo, token):
            raise urllib.error.URLError(f"refused for {token}")
        self.board.fetch = fail
        status, text = self.call("POST", "/api/sync")
        self.assertEqual(status, 400)
        self.assertNotIn(token, text)
        self.assertNotIn(token, self.call("GET", "/api/board")[1])
        self.assertEqual(self.call("PATCH", "/api/github", {"repo": "../x"})[0], 400)
        status, text = self.call("PATCH", "/api/github", {"repo": "example/game", "clear_token": True})
        self.assertEqual(json.loads(text), {"repo": "example/game", "sync_minutes": None, "token_set": False})

    def test_page_and_api(self):
        status, page = self.call("GET", "/classic")
        self.assertEqual(status, 200)
        self.assertIn("<title>AI Issue Board</title>", page)
        status, text = self.call("GET", "/api/board")
        snapshot = json.loads(text)
        self.assertEqual(status, 200)
        self.assertIn("GH-7", {item["id"] for item in snapshot["items"]})
        self.assertNotIn("body", snapshot["items"][0])  # the overview carries no report text
        status, text = self.call("PATCH", "/api/items/GH-8", {"status": "active"})
        self.assertEqual((status, json.loads(text)["status"]), (200, "active"))
        self.assertEqual(json.loads(text)["similar"][0]["id"], "GH-7")
        status, text = self.call("POST", "/api/items/GH-8/notes", {"text": "From the page", "by": "owner"})
        self.assertEqual(json.loads(text)["notes"][0]["by"], "owner")
        status, text = self.call("POST", "/api/bundles", {"title": "Game speed"})
        self.assertEqual((status, json.loads(text)["id"]), (200, "game-speed"))
        status, text = self.call("POST", "/api/items", {"title": "Own entry", "bundle": "game-speed"})
        self.assertEqual((status, json.loads(text)["id"]), (200, "CL-1"))
        self.assertEqual(self.call("PATCH", "/api/items/GH-8", {"status": "bogus"})[0], 400)
        self.assertEqual(self.call("GET", "/api/items/GH-404")[0], 400)
        self.assertEqual(self.call("GET", "/api/nothing")[0], 404)
        self.assertNotEqual(self.call("GET", "/api/rev")[1], "")

    def test_questions_are_answered_on_the_page(self):
        status, page = self.call("GET", "/classic")
        self.assertIn('data-view="questions"', page)
        self.assertIn("function questionsView()", page)
        self.board.ask("Which shape?", "Context with `code`.", ["GH-7"], options=["Third option"])
        snapshot = json.loads(self.call("GET", "/api/board")[1])
        self.assertEqual([(q["id"], q["state"]) for q in snapshot["questions"]], [("Q-1", "open")])
        status, text = self.call("POST", "/api/questions/Q-1/replies", {"text": "A third option"})
        reply = json.loads(text)
        self.assertEqual((status, reply["state"], reply["replies"][0]["role"]), (200, "answered", "owner"))
        self.assertTrue(reply["answered_at"])
        self.assertEqual(self.call("POST", "/api/questions/Q-1/replies", {"text": "  "})[0], 400)
        self.assertEqual(self.call("POST", "/api/questions/Q-1/replies", {"text": "x"},
                                   {"Content-Type": "text/plain"})[0], 403)
        self.assertEqual(json.loads(self.call("GET", "/api/questions?state=answered")[1])[0]["id"], "Q-1")
        attached = json.loads(self.call("PATCH", "/api/questions/Q-1", {"attach": ["GH-8"]})[1])
        self.assertEqual((attached["items"], attached["state"]), (["GH-7", "GH-8"], "answered"))
        self.assertEqual(json.loads(self.call("PATCH", "/api/questions/Q-1", {"detach": ["GH-7"]})[1])["items"], ["GH-8"])
        self.assertEqual(json.loads(self.call("PATCH", "/api/questions/Q-1", {"closed": True})[1])["state"], "closed")
        # Pictures: pasted or dropped on the page, uploaded as base64 JSON, then attached to a reply or an entry.
        for script in ("function attacher(", "'paste'", "'drop'", "/api/files", "images, ...", "shots(reply.images)",
                       "shots(q.images)", "base + '/images'"):
            self.assertIn(script, page)
        data = "data:image/png;base64," + base64.b64encode(PNG).decode()
        status, text = self.call("POST", "/api/images", {"data": data})
        name = json.loads(text)["file"]
        self.assertEqual((status, json.loads(text)["url"]), (200, f"/images/{name}"))
        status, text = self.call("POST", "/api/questions/Q-1/replies", {"text": "", "images": [name]})
        self.assertEqual((status, json.loads(text)["replies"][-1]["images"]), (200, [name]))
        request = urllib.request.Request(f"{self.base}/images/{name}")
        with urllib.request.urlopen(request, timeout=20) as reply:
            self.assertEqual((reply.headers["Content-Type"], reply.read()), ("image/png", PNG))
        self.assertEqual(self.call("GET", "/images/..%2Fboard.json")[0], 400)
        self.assertEqual(self.call("GET", "/images/0123456789abcdef0123.png")[0], 400)
        self.assertEqual(self.call("POST", "/api/images", {"data": base64.b64encode(b"<svg/>").decode()})[0], 400)
        self.assertEqual(self.call("POST", "/api/images", {"data": data}, {"Content-Type": "text/plain"})[0], 403)
        status, text = self.call("POST", "/api/items/GH-7/images", {"files": [name], "by": "owner"})
        self.assertEqual((status, [i["file"] for i in json.loads(text)["images"]]), (200, [name]))
        self.assertEqual(json.loads(self.call("DELETE", "/api/items/GH-7/images/0")[1])["images"], [])

    def test_file_attachments_view_download_and_deduplicate(self):
        def upload(name, content):
            return self.call("POST", "/api/files", {"name": name, "data": base64.b64encode(content).decode()})

        code, result = upload("CrashContext.runtime-xml", b"<script>fixture</script>")
        self.assertEqual(code, 200)
        result = json.loads(result)
        self.assertEqual(json.loads(upload("copy.xml", b"<script>fixture</script>")[1]), result)
        self.assertEqual(len(list(self.board.files_dir.iterdir())), 1)
        with urllib.request.urlopen(self.base + result["url"], timeout=20) as reply:
            self.assertEqual(reply.headers["Content-Type"], "text/plain; charset=utf-8")
            self.assertEqual(reply.read(), b"<script>fixture</script>")
        self.assertEqual(self.call("POST", "/api/items/GH-7/notes", {"images": [result["file"]]})[0], 200)

        code, result = upload("Demiurge dump #1.dmp", b"fixture dump")
        self.assertEqual(code, 200)
        with urllib.request.urlopen(self.base + json.loads(result)["url"], timeout=20) as reply:
            self.assertEqual(reply.headers["Content-Type"], "application/octet-stream")
            self.assertIn("attachment; filename*=UTF-8''Demiurge%20dump%20%231.dmp", reply.headers["Content-Disposition"])
            self.assertEqual(reply.read(), b"fixture dump")
        for name in (".env.local", "credentials.txt", "id_ed25519", "server.key", "api_key.txt", "../dump.dmp"):
            self.assertEqual(upload(name, b"fixture")[0], 400)
        self.assertEqual(self.call("GET", "/files/..%2Fboard.json")[0], 400)
        (self.board.files_dir / "imported.log").write_bytes(b"imported fixture")
        self.assertEqual(self.call("GET", "/files/imported.log"), (200, "imported fixture"))
        with mock.patch.object(boardlib, "MAX_FILE", 100), mock.patch.object(boardlib, "MAX_IMAGE", 8):
            self.assertEqual(upload("max.log", b"x" * 100)[0], 200)
            self.assertEqual(upload("big.log", b"x" * 101)[0], 400)
            self.assertEqual(upload("big.png", PNG[:9])[0], 400)

    def test_page_shows_times_in_the_viewers_zone(self):
        # 2026-11-24: notes printed their stored UTC time (11:xx at 13:xx in Warsaw) and dates were cut from it.
        page = self.call("GET", "/classic")[1]
        self.assertNotIn("' UTC'", page)
        self.assertEqual(page.count(".slice(0, 10)"), 1)  # only day()'s fallback for an unreadable date
        self.assertIn("${when(note.at)}", page)
        self.assertNotIn("toLocale", page)  # locale formats can print AM/PM; the board shows 13:05 24-Nov-2026
        self.assertIn("'Jan', 'Feb', 'Mar'", page)
        self.assertRegex(boardlib.utc_now(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")  # stored as UTC with its Z

    def test_page_survives_a_server_older_than_it(self):
        # 2026-11-24: a server started on 11-22 served the new page, whose entry panel read item.images, which that
        # server never sends; question entries stopped opening. The page tolerates it and asks for a restart.
        status, page = self.call("GET", "/classic")
        self.assertIn("const images = item.images || [];", page)
        self.assertNotIn("item.images.", page)
        self.assertIn("S.meta.stale_server !== false", page)  # an old server sends no flag at all
        self.assertIs(json.loads(self.call("GET", "/api/board")[1])["meta"]["stale_server"], False)
        with mock.patch.object(boardlib, "code_digest", return_value="changed on disk"):
            self.assertIs(json.loads(self.call("GET", "/api/board")[1])["meta"]["stale_server"], True)
        self.assertEqual(self.call("GET", "/api/questions/Q-7")[0], 400)

    def test_requests_from_other_sites_are_refused(self):
        json_type = {"Content-Type": "application/json"}
        self.assertEqual(self.call("GET", "/api/board", headers={"Host": "board.example"})[0], 403)
        self.assertEqual(self.call("PATCH", "/api/items/GH-8", {"status": "closed"},
                                   {**json_type, "Origin": "https://board.example"})[0], 403)
        self.assertEqual(self.call("PATCH", "/api/items/GH-8", {"status": "closed"},
                                   {"Content-Type": "text/plain"})[0], 403)  # what a cross-site form can send
        self.assertEqual(self.board.item("GH-8")["status"], "new")

    def test_file_view_stays_inside_the_repository(self):
        status, page = self.call("GET", "/file?path=audit-2026-11-10.md")
        self.assertEqual(status, 200)
        self.assertIn('id="L5"', page)
        self.assertIn("Fixed P1 Loading an unreadable save", page)
        (self.root / "board.png").write_bytes(b"\x89PNG\r\n\x1a\n")  # present, but not a text file
        outside = self.root.parent / "outside-the-board.md"
        outside.write_text("private", encoding="utf-8")
        self.addCleanup(outside.unlink)
        for path in ("../outside-the-board.md", str(outside), ".git/config.txt", "credentials.txt", "board.png"):
            self.assertEqual(self.call("GET", "/file?path=" + urllib.request.quote(path))[0], 404, path)

    def location(self, path):
        """The status and redirect target of a GET, without following it off the host."""
        try:
            with urllib.request.build_opener(Stay).open(self.base + path, timeout=20) as reply:
                return reply.status, ""
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers.get("Location", "")

    def test_evidence_the_host_lacks_opens_in_the_project_repository(self):
        self.assertEqual(self.location("/file?path=docs/validation/README%20one.md"),
                         (302, "https://github.com/example/game/blob/main/docs/validation/README%20one.md"))
        self.assertEqual(self.location("/file?path=a1b2c3d"), (302, "https://github.com/example/game/commit/a1b2c3d"))
        self.assertEqual(self.location("/file?path=deadbeefcafe"), (302, "https://github.com/example/game/blob/main/deadbeefcafe"))
        self.assertEqual(self.location("/file?path=audit-2026-11-10.md")[0], 200)  # files the host has stay local
        for path in ("../missing.md", "/etc/missing", "javascript:alert(1)"):
            self.assertEqual(self.location("/file?path=" + urllib.request.quote(path))[0], 404, path)
        config = self.board.config()
        self.board.config_path.write_text(json.dumps({**config, "record_checkout": {"repo": "example/code", "branch": "dev"}}),
                                          encoding="utf-8")
        self.assertEqual(self.location("/file?path=tools/tests/test_x.py")[1],
                         "https://github.com/example/code/blob/dev/tools/tests/test_x.py")
        self.assertEqual(json.loads(self.call("GET", "/api/board")[1])["meta"]["code_repo"], "example/code")
        self.board.config_path.write_text(json.dumps({k: v for k, v in config.items() if k != "github"}), encoding="utf-8")
        self.assertEqual(self.location("/file?path=missing.md")[0], 404)  # no repository to send it to


@unittest.skipUnless(shutil.which("git"), "needs git")
class SharedNumbering(unittest.TestCase):
    """Own entries get numbers no other worktree or local branch of the repository has used.

    2026-11-23: two worktrees each numbered from their own board.json and both
    added CL-230 (and later CL-234), which collided when the branches merged.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.main = Path(self.temp.name).resolve() / "main"
        self.main.mkdir()
        self.git(self.main, "init", "-q", "-b", "main")
        self.git(self.main, "config", "user.email", "board@example.invalid")
        self.git(self.main, "config", "user.name", "Board test")
        self.git(self.main, "config", "core.autocrlf", "false")
        (self.main / "sources.json").write_text(json.dumps({"prefix": "CL", "github": {"parse_game_titles": True, "repo": "example/game"}, "records": []}),
                                                encoding="utf-8")
        self.open_board(self.main).add_manual("First")
        self.git(self.main, "add", ".")
        self.git(self.main, "commit", "-q", "-m", "start")

    def git(self, where, *args):
        subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True)

    def open_board(self, root):
        return boardlib.Board(root=root, data=root / "board.json", cache_dir=root / ".dev" / "board",
                              config=root / "sources.json", fetch=lambda repo: ([], "test"))

    def test_a_worktree_does_not_reuse_a_number_another_worktree_took(self):
        other = self.main.parent / "other"
        self.git(self.main, "worktree", "add", "-q", "-b", "other", str(other))
        here, there = self.open_board(self.main), self.open_board(other)
        taken = [there.add_manual("On the branch")["id"], here.add_manual("On main")["id"],
                 there.add_manual("On the branch again")["id"]]
        self.assertEqual(len(set(taken)), 3, taken)
        self.assertNotIn("CL-1", taken)

    def test_a_number_on_a_local_branch_or_in_an_uncommitted_board_is_taken(self):
        other = self.main.parent / "other"
        self.git(self.main, "worktree", "add", "-q", "-b", "other", str(other))
        board = json.loads((other / "board.json").read_text(encoding="utf-8"))
        board["manual"].append(dict(board["manual"][0], id="CL-7", title="Committed on a branch"))
        (other / "board.json").write_text(json.dumps(board), encoding="utf-8")
        self.git(other, "commit", "-q", "-am", "branch entry")
        self.git(self.main, "worktree", "remove", "--force", str(other))
        self.assertEqual(self.open_board(self.main).add_manual("After the branch")["id"], "CL-8")
        loose = self.main.parent / "loose"
        self.git(self.main, "worktree", "add", "-q", "-b", "loose", str(loose))
        board = json.loads((loose / "board.json").read_text(encoding="utf-8"))
        board["manual"].append(dict(board["manual"][0], id="CL-20", title="Not committed yet"))
        (loose / "board.json").write_text(json.dumps(board), encoding="utf-8")
        self.assertEqual(self.open_board(self.main).add_manual("After the loose one")["id"], "CL-21")

    def test_a_board_outside_git_numbers_on_its_own(self):
        alone = Path(self.temp.name).resolve() / "alone"
        alone.mkdir()
        (alone / "sources.json").write_text((self.main / "sources.json").read_text(encoding="utf-8"), encoding="utf-8")
        with mock.patch.object(boardlib.Board, "_git", return_value=None):
            self.assertEqual(self.open_board(alone).add_manual("Alone")["id"], "CL-1")
