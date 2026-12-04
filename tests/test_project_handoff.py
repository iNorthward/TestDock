import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / str(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProjectHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        pack = self.root / "packs/sample"
        pack.mkdir(parents=True)
        (pack / "pack.json").write_text(json.dumps({"id": "sample"}))
        self.tasks = script("project_tasks")

    def evidence(self, value):
        p = self.root / "evidence.json"
        p.write_text(json.dumps(value))
        return p

    def test_scope_requires_evidence_and_changed_file_invalidates_handoff(self):
        self.assertFalse(self.tasks.init("sample", root=self.root, require_real=True)["ok"])
        p = self.evidence({"pack": "sample", "authorizedReadOnly": True, "caseIds": ["R01"]})
        d = self.tasks.record("sample", "scope", p, root=self.root)
        self.assertEqual(d["tasks"][0]["status"], "passed")
        p.write_text("{}")
        self.assertEqual(self.tasks.status("sample", root=self.root)["tasks"][0]["status"], "stale")

    def test_foreign_pack_or_false_success_evidence_is_rejected(self):
        for value in (
            {"pack": "other", "authorizedReadOnly": True, "caseIds": ["R01"]},
            {"pack": "sample", "authorizedReadOnly": False, "caseIds": ["R01"]},
        ):
            with self.assertRaises(ValueError):
                self.tasks.record("sample", "scope", self.evidence(value), root=self.root)
        self.assertFalse((self.root / "data").exists())

    def test_real_case_must_be_in_authorized_scope(self):
        p = self.evidence({"pack": "sample", "authorizedReadOnly": True, "caseIds": ["R01"]})
        self.tasks.record("sample", "scope", p, root=self.root)
        other = self.root / "real.json"
        other.write_text(
            json.dumps(
                {
                    "pack": "sample",
                    "ok": True,
                    "scope": "real_readonly",
                    "realBusinessVerified": True,
                    "caseIds": ["R02"],
                }
            )
        )
        with self.assertRaises(ValueError):
            self.tasks.record("sample", "real_readonly", other, root=self.root)

    def test_replacing_scope_invalidates_prior_real_acceptance(self):
        scope = self.evidence({"pack": "sample", "authorizedReadOnly": True, "caseIds": ["R01"]})
        self.tasks.record("sample", "scope", scope, root=self.root)
        real = self.root / "real.json"
        real.write_text(
            json.dumps(
                {
                    "pack": "sample",
                    "ok": True,
                    "scope": "real_readonly",
                    "realBusinessVerified": True,
                    "caseIds": ["R01"],
                }
            )
        )
        self.assertTrue(self.tasks.record("sample", "real_readonly", real, root=self.root)["realBusinessVerified"])
        scope.write_text(json.dumps({"pack": "sample", "authorizedReadOnly": True, "caseIds": ["R02"]}))
        result = self.tasks.record("sample", "scope", scope, root=self.root)
        self.assertFalse(result["realBusinessVerified"])
        self.assertEqual(next(t for t in result["tasks"] if t["id"] == "real_readonly")["status"], "stale")

    def test_case_ids_and_regression_evidence_require_raw_container_types(self):
        for ids in ([True], [" "], ["R01", "R01"], [" R01"]):
            with self.subTest(ids=ids):
                self.assertFalse(
                    self.tasks.validate_evidence(
                        "sample", "scope", {"pack": "sample", "authorizedReadOnly": True, "caseIds": ids}
                    )
                )
                self.assertFalse(
                    self.tasks.validate_evidence(
                        "sample",
                        "real_readonly",
                        {
                            "pack": "sample",
                            "ok": True,
                            "scope": "real_readonly",
                            "realBusinessVerified": True,
                            "caseIds": ids,
                        },
                    )
                )
        report = {
            "ok": True,
            "testsRun": 1,
            "groups": {"sample.adapter": True},
            "offlineIsolation": {"temporaryDataRemoved": True},
        }
        self.assertFalse(self.tasks.validate_evidence("sample", "regression", report))
        report["groups"] = ["sample.adapter"]
        report["offlineIsolation"] = []
        self.assertFalse(self.tasks.validate_evidence("sample", "regression", report))

    def test_source_gate_needs_ready_agent_gate_doctor_with_source_and_hooks(self):
        ready = {
            "tool": "agent-gate",
            "ok": True,
            "status": "ready",
            "sources": [{"name": "app", "head": "a" * 40}],
            "hooks": {"claude": True, "codex": True, "cursor": True},
        }
        self.assertTrue(self.tasks.validate_evidence("sample", "source_gate", ready))
        for broken in (
            {**ready, "sources": []},
            {**ready, "ok": None, "status": "incomplete"},
            {**ready, "hooks": {"claude": True, "codex": False, "cursor": True}},
            {**ready, "hooks": {"claude": True}},
            {**ready, "tool": "other"},
        ):
            with self.subTest(broken=broken):
                self.assertFalse(self.tasks.validate_evidence("sample", "source_gate", broken))
        data = self.tasks.record("sample", "source_gate", self.evidence(ready), root=self.root)
        self.assertEqual(next(t for t in data["tasks"] if t["id"] == "source_gate")["status"], "passed")

    def test_task_list_saved_before_source_gate_gains_it_as_pending(self):
        self.tasks.init("sample", root=self.root)
        path = self.tasks.state_path("sample", self.root)
        saved = json.loads(path.read_text())
        saved["tasks"] = [row for row in saved["tasks"] if row["id"] != "source_gate"]
        path.write_text(json.dumps(saved))
        row = next(t for t in self.tasks.status("sample", root=self.root)["tasks"] if t["id"] == "source_gate")
        self.assertEqual((row["required"], row["status"]), (True, "pending"))

    def test_state_cannot_escape_through_a_symlink(self):
        (self.root / "data").mkdir()
        (self.root / "data/sample").symlink_to(self.root.parent)
        with self.assertRaises(ValueError):
            self.tasks.init("sample", root=self.root)

    def test_incomplete_or_corrupt_task_state_cannot_report_ready(self):
        self.tasks.init("sample", root=self.root)
        path = self.tasks.state_path("sample", self.root)
        original = json.loads(path.read_text())
        for value in (
            [],
            {**original, "tasks": []},
            {**original, "tasks": [original["tasks"][0]] * len(original["tasks"])},
            {**original, "tasks": [{**row, "required": False} for row in original["tasks"]]},
        ):
            path.write_text(json.dumps(value))
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.tasks.status("sample", root=self.root)

    def test_doctor_checks_configuration_without_exposing_values(self):
        doctor = script("project_doctor")
        pack = self.root / "packs/sample"
        (pack / "pack.json").write_text(
            json.dumps(
                {
                    "id": "sample",
                    "required_environment": ["SERVICE_URL"],
                    "config_defaults": {
                        "PLATFORM_PANEL_PORT": "8802",
                        "PLATFORM_PACK_DATA_DIR": "data/sample",
                        "PLATFORM_ARTIFACT_ROOT": "artifacts/sample",
                    },
                }
            )
        )
        (pack / "http-contract.json").write_text(
            json.dumps({"base_env": "SERVICE_URL", "headers": {"Authorization": {"env": "ACCESS_TOKEN"}}})
        )
        (self.root / ".env.sample").write_text(
            "PLATFORM_PACKS=sample\nSERVICE_URL=https://synthetic.invalid\nACCESS_TOKEN=synthetic-private-value\n"
        )
        original = doctor.verify
        doctor.verify = lambda *a, **k: {"cases": 1}
        self.addCleanup(setattr, doctor, "verify", original)
        d = doctor.diagnose("sample", root=self.root, mock_case="R01")
        self.assertEqual(d["status"], "ready")
        self.assertFalse(d["realBusinessVerified"])
        self.assertNotIn("synthetic-private-value", json.dumps(d))
        by = {c["name"]: c for c in d["checks"]}
        for name in (
            "environment",
            "PLATFORM_PACK_DATA_DIR",
            "PLATFORM_ARTIFACT_ROOT",
            "business-configuration",
            "declared-environment",
        ):
            self.assertEqual(by[name]["status"], "passed")
            self.assertEqual(by[name]["nextAction"], "")
        self.assertEqual(by["capability-adoption"]["status"], "passed")
        self.assertEqual(
            by["capability-adoption"]["nextAction"],
            "Declare missing choices and explicitly record scoped evidence; never probe business services automatically",
        )
        (self.root / ".env.sample").write_text("PLATFORM_PACKS=sample\nSERVICE_URL=https://synthetic.invalid\n")
        self.assertEqual(doctor.diagnose("sample", root=self.root)["status"], "incomplete")
        later = doctor.diagnose("sample", root=self.root)
        self.assertEqual(later["status"], "incomplete")
        business = next(c for c in later["checks"] if c["name"] == "business-configuration")
        self.assertEqual(business["status"], "incomplete")
        self.assertTrue(business["nextAction"])
        (self.root / ".env.sample").write_text("PLATFORM_PACKS=sample\n")
        missing_env = doctor.diagnose("sample", root=self.root)
        declared = next(c for c in missing_env["checks"] if c["name"] == "declared-environment")
        self.assertEqual(missing_env["status"], "incomplete")
        self.assertEqual(declared["status"], "incomplete")
        self.assertEqual(declared["nextAction"], "Configure only this project private environment")

    def test_malformed_manifest_settings_are_reported_without_crashing(self):
        doctor = script("project_doctor")
        (self.root / "packs/sample/pack.json").write_text(
            json.dumps({"id": "sample", "config_defaults": None, "required_environment": ["lowercase", True]})
        )
        original = doctor.verify
        doctor.verify = lambda *a, **k: {"cases": 1}
        self.addCleanup(setattr, doctor, "verify", original)
        result = doctor.diagnose("sample", root=self.root)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(sum(c["name"] == "manifest" and c["status"] == "failed" for c in result["checks"]), 2)
