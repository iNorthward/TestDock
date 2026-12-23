"""trust_kit 不能出现具体业务，也只能用标准库；钩子登记写错要当场报出来。"""

import ast
import unittest
from pathlib import Path

import _platform_paths
from test_flow_kit_neutral import findings
from trust_kit import hooks

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "test-platform/trust_kit"
ALLOWED = {
    "__future__",
    "argparse",
    "ast",
    "collections",
    "contextlib",
    "dataclasses",
    "datetime",
    "enum",
    "hashlib",
    "importlib",
    "itertools",
    "json",
    "logging",
    "os",
    "pathlib",
    "re",
    "shutil",
    "sqlite3",
    "subprocess",
    "sys",
    "tempfile",
    "time",
    "typing",
    "xml",
}


class NeutralTests(unittest.TestCase):
    def test_no_business_words(self):
        self.assertEqual(findings(FOLDER), [])

    def test_only_standard_library(self):
        for path in sorted(FOLDER.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = (
                    [alias.name for alias in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module]
                    if isinstance(node, ast.ImportFrom) and not node.level
                    else []
                )
                for name in names:
                    self.assertIn(name.split(".")[0], ALLOWED, path.name)


class HookTests(unittest.TestCase):
    def test_missing_hook_is_none(self):
        self.assertIsNone(hooks.load({"id": "sample"}, "proof"))

    def test_known_hook_names(self):
        for name in hooks.NAMES:
            self.assertIsNone(hooks.load({"id": "sample"}, name))

    def test_wrong_declarations_are_rejected(self):
        for declared in (
            [],
            {"other": "packs.sample:a"},
            {"proof": "packs.other.trust:host"},
            {"proof": "packs.sample2:host"},
            {"proof": "packs.sample.trust"},
            {"proof": 1},
        ):
            with self.subTest(declared=declared), self.assertRaises(ValueError):
                hooks.load({"id": "sample", "trust_kit": declared}, "proof")


if __name__ == "__main__":
    unittest.main()
