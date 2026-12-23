"""不登记 trust_kit 的项目：运行记录、不稳定案例统计和接口返回都和没有这项能力时一样。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths
import execution_provenance as provenance
import pack_registry
import run_history as history
from test_run_history_query_bounds import FakeHistoryHandler
from trust_kit import hooks

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {
    "packId",
    "codeRevision",
    "codeFingerprint",
    "diskCodeRevision",
    "diskCodeFingerprint",
    "codeDrift",
    "codeEvidence",
    "contractFingerprints",
    "identityPoolFingerprint",
    "contractEvidence",
    "executionOptions",
}


def case(ok, case_id="S-1"):
    status = "passed" if ok else "failed"
    return {"id": case_id, "ok": ok, "status": status, "subs": [{"label": "检查", "ok": ok, "status": status}]}


class UnregisteredTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pack = {"id": "sample"}
        for target, name, value in (
            (history, "DB_PATH", Path(folder.name) / "h.db"),
            (provenance, "load_packs", lambda: [self.pack]),
            (provenance, "capture_code_snapshot", lambda: {"key": "k", "sources": {}, "revision": None}),
            (provenance, "_ENVIRONMENT_PROVIDER", None),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def saved(self, run_id):
        return history.run_detail(run_id)["executionMetadata"]

    def test_shipped_default_packs_register_nothing(self):
        for relative in ("packs/demo_pack/pack.json", "examples/demo_pack/pack.json"):
            self.assertNotIn("trust_kit", json.loads((ROOT / relative).read_text(encoding="utf-8")))

    def test_metadata_has_only_the_original_fields(self):
        self.assertEqual(set(provenance.execution_metadata()), FIELDS)
        self.assertEqual(set(self.saved(history.record_case(case(True)))), FIELDS)
        self.assertIsNone(provenance.metadata_before_run({"mode": "safe"}))

    def test_every_way_of_recording_keeps_the_given_metadata(self):
        given = {"packId": "sample", "executionId": "one"}
        run = {"cases": [{"id": "S-1", "ok": None, "status": "incomplete"}]}
        self.assertEqual(self.saved(history.record_run(run, metadata=given)), given)
        self.assertEqual(self.saved(history.record_run(run, metadata={**given, "x": 1}, live=False, ts=1))["x"], 1)
        late = {**given, "executionId": "two"}
        self.assertEqual(self.saved(history.record_interrupted(run, late)), {**late, "executionStatus": "interrupted"})
        self.assertEqual(self.saved(history.record_case(case(True), metadata={})), {})

    def flaky(self):
        handler = FakeHistoryHandler("/api/flaky?window=10")
        handler.do_GET()
        return handler.responses

    def test_unstable_cases_are_still_counted_without_versions(self):
        for ok in (True, False, True):
            history.record_case(case(ok), metadata={})
        history.record_case(case(True, "S-2"), metadata={})
        history.record_case(case(False, "S-2"), metadata={})  # 只有两次，原来就不列
        rows = [{"case_id": "S-1", "samples": 3, "passed": 2, "pass_rate": 0.667}]
        self.assertEqual(self.flaky(), [(200, {"ok": True, "data": rows})])

    def test_registering_a_version_hook_changes_the_answer(self):
        """反过来证明上面几条确实测到了开关。"""
        for ok in (True, False, True):
            history.record_case(case(ok), metadata={})
        with patch.object(provenance.hooks, "load", return_value=lambda case_ids: None):
            self.assertEqual(self.flaky(), [(200, {"ok": True, "data": [], "compared": 0, "excluded": 3})])
            self.assertEqual(
                self.saved(history.record_case(case(True), metadata={})),
                {"sourceCommit": None, "sourceCommitFrom": None},
            )
            self.assertIn("sourceCommit", provenance.metadata_before_run({"mode": "safe"}))

    def test_registry_loads_a_pack_without_the_field(self):
        for pack in pack_registry.load_packs():
            for name in hooks.NAMES:
                self.assertIsNone(hooks.load(pack, name))


if __name__ == "__main__":
    unittest.main()
