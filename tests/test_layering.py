"""Packages import downwards only: core <- ai <- mooc / zhs <- terminal / web <- tools.

A package may import its own modules and those of lower layers, never a package on its own layer
or above: the two platforms stay independent of each other, and neither knows about the interfaces."""
import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LAYER = {"core": 0, "ai": 1, "mooc": 2, "zhs": 2, "terminal": 3, "web": 3, "tools": 4}
# MOOC's paper workflow still lives in ai/; it belongs in mooc/.
KNOWN = {("ai/runner.py", "mooc")}


def imported_packages(path):
    """Every project package a file imports, lazily inside functions too."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = [node.module or ""]
        else:
            continue
        for name in names:
            if name.split(".")[0] in LAYER:
                yield name.split(".")[0]


class LayeringTest(unittest.TestCase):
    def test_packages_only_import_lower_layers(self):
        wrong = []
        for package, layer in LAYER.items():
            for path in sorted((ROOT / package).rglob("*.py")):
                where = path.relative_to(ROOT).as_posix()
                for target in sorted(set(imported_packages(path))):
                    if target != package and LAYER[target] >= layer and (where, target) not in KNOWN:
                        wrong.append("%s imports %s" % (where, target))
        self.assertEqual(wrong, [])

    def test_known_exceptions_are_still_needed(self):
        for where, target in KNOWN:
            self.assertIn(target, set(imported_packages(ROOT / where)), "%s no longer imports %s" % (where, target))


if __name__ == "__main__":
    unittest.main()
