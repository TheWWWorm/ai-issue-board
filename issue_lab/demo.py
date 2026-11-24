"""Seed a separate local example project on first launch."""
import argparse
import json
from pathlib import Path

from .boardlib import Board
from .server import serve
from .team import Team

# An example documentation portal with design, engineering and editorial work.
TASKS = [
    ("Make the search field keyboard accessible", "bug", "Interface", 1, "new", ""),
    ("Add a contributor onboarding guide", "task", "Docs", 2, "new", ""),
    ("Group related articles by topic", "feature", "Content", 3, "new", ""),
    ("Fix stale results after switching filters", "bug", "Search", 1, "active", "atlas"),
    ("Design the mobile navigation", "feature", "Interface", 2, "active", "mira"),
    ("Check contrast on navigation links", "task", "Accessibility", 2, "tested", "lin"),
    ("Review the article publishing flow", "task", "Content", 3, "fixed", ""),
    ("Document the local preview command", "task", "Docs", 3, "closed", ""),
]


def seed(project):
    if project.exists():
        return
    project.mkdir(parents=True)
    folder = project / ".issue-board"
    folder.mkdir()
    (folder / "sources.json").write_text(json.dumps({"name": "Atlas Documentation · Demo", "prefix": "DOC"}), encoding="utf-8")
    board = Board(project)
    team = Team(board)
    for name, kind in (("mira", "human"), ("atlas", "agent"), ("lin", "agent")):
        team.register(name, kind)
    for title, kind, area, priority, stage, owner in TASKS:
        task = board.add_manual(title, kind=kind, area=area, priority=priority)
        if stage != "new":
            board.set_item(task["id"], actor="mira", status=stage)
        if owner:
            board.assign(task["id"], owner)
    board.ask("Should topic pages include archived articles?", items=["DOC-3"], options=["Current articles only", "Include archived articles"], by="atlas")
    bundle = board.add_bundle("Accessible navigation", "Keyboard and contrast checks for the documentation portal.")
    for key in ("DOC-1", "DOC-6"):
        board.set_item(key, bundle=bundle["id"])
    team.route("POST", ["messages"], {}, lambda: {"worker":"mira","recipient":"lin","item":"DOC-6",
                                                "text":"The navigation changes are ready for a contrast check."})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8792)
    parser.add_argument("--directory", type=Path, default=Path(__file__).resolve().parents[1] / ".local" / "demo")
    args = parser.parse_args()
    seed(args.directory)
    other = args.directory / ".demo-projects" / "release-engineering"
    if not other.exists():
        folder = other / ".issue-board"
        folder.mkdir(parents=True)
        (folder / "sources.json").write_text(json.dumps({"name":"Release Engineering · Demo","prefix":"REL"}),encoding="utf-8")
        Board(other).add_manual("Review the release checklist", area="Delivery")
    serve(Board(args.directory), args.port, 0, False, additional=[other])


if __name__ == "__main__":
    main()
