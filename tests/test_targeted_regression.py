import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import _platform_paths
import targeted_regression as gate
import check_case_doc_sync as docs

ROOT = Path(__file__).resolve().parents[1]


class TargetedRegressionTests(unittest.TestCase):
    def test_combined_groups_cannot_accidentally_execute_every_unittest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            for name in ("test_one", "test_two"):
                (root / "tests" / (name + ".py")).write_text("")
            with (
                patch.object(gate, "ROOT", root),
                patch.object(gate, "POLICY_ROOT", root),
                patch("offline_process.execute") as run,
            ):
                with self.assertRaisesRegex(ValueError, "禁止全量执行"):
                    gate.execute_plan({"python": ["test_one", "test_two"], "unmappedSources": []})
                run.assert_not_called()

    def test_unregistered_contract_resource_blocks_instead_of_running_zero_tests(self):
        groups = gate.load_groups()
        for relative in ("resources/new-contract.json", "resources/new-contract.yaml", "resources/new-schema.sql"):
            with self.subTest(relative=relative):
                plan = gate.build_plan(groups, [relative])
                self.assertEqual(plan["unmappedSources"], [relative])
                with self.assertRaisesRegex(ValueError, "缺回归映射"):
                    gate.execute_plan(plan)

    def test_resource_patterns_and_exclusions_cannot_escape_or_suppress_unmapped_code(self):
        groups = gate.RegressionGroups(
            {"one": {"sources": ["core/*.py"], "exclude_sources": ["core/new.py"], "python": ["test_one"]}},
            required_sources=["config/*.json"],
        )
        plan = gate.build_plan(groups, ["core/new.py", "config/new.json", "docs/report.json", "panel.html"])
        self.assertEqual(plan["unmappedSources"], ["core/new.py", "config/new.json", "panel.html"])
        self.assertNotIn("docs/report.json", plan["unmappedSources"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests/test_one.py").write_text("pass")
            for field, value in (("required_sources", ["../outside.json"]), ("required_sources", "*.json")):
                path = root / "regression.json"
                path.write_text(json.dumps({"version": 1, field: value, "groups": {"one": {"python": ["test_one"]}}}))
                with self.assertRaises(ValueError):
                    gate.read_groups(path, root)

    def test_loopback_tests_are_validated_and_selected_only_with_their_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            for name in ("test_one", "test_two"):
                (root / "tests" / (name + ".py")).write_text("pass")
            path = root / "regression.json"
            groups = {"one": {"python": ["test_one"]}, "two": {"python": ["test_two"]}}
            entry = {"id": "test_one.Loopback.test_service", "reason": "owned loopback service"}
            path.write_text(json.dumps({"version": 1, "groups": groups, "loopback_tests": [entry]}))
            loaded = gate.read_groups(path, root)
            self.assertEqual(gate.build_plan(loaded, [], ["one"], root=root)["loopback"], [entry["id"]])
            self.assertEqual(gate.build_plan(loaded, [], ["two"], root=root)["loopback"], [])
            for bad in (
                [{"id": "test_missing.Loopback", "reason": "x"}],
                [{"id": "test_one.Loopback"}],
                [{"id": "test_one.Loopback", "reason": " "}],
                [{"id": "../test_one", "reason": "x"}],
                {"id": "test_one"},
            ):
                path.write_text(json.dumps({"version": 1, "groups": groups, "loopback_tests": bad}))
                with self.assertRaises(ValueError, msg=bad):
                    gate.read_groups(path, root)

    def test_repository_loopback_registry_names_existing_skipped_tests(self):
        groups = gate.read_groups(ROOT / "resources/targeted-regression.json", ROOT)
        self.assertTrue(groups.loopback_tests)
        for item in groups.loopback_tests:
            module = gate._test_module(item["id"], ROOT)
            source = (ROOT / "tests" / (module + ".py")).read_text()
            self.assertIn("PLATFORM_OFFLINE_LOOPBACK", source, item["id"])

    def test_demo_gate_does_not_borrow_sample_project_contract_or_adapter_groups(self):
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PLATFORM_", "EXAMPLE_PROJECT_", "APIFOX_"))
        }
        environment.update(
            {"PLATFORM_PACKS": "demo_pack", "PLATFORM_ENV_FILE": "/dev/null", "PYTHONDONTWRITEBYTECODE": "1"}
        )
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/targeted_regression.py"),
                "--plan",
                "--file",
                "packs/sample_project/resources/PLATFORM所有接口.openapi.json",
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("缺回归映射", result.stderr)
        self.assertNotIn("sample_project.contracts", result.stdout)

    def test_selection_runs_only_mapped_groups_and_changed_tests(self):
        groups = {
            "one": {"sources": ["core/one.py"], "python": ["test_one"]},
            "two": {"sources": ["core/two.py"], "python": ["test_two"]},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests/test_changed.py").write_text("pass")
            plan = gate.build_plan(groups, ["core/one.py", "tests/test_changed.py", "docs/report.md"], root=root)
        self.assertEqual(plan["groups"], ["one"])
        self.assertEqual(plan["python"], ["test_changed", "test_one"])
        self.assertNotIn("test_two", plan["python"])
        self.assertFalse(plan["unmappedSources"])

    def test_unmapped_code_fails_before_test_execution_and_unknown_group_rejects(self):
        plan = gate.build_plan({}, ["core/new.py"])
        with patch("offline_process.execute") as loader:
            with self.assertRaisesRegex(ValueError, "缺回归映射"):
                gate.execute_plan(plan)
        loader.assert_not_called()
        with self.assertRaises(ValueError):
            gate.build_plan({}, [], ["unknown"])

    def test_manifest_rejects_discovery_names_missing_tests_and_path_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "regression.json"
            for group in (
                {"python": ["discover"]},
                {"python": ["test_missing"]},
                {"sources": ["../outside.py"], "javascript": ["tests/x.js"]},
            ):
                path.write_text(json.dumps({"version": 1, "groups": {"one": group}}))
                with self.assertRaises(ValueError):
                    gate.read_groups(path, root)

    def test_node_commonjs_and_esm_sources_require_mapping_and_tests_are_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            for suffix in (".cjs", ".mjs"):
                relative = "tests/test_probe" + suffix
                (root / relative).write_text("/* synthetic */")
                plan = gate.build_plan({}, ["core/new" + suffix, relative], root=root)
                self.assertEqual(plan["unmappedSources"], ["core/new" + suffix])
                self.assertEqual(plan["javascript"], [relative])

    def test_offline_fixtures_cannot_inherit_real_secrets_or_override_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests/test_probe.py").write_text("pass")
            path = root / "regression.json"
            for fixtures in (
                {"PACK_BASIC": "parent-credential"},
                {"PLATFORM_ENV_FILE": "synthetic-offline-path"},
                {"NODE_OPTIONS": "synthetic-offline-options"},
                {"HOME": "synthetic-offline-home"},
            ):
                path.write_text(
                    json.dumps(
                        {"version": 1, "offline_environment": fixtures, "groups": {"one": {"python": ["test_probe"]}}}
                    )
                )
                with self.assertRaisesRegex(ValueError, "离线环境夹具"):
                    gate.read_groups(path, root)
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "offline_environment": {"PACK_BASIC": "synthetic-offline-basic"},
                        "groups": {"one": {"python": ["test_probe"]}},
                    }
                )
            )
            self.assertEqual(
                gate.read_groups(path, root).offline_environment, {"PACK_BASIC": "synthetic-offline-basic"}
            )

    def test_staged_plan_reads_staged_names_and_includes_deleted_rename_source(self):
        result = SimpleNamespace(stdout=b"old.py\0new.py\0")
        with patch.object(gate.subprocess, "run", return_value=result) as run:
            self.assertEqual(gate.changed_files(staged=True), ["new.py", "old.py"])
        self.assertIn("--cached", run.call_args.args[0])
        self.assertIn("--no-renames", run.call_args.args[0])
        run.assert_called_once()

    def test_known_document_gap_does_not_allow_a_new_missing_id(self):
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "sample.md"
            doc.write_text("sample")
            for ids, expected in (({"MKYC-R02"}, 0), ({"MKYC-R02", "NEW-R01"}, 1)):
                output = io.StringIO()
                with (
                    patch.object(docs, "DOC_DIR", Path(directory)),
                    patch.object(
                        docs, "collect_code_ids", return_value=({"sample": {"labels": ["sample"], "ids": ids}}, [])
                    ),
                    patch(
                        "pack_registry.load_packs", return_value=[{"case_doc_exceptions": {"MKYC-R02": "已知历史差异"}}]
                    ),
                    patch.object(sys, "argv", ["check_case_doc_sync.py", "--strict", "--allow-known"]),
                    contextlib.redirect_stdout(output),
                ):
                    if expected:
                        with self.assertRaises(SystemExit) as raised:
                            docs.main()
                        self.assertEqual(raised.exception.code, expected)
                    else:
                        docs.main()
                self.assertIn("保留的历史差异", output.getvalue())
                if expected:
                    self.assertIn("NEW-R01", output.getvalue())


