"""Physical distribution split and reinstallation in isolated copies."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import _platform_paths
import export_platform
from export_platform import build, _tree_files
from create_project_pack import create
from platform_release import verify_release
from verify_project_pack import verify

ROOT = Path(__file__).resolve().parents[1]


class PlatformExportTests(unittest.TestCase):
    def test_existing_output_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                build(Path(directory))

    def test_export_excludes_credentials_and_mutable_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pack = root / "packs/sample"
            pack.mkdir(parents=True)
            for name in [
                "identity_pool.json",
                "client_pool.json",
                ".env.local",
                "history.db",
                "identity_pool.example.json",
                "pack.json",
            ]:
                (pack / name).write_text("synthetic fixture")
            self.assertEqual(
                list(_tree_files(root, "packs/sample")),
                ["packs/sample/identity_pool.example.json", "packs/sample/pack.json"],
            )

    def test_export_without_an_installed_demo_remains_runnable(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            installed = build(temp / "installed") / "platform"
            shutil.rmtree(installed / "packs/demo_pack")
            rebuilt = build(temp / "rebuilt", source=installed) / "platform"
            verified, api = verify_release(rebuilt)
            self.assertIn("packs/demo_pack/pack.json", verified)
            self.assertIn("platform_protocol.py", verified)
            for path in (
                "test-platform/ui-scenes.html",
                "test-platform/ui-scenes-demo.html",
                "assets/ui-scenes.js",
                "assets/ui-scenes-demo.js",
                "assets/ui-scenes.css",
                "docs/guides/统一UI场景规范.md",
            ):
                self.assertIn(path, verified)
            self.assertIn("workbench_components", api["features"])
            self.assertEqual(verify("demo_pack", root=rebuilt, smoke="DEMO-R01")["mockPassed"], "DEMO-R01")

    def test_two_project_variants_export_only_the_selected_local_pack(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            original = build(temp / "original") / "platform"
            expected, _ = verify_release(original)
            derived = shutil.copytree(original, temp / "project")
            create("sample_alpha", "Sample Alpha", 18812, root=derived)
            create("sample_beta", "Sample Beta", 18813, root=derived)
            custom_files = (
                "README.md",
                "AGENTS.md",
                "start.sh",
                "assets/platform-panel.css",
                "test-platform/insights.html",
            )
            for pack_id, mark in [("sample_alpha", "CustomVariantAlpha"), ("sample_beta", "CustomVariantBeta")]:
                with self.subTest(pack=pack_id):
                    for relative in custom_files:
                        (derived / relative).write_text(mark)
                    pack_readme = derived / "packs" / pack_id / "README.md"
                    pack_readme.write_text(mark)
                    with self.assertRaisesRegex(ValueError, "摘要不匹配"):
                        build(temp / ("rejected-" + pack_id), source=derived)
                    output = build(
                        temp / ("result-" + pack_id), source=derived, pack_ids=[pack_id], neutral_source=original
                    )
                    reexported, _ = verify_release(output / "platform")
                    self.assertEqual(expected, reexported)
                    self.assertEqual({path.name for path in output.iterdir()}, {"platform", "pack-" + pack_id})
                    self.assertEqual((output / ("pack-" + pack_id) / "packs" / pack_id / "README.md").read_text(), mark)
                    self.assertFalse(list((output / ("pack-" + pack_id)).glob(".env.*")))

    def test_missing_or_changed_neutral_input_cannot_publish_output(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            original = build(temp / "original") / "platform"
            (original / "assets/platform-panel.css").unlink()
            with self.assertRaisesRegex(ValueError, "原始发行文件缺失"):
                build(temp / "missing", neutral_source=original)
            self.assertFalse((temp / "missing").exists())
            (original / "assets/platform-panel.css").write_text("different CSS")
            with self.assertRaisesRegex(ValueError, "原始发行文件摘要不匹配"):
                build(temp / "different", neutral_source=original)
            self.assertFalse((temp / "different").exists())


class SealStatusTests(unittest.TestCase):
    def source(self, directory):
        root = Path(directory).resolve()
        for name, text in (("a.py", "a = 1\n"), ("b.py", "b = 2\n")):
            (root / "scripts").mkdir(exist_ok=True)
            (root / "scripts" / name).write_text(text)
        (root / "resources").mkdir()
        inventory = {name: export_platform.sha256_file(root / name) for name in ("scripts/a.py", "scripts/b.py")}
        (root / export_platform.SOURCE_INVENTORY).write_text(json.dumps({"version": 1, "files": inventory}))
        return root

    def status(self, root, inputs):
        with patch.object(export_platform, "_source_inputs", return_value=inputs):
            return export_platform.seal_status(root)

    def test_untouched_sources_match_their_seal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.source(directory)
            report = self.status(root, ["scripts/a.py", "scripts/b.py"])
        self.assertEqual(report, {"changed": [], "missing": [], "unsealed": [], "removed": [], "ok": True})

    def test_each_kind_of_drift_is_named_and_nothing_is_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.source(directory)
            before = (root / export_platform.SOURCE_INVENTORY).read_bytes()
            (root / "scripts/a.py").write_text("a = 3\n")
            (root / "scripts/c.py").write_text("c = 4\n")
            report = self.status(root, ["scripts/a.py", "scripts/c.py", "scripts/d.py"])
            self.assertEqual((root / export_platform.SOURCE_INVENTORY).read_bytes(), before)
        self.assertEqual(
            report,
            {
                "changed": ["scripts/a.py"],
                "missing": ["scripts/d.py"],
                "unsealed": ["scripts/c.py"],
                "removed": ["scripts/b.py"],
                "ok": False,
            },
        )

    def test_repository_seal_is_current(self):
        self.assertEqual(
            export_platform.seal_status(), {"changed": [], "missing": [], "unsealed": [], "removed": [], "ok": True}
        )
