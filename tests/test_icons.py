import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class BundledIcons(unittest.TestCase):
    def test_every_icon_the_app_names_is_bundled(self):
        """Icons are copied by name from lucide-static; one left out of the list shows as a blank square."""
        config = json.loads((ROOT / "angular.json").read_text(encoding="utf-8"))
        bundled = set()
        for project in config["projects"].values():
            for target in project["architect"].values():
                for asset in target.get("options", {}).get("assets", []):
                    if isinstance(asset, dict) and asset.get("output") == "icons":
                        bundled |= set(re.fullmatch(r"\{(.*)\}\.svg", asset["glob"])[1].split(","))
        used = set()
        for path in (ROOT / "src" / "app").rglob("*"):
            if path.suffix == ".html":
                used |= set(re.findall(r'<lab-icon name="([a-z0-9-]+)"', path.read_text(encoding="utf-8")))
            elif path.suffix == ".ts":
                text = path.read_text(encoding="utf-8")
                used |= set(re.findall(r"\bicon: *'([a-z0-9-]+)'", text))
                # Maps from a stage, priority or type to its icon, such as stageIcons in models.ts.
                for block in re.findall(r"\w+Icons\b[^=]*= *\{([^}]*)\}", text):
                    used |= set(re.findall(r"'([a-z0-9-]+)'", block))
        self.assertIn("wrench", used)
        self.assertIn("package-check", used)
        self.assertEqual(used - bundled, set())
        for name in used:
            self.assertTrue((ROOT / "node_modules" / "lucide-static" / "icons" / f"{name}.svg").is_file(), name)


if __name__ == "__main__":
    unittest.main()
