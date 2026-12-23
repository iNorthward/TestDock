"""Platform import directories are defined once and installed the same way from every entry point."""

from __future__ import annotations

import ast
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths
import platform_paths

ROOT = Path(__file__).resolve().parents[1]
STUB_DIRECTORIES = ("scripts", "test-platform", "test-platform/common", "tests")
# Files that still edit sys.path themselves, each for a root or directory this copy does not own.
OTHER_ROOT_EDITS = {
    "platform_paths.py": "the definition itself",
    "test-platform/pack_registry.py": "adds the selected Pack's own case directories",
    "scripts/export_platform.py": "loads the registry of another release source, then restores sys.path",
    "scripts/offline_runtime.py": "installs the code root named by the offline sandbox context",
    "scripts/offline_test_worker.py": "adds the tests directory of the root under test",
    "tests/test_agent_gate.py": "adds agent-gate's own tests directory, which is copied together with agent-gate",
    "tests/test_flow_kit.py": "adds a temporary sample package, then removes it",
}


def edits_sys_path(tree):
    for node in ast.walk(tree):
        target = None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("insert", "append")
        ):
            target = node.func.value
        elif isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            target = next((item.value if isinstance(item, ast.Subscript) else item for item in targets), None)
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "path"
            and isinstance(target.value, ast.Name)
            and target.value.id == "sys"
        ):
            return True
    return False


class PlatformPathsTests(unittest.TestCase):
    def test_every_entry_directory_carries_the_same_stub(self):
        contents = {(ROOT / directory / "_platform_paths.py").read_bytes() for directory in STUB_DIRECTORIES}
        self.assertEqual(len(contents), 1)

    def test_module_names_are_unique_across_import_directories(self):
        seen = {}
        for directory in (*platform_paths.IMPORT_DIRECTORIES, "tests"):
            for path in (ROOT / directory).glob("*.py"):
                if path.name != "_platform_paths.py":
                    seen.setdefault(path.stem, []).append(directory)
        self.assertEqual({name: where for name, where in seen.items() if len(where) > 1}, {})

    def test_install_adds_missing_entries_in_order_and_keeps_existing_positions(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory).resolve()
            wanted = [str(path) for path in platform_paths.import_paths(other)]
            with patch.object(sys, "path", ["first", wanted[2], "last"]):
                platform_paths.install(other)
                platform_paths.install(other)
                self.assertEqual(sys.path, [wanted[0], wanted[1], wanted[3], "first", wanted[2], "last"])

    def test_import_paths_follow_the_given_root(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory).resolve()
            self.assertEqual(
                platform_paths.import_paths(other),
                (other, other / "test-platform", other / "test-platform/common", other / "scripts"),
            )
        self.assertEqual(platform_paths.import_paths()[0], ROOT)

    def test_stub_makes_core_common_and_tools_importable_from_any_entry_directory(self):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import _platform_paths; "
            "import platform_config, pack_registry, api_client, atomic_file; print('ok')"
        )
        for directory in STUB_DIRECTORIES:
            with self.subTest(directory), tempfile.TemporaryDirectory() as elsewhere:
                result = subprocess.run(
                    [sys.executable, "-B", "-c", code, str(ROOT / directory)],
                    cwd=elsewhere,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual((result.returncode, result.stdout.strip()), (0, "ok"), result.stderr)

    def test_no_other_platform_source_edits_sys_path(self):
        found = set()
        for directory in ("", "scripts", "test-platform", "test-platform/common", "tests"):
            for path in (ROOT / directory).glob("*.py"):
                relative = path.relative_to(ROOT).as_posix()
                if path.name != "_platform_paths.py" and edits_sys_path(ast.parse(path.read_text(encoding="utf-8"))):
                    found.add(relative)
        self.assertEqual(found, set(OTHER_ROOT_EDITS))

    def test_incomplete_copy_fails_with_a_named_cause(self):
        # The offline sandbox preloads the stub at interpreter start, so drop that copy first.
        code = "import sys; sys.modules.pop('_platform_paths', None); sys.path.insert(0, sys.argv[1]); import _platform_paths"
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / "scripts"
            entry.mkdir()
            (entry / "_platform_paths.py").write_bytes((ROOT / "scripts/_platform_paths.py").read_bytes())
            result = subprocess.run(
                [sys.executable, "-B", "-c", code, str(entry)],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("this platform copy is incomplete", result.stderr)

    def test_stub_is_imported_for_its_effect(self):
        self.assertTrue(hasattr(_platform_paths, "platform_paths"))


if __name__ == "__main__":
    unittest.main()