class ManifestMaintenanceTests(unittest.TestCase):
    def tree(self, directory, files):
        root = Path(directory)
        for relative in files:
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text("")
        return root

    def test_same_named_test_is_selected_without_a_manifest_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.tree(
                directory,
                [
                    "scripts/report_tool.py",
                    "tests/test_report_tool.py",
                    "assets/data-grid.js",
                    "tests/test_data_grid.js",
                ],
            )
            plan = gate.build_plan(
                gate.RegressionGroups(), ["scripts/report_tool.py", "assets/data-grid.js"], root=root
            )
        self.assertEqual(plan["python"], ["test_report_tool"])
        self.assertEqual(plan["javascript"], ["tests/test_data_grid.js"])
        self.assertEqual(plan["unmappedSources"], [])
        self.assertEqual(plan["sourceMapping"]["scripts/report_tool.py"], ["convention"])

    def test_convention_adds_to_a_group_and_never_replaces_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.tree(
                directory, ["scripts/report_tool.py", "tests/test_report_tool.py", "tests/test_reports.py"]
            )
            groups = gate.RegressionGroups(
                {"reports": {"sources": ["scripts/report_*.py"], "python": ["test_reports"]}}
            )
            plan = gate.build_plan(groups, ["scripts/report_tool.py"], root=root)
        self.assertEqual(plan["python"], ["test_report_tool", "test_reports"])
        self.assertEqual(plan["groups"], ["reports"])

    def test_source_without_group_or_same_named_test_still_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.tree(directory, ["scripts/orphan.py", "packs/app/server.py", "tests/test_server.py"])
            plan = gate.build_plan(gate.RegressionGroups(), ["scripts/orphan.py", "packs/app/server.py"], root=root)
        # A Pack source never borrows a platform test of the same name.
        self.assertEqual(plan["unmappedSources"], ["scripts/orphan.py", "packs/app/server.py"])
        self.assertEqual(plan["python"], [])

    def test_audit_reports_dead_entries_and_untested_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.tree(
                directory, ["scripts/kept.py", "scripts/orphan.sh", "tests/test_kept.py", "assets/tool.js"]
            )
            groups = gate.RegressionGroups(
                {
                    "tools": {
                        "sources": ["scripts/gone.py", "assets/*.js", "scripts/missing-*.py"],
                        "python": ["test_kept"],
                    }
                }
            )
            report = gate.audit(groups, root)
        self.assertEqual(report["deadSources"], ["tools: scripts/gone.py"])
        self.assertEqual(report["unmappedSources"], ["scripts/orphan.sh"])
        self.assertFalse(report["ok"])

    def test_repository_manifest_has_no_dead_entry_and_every_source_selects_a_test(self):
        report = gate.audit(gate.load_groups())
        self.assertEqual((report["deadSources"], report["unmappedSources"]), ([], []))
