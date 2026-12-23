"""被测源项目版本：字段校验，以及写历史时开始和结束要一致。用虚构项目，不查真实服务。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import _platform_paths
import execution_provenance as provenance
import run_history as history
from trust_kit import source_version

A, B = "a" * 40, "b" * 40
UNKNOWN = {"sourceCommit": None, "sourceCommitFrom": None}


def bound(commit, name="demo"):
    return {"sourceCommit": commit, "sourceCommitFrom": name}


class FieldTests(unittest.TestCase):
    def test_hook_answers(self):
        self.assertEqual(source_version.query(lambda cases: (A, "demo")), bound(A))
        self.assertEqual(source_version.query(lambda cases: None), UNKNOWN)

    def test_broken_hooks_become_unknown_and_are_logged(self):
        answers = [
            ("abc", "demo"),
            (A.upper(), "demo"),
            (A + "\n", "demo"),
            (A, None),
            (None, "demo"),
            (A, "有 空格"),
            (A,),
            A,
            1,
        ]
        hooks = [Mock(return_value=answer) for answer in answers] + [Mock(side_effect=OSError("x"))]
        for hook in hooks:
            with self.subTest(answer=hook.return_value), self.assertLogs("trust_kit.source_version", "WARNING"):
                self.assertEqual(source_version.query(hook), UNKNOWN)

    def test_old_records_differ_from_unknown_ones(self):
        self.assertIsNone(source_version.read({}))
        self.assertIsNone(source_version.read({"sourceCommit": A}))
        self.assertEqual(source_version.read(UNKNOWN), UNKNOWN)
        self.assertEqual(source_version.read(bound("bad")), UNKNOWN)
        self.assertEqual(source_version.read({**bound(A), "other": 1}), bound(A))


class RecordTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.hook = Mock(return_value=(A, "demo"))
        for target, name, value in (
            (history, "DB_PATH", Path(folder.name) / "h.db"),
            (provenance.hooks, "load", lambda pack, name: self.hook),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def saved(self, run_id):
        return source_version.read(history.run_detail(run_id)["executionMetadata"])

    def record(self, **options):
        return self.saved(history.record_case({"id": "S-1", "ok": True}, **options))

    def test_same_version_from_start_to_end_is_kept(self):
        metadata = provenance.execution_metadata()
        self.assertEqual(source_version.read(metadata), bound(A))
        self.assertEqual(self.record(metadata=metadata), bound(A))
        self.assertEqual(self.hook.call_args.args, (("S-1",),))

    def test_version_changed_during_execution_is_unknown(self):
        for finished in ((B, "demo"), (A, "other"), None):
            with self.subTest(finished=finished):
                self.hook.return_value = (A, "demo")
                metadata = provenance.execution_metadata()
                self.hook.return_value = finished
                self.assertEqual(self.record(metadata=metadata), UNKNOWN)

    def test_unknown_at_start_stays_unknown(self):
        self.hook.return_value = None
        metadata = provenance.execution_metadata()
        self.hook.return_value = (A, "demo")
        self.assertEqual(self.record(metadata=metadata), UNKNOWN)

    def test_without_a_start_version_the_current_one_is_not_used(self):
        self.assertEqual(self.record(metadata={}), UNKNOWN)

    def test_batch_carries_the_version_and_passes_every_case(self):
        run = {
            "cases": [{"id": "S-1", "ok": True}, {"id": "S-2", "ok": True}],
            "executionMetadata": provenance.execution_metadata(),
        }
        self.assertEqual(self.saved(history.record_run(run)), bound(A))
        self.assertEqual(self.hook.call_args.args, (("S-1", "S-2"),))

    def test_interrupted_and_late_records_never_claim_a_version(self):
        started = provenance.execution_metadata()
        run = {"cases": [{"id": "S-1", "ok": None, "status": "incomplete"}]}
        self.assertEqual(self.saved(history.record_interrupted(run, {**started, "executionId": "one"})), UNKNOWN)
        self.assertEqual(self.saved(history.record_run(run, metadata=started, live=False, ts=1)), UNKNOWN)

    def test_hook_failure_does_not_stop_recording(self):
        self.hook.side_effect = RuntimeError("x")
        with self.assertLogs("trust_kit.source_version", "WARNING"):
            self.assertEqual(self.record(metadata=provenance.execution_metadata()), UNKNOWN)

    def test_wrong_declaration_does_not_stop_recording(self):
        with (
            patch.object(provenance.hooks, "load", side_effect=ValueError("x")),
            self.assertLogs("execution_provenance", "WARNING"),
        ):
            self.assertEqual(self.record(metadata=provenance.execution_metadata()), UNKNOWN)

    def test_pack_without_hook_is_unchanged(self):
        self.hook = None
        metadata = provenance.execution_metadata()
        self.assertNotIn("sourceCommit", metadata)
        run_id = history.record_case({"id": "S-1", "ok": True}, metadata={"packId": "sample"})
        self.assertEqual(history.run_detail(run_id)["executionMetadata"], {"packId": "sample"})


if __name__ == "__main__":
    unittest.main()
