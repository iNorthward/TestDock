"""A Pack can live in a ``packs`` directory outside the platform checkout."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths
import create_project_pack
import platform_paths
import project_doctor
import targeted_regression
import verify_project_pack

ROOT = Path(__file__).resolve().parents[1]
KEY = platform_paths.PACKS_ROOT_KEY
REGISTRY_PROBE = """
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0] = [str(root), str(root / "test-platform"), str(root / "scripts")]
import pack_registry
pack = pack_registry.load_packs()[0]
from execution_provenance import capture_code_snapshot
import catalog
print(json.dumps({
    "root": str(pack["root"]),
    "caseModule": pack_registry.case_module_name(pack_registry.case_source_files()[0]),
    "sources": sorted(name for name in capture_code_snapshot()["sources"] if name.startswith("packs/")),
    "lastPath": sys.path[-1],
    "run": catalog.exec_case(sys.argv[2])["status"],
}))
"""


def platform_copy(directory):
    root = Path(directory).resolve() / "platform"
    for folder in ("test-platform", "examples", "resources", "scripts"):
        shutil.copytree(ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__"))
    for name in (
        "platform_config.py",
        "platform_paths.py",
        "timezone_config.py",
        "platform_protocol.py",
        "platform_capabilities.py",
    ):
        shutil.copyfile(ROOT / name, root / name)
    return root


class PacksLocationTests(unittest.TestCase):
    def test_default_is_the_repository_packs_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.assertEqual(platform_paths.packs_root(root, {}), root / "packs")
            self.assertFalse(platform_paths.packs_relocated(root, {}))
            self.assertEqual(platform_paths.resolve("packs/app/pack.json", root, {}), root / "packs/app/pack.json")
            self.assertEqual(platform_paths.resolve("examples/demo", root, {}), root / "examples/demo")

    def test_relocated_directory_may_be_absolute_or_relative_to_the_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "platform"
            outside = Path(directory).resolve() / "business" / "packs"
            outside.mkdir(parents=True)
            root.mkdir()
            for value in (str(outside), "../business/packs"):
                with self.subTest(value):
                    environ = {KEY: value}
                    self.assertEqual(platform_paths.packs_root(root, environ), outside)
                    self.assertTrue(platform_paths.packs_relocated(root, environ))
                    self.assertEqual(platform_paths.pack_directory("app", root, environ), outside / "app")

    def test_logical_paths_round_trip_through_either_location(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "platform"
            outside = Path(directory).resolve() / "business" / "packs"
            (outside / "app").mkdir(parents=True)
            root.mkdir()
            environ = {KEY: str(outside)}
            for name in ("packs/app/cases/readonly_cases.py", "packs", "scripts/check.sh"):
                with self.subTest(name):
                    self.assertEqual(
                        platform_paths.logical(platform_paths.resolve(name, root, environ), root, environ), name
                    )
            self.assertIsNone(platform_paths.logical(Path(directory).resolve() / "elsewhere", root, environ))
            # The repository's own packs directory is no longer where packs/... points.
            self.assertEqual(platform_paths.resolve("packs/app", root, environ), outside / "app")

    def test_relocated_directory_must_be_a_plain_namespace_named_packs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "business/suites").mkdir(parents=True)
            (root / "regular/packs").mkdir(parents=True)
            (root / "regular/packs/__init__.py").write_text("")
            with self.assertRaisesRegex(ValueError, "名为 packs 的目录"):
                platform_paths.packs_root(root, {KEY: str(root / "business/suites")})
            with self.assertRaisesRegex(ValueError, "__init__.py"):
                platform_paths.packs_root(root, {KEY: str(root / "regular/packs")})

    def test_only_a_relocated_parent_is_added_and_it_goes_last(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "platform"
            outside = Path(directory).resolve() / "business" / "packs"
            outside.mkdir(parents=True)
            root.mkdir()
            with patch.object(sys, "path", ["first"]):
                platform_paths.install_packs(root, {})
                self.assertEqual(sys.path, ["first"])
                platform_paths.install_packs(root, {KEY: str(outside)})
                platform_paths.install_packs(root, {KEY: str(outside)})
                self.assertEqual(sys.path, ["first", str(outside.parent)])


class ExternalPackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = platform_copy(self.directory.name)
        self.outside = Path(self.directory.name).resolve() / "business" / "packs"
        self.pack = create_project_pack.create("field_app", "外部项目", 18941, root=self.root, packs_root=self.outside)

    def probe(self, *arguments, environment=None):
        # -S: a temporary platform copy must not pick up the parent checkout's sitecustomize.
        flags = ["-S"] if os.environ.get("PLATFORM_OFFLINE_CONTEXT") else []
        env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG") if key in os.environ}
        env.update(
            PLATFORM_ENV_FILE="/dev/null",
            PLATFORM_PACKS="field_app",
            PLATFORM_PACK_DATA_DIR=str(Path(self.directory.name) / "data"),
            PLATFORM_ARTIFACT_ROOT=str(Path(self.directory.name) / "artifacts"),
            PYTHONDONTWRITEBYTECODE="1",
            TZ="Asia/Shanghai",
        )
        env.update(environment if environment is not None else {KEY: str(self.outside)})
        return subprocess.run(
            [sys.executable, *flags, "-c", REGISTRY_PROBE, str(self.root), *arguments],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_generator_writes_outside_the_checkout_and_records_the_location(self):
        self.assertEqual(self.pack, self.outside / "field_app")
        self.assertFalse((self.root / "packs/field_app").exists())
        self.assertIn(f"{KEY}={self.outside}\n", (self.root / ".env.field_app").read_text())
        manifest = json.loads((self.pack / "pack.json").read_text())
        # Manifests stay location-independent: the same logical paths as an in-repository Pack.
        self.assertEqual(manifest["case_dirs"], ["packs/field_app/cases"])
        self.assertEqual(manifest["bootstrap"], "packs.field_app:install")
        self.assertIn("PLATFORM_HOME", (self.pack / "launch.sh").read_text())
        self.assertNotIn(str(self.outside), (self.pack / "README.md").read_text())

    def test_generator_refuses_an_id_already_used_inside_the_checkout(self):
        (self.root / "packs/second_app").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "已存在"):
            create_project_pack.create("second_app", "重复", 18942, root=self.root, packs_root=self.outside)

    def test_registry_loads_runs_and_fingerprints_the_external_pack(self):
        result = self.probe("FIELD_APP-R01")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(report["root"], str(self.pack))
        self.assertEqual(report["caseModule"], "packs.field_app.cases.readonly_cases")
        self.assertIn("packs/field_app/cases/readonly_cases.py", report["sources"])
        self.assertEqual(report["lastPath"], str(self.outside.parent))
        self.assertEqual(report["run"], "passed")

    def test_without_the_location_the_pack_is_not_discovered(self):
        result = self.probe("FIELD_APP-R01", environment={})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("未发现的 pack", result.stderr)

    def test_same_id_in_both_locations_is_rejected(self):
        (self.root / "packs/field_app").mkdir(parents=True)
        result = self.probe("FIELD_APP-R01")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("同时存在于仓库 packs 目录", result.stderr)

    def test_external_pack_cannot_claim_another_packs_sources(self):
        (self.outside / "other_app/cases").mkdir(parents=True)
        manifest = json.loads((self.pack / "pack.json").read_text())
        manifest["case_dirs"].append("packs/other_app/cases")
        (self.pack / "pack.json").write_text(json.dumps(manifest))
        result = self.probe("FIELD_APP-R01")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("不得引用其他 pack 的资源", result.stderr)

    def test_verifier_and_doctor_work_from_shell_or_environment_file(self):
        with patch.dict(os.environ, {KEY: str(self.outside)}):
            verified = verify_project_pack.verify("field_app", smoke="FIELD_APP-R01", root=self.root)
        self.assertEqual(verified["mockPassed"], "FIELD_APP-R01")
        with patch.dict(os.environ):
            os.environ.pop(KEY, None)
            report = project_doctor.diagnose("field_app", root=self.root, mock_case="FIELD_APP-R01")
            self.assertNotIn(KEY, os.environ)
        self.assertEqual(report["status"], "ready", report["checks"])

    def check_hook(self, declared):
        """登记一次，返回 (接入检查的报错, 体检结论)。"""
        manifest = json.loads((self.pack / "pack.json").read_text())
        manifest["trust_kit"] = declared
        (self.pack / "pack.json").write_text(json.dumps(manifest))
        error = ""
        with patch.dict(os.environ, {KEY: str(self.outside)}):
            try:
                verify_project_pack.verify("field_app", root=self.root)
            except RuntimeError as raised:
                error = str(raised)
            report = project_doctor.diagnose("field_app", root=self.root, mock_case="FIELD_APP-R01")
        return error, report["status"]

    def test_wrong_trust_hooks_are_found_by_verifier_and_doctor(self):
        (self.pack / "hooks.py").write_text("READY = {}\n\n\ndef current(cases):\n    return None\n")
        (self.pack / "broken.py").write_text("import no_such_module\n")
        for declared, text in (
            ({"source_version": "packs.field_app.hooks:curent"}, "trust_kit.source_version 加载不了"),
            ({"source_version": "packs.other.hooks:current"}, "trust_kit.source_version 必须写成"),
            ({"sorce_version": "packs.field_app.hooks:current"}, "trust_kit 只能登记"),
            ({"coverage": "packs.field_app.missing:measure"}, "trust_kit.coverage 加载不了"),
            ({"preflight": "packs.field_app.broken:plan"}, "no_such_module"),
            ({"proof": "packs.field_app.hooks:READY"}, "trust_kit.proof 登记的不是函数或类"),
        ):
            with self.subTest(declared=declared):
                error, status = self.check_hook(declared)
                self.assertIn(text, error)
                self.assertEqual(status, "failed")

    def test_correct_trust_hooks_are_loaded_but_not_called(self):
        (self.pack / "hooks.py").write_text("def hook(*args):\n    raise SystemExit('called')\n")
        names = ("legacy_environment", "source_version", "preflight", "proof", "coverage")
        declared = {name: "packs.field_app.hooks:hook" for name in names}
        self.assertEqual(self.check_hook(declared), ("", "ready"))

    def test_regression_manifest_and_tests_resolve_in_the_external_pack(self):
        with patch.dict(os.environ, {KEY: str(self.outside)}):
            groups = targeted_regression.read_groups(self.pack / "regression.json", self.root, pack_id="field_app")
            groups.pack_id = "field_app"
            plan = targeted_regression.build_plan(groups, ["packs/field_app/tests/test_adapter.py"], root=self.root)
        self.assertEqual(plan["python"], ["packs.field_app.tests.test_adapter"])
        self.assertEqual(plan["unmappedSources"], [])

    def test_platform_does_not_bundle_a_pack_it_does_not_hold(self):
        import export_platform
        import platform_protocol

        staging = Path(self.directory.name) / "staging"
        (staging / "platform").mkdir(parents=True)
        api = {"version": platform_protocol.API_VERSION, "features": sorted(platform_protocol.FEATURES)}
        with patch.dict(os.environ, {KEY: str(self.outside)}):
            with self.assertRaisesRegex(ValueError, "由其所在仓库发行"):
                export_platform._pack_bundles(self.root, staging / "platform", staging, ["field_app"], api)


if __name__ == "__main__":
    unittest.main()
