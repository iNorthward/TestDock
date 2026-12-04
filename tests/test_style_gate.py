"""The style gate reports clean, findings and not-executed as three distinct outcomes."""

from __future__ import annotations
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import _platform_paths
import export_platform
import platform_release

ROOT = Path(__file__).resolve().parents[1]


def ruff_interpreter():
    """The interpreter that runs the pinned ruff, searched like scripts/check_style.sh does."""
    if importlib.util.find_spec("ruff") is not None:
        return Path(sys.executable)
    candidate = ROOT / ".venv/bin/python3"
    try:
        found = subprocess.run([str(candidate), "-m", "ruff", "--version"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return candidate if found.returncode == 0 else None


RUFF_PYTHON = ruff_interpreter()
RUFF_AVAILABLE = RUFF_PYTHON is not None
STYLE_FILES = ("pyproject.toml", "requirements-dev.txt", "scripts/check_style.sh")


class StyleGateTests(unittest.TestCase):
    def workspace(self, directory, *, sources):
        root = Path(directory) / "platform"
        (root / "scripts").mkdir(parents=True)
        for relative in STYLE_FILES:
            shutil.copyfile(ROOT / relative, root / relative)
        for name, text in sources.items():
            (root / name).write_text(text, encoding="utf-8")
        return root

    def run_gate(self, root, *, path):
        env = {"PATH": path, "HOME": str(root), "LC_ALL": "C"}
        return subprocess.run(
            ["/bin/bash", str(root / "scripts/check_style.sh")], env=env, capture_output=True, text=True, timeout=60
        )

    def tool_path(self):
        # Not resolved: a venv's bin/python3 is a symlink whose directory must stay on PATH.
        return os.pathsep.join([str((RUFF_PYTHON or Path(sys.executable)).parent), "/usr/bin", "/bin"])

    def test_missing_tool_is_not_executed_instead_of_passed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.workspace(directory, sources={"sample.py": "value = 1\n"})
            tools = Path(directory) / "tools"
            tools.mkdir()
            fake = tools / "python3"
            fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake.chmod(0o755)
            for name in ("sed", "head", "awk", "dirname"):
                os.symlink(shutil.which(name, path="/usr/bin:/bin"), tools / name)
            result = self.run_gate(root, path=str(tools))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("找不到 ruff", result.stderr)

    def test_unpinned_tool_version_is_not_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.workspace(directory, sources={"sample.py": "value = 1\n"})
            (root / "requirements-dev.txt").write_text("ruff>=0.1\n", encoding="utf-8")
            result = self.run_gate(root, path="/usr/bin:/bin")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("未固定 ruff 版本", result.stderr)

    @unittest.skipUnless(RUFF_AVAILABLE, "未安装 requirements-dev.txt 中的 ruff")
    def test_other_tool_version_is_not_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.workspace(directory, sources={"sample.py": "value = 1\n"})
            (root / "requirements-dev.txt").write_text("ruff==0.0.1\n", encoding="utf-8")
            result = self.run_gate(root, path=self.tool_path())
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("固定为 0.0.1", result.stderr)

    @unittest.skipUnless(RUFF_AVAILABLE, "未安装 requirements-dev.txt 中的 ruff")
    def test_clean_sources_pass_and_each_kind_of_finding_fails(self):
        cases = {
            "clean": ("value = 1\n", 0),
            "unformatted": ("value=1;other=2\n", 1),
            "lint": ("import os\n\nvalue = 1\n", 1),
        }
        for label, (source, expected) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                root = self.workspace(directory, sources={"sample.py": source})
                result = self.run_gate(root, path=self.tool_path())
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    @unittest.skipUnless(RUFF_AVAILABLE, "未安装 requirements-dev.txt 中的 ruff")
    def test_pack_sources_and_manual_samples_are_outside_the_platform_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.workspace(directory, sources={"sample.py": "value = 1\n"})
            (root / "packs/sample_app").mkdir(parents=True)
            (root / "packs/sample_app/helpers.py").write_text("import os\nvalue=1\n", encoding="utf-8")
            (root / "guide.md").write_text("```python\nvalue=1;other=2\n```\n", encoding="utf-8")
            result = self.run_gate(root, path=self.tool_path())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_check_entry_runs_the_gate_before_regression(self):
        text = (ROOT / "scripts/check.sh").read_text(encoding="utf-8")
        self.assertLess(text.index("scripts/check_style.sh"), text.index("scripts/targeted_regression.py"))

    def test_pin_is_exact_and_configuration_targets_supported_python(self):
        pins = [
            line for line in (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines() if "ruff" in line
        ]
        self.assertTrue(any(re.fullmatch(r"ruff==\d+\.\d+\.\d+", line) for line in pins), pins)
        self.assertIn('target-version = "py39"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_distribution_ships_the_gate_without_requiring_it_of_older_releases(self):
        for relative in STYLE_FILES:
            with self.subTest(relative):
                self.assertIn(relative, export_platform._source_inputs(ROOT))
                self.assertNotIn(relative, export_platform.SUPPORT_FILES)
                self.assertEqual(platform_release.platform_relative_path(relative), relative)


if __name__ == "__main__":
    unittest.main()
