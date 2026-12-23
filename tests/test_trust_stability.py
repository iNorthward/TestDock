"""不稳定案例只在同一版本内比较；缺版本的记录要数出来。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths
import run_history as history
from trust_kit.stability import analyse

A, B = "a" * 40, "b" * 40


def record(status, commit=A, code="x", case="S-1"):
    return {"case_id": case, "status": status, "sourceCommit": commit, "codeFingerprint": code}


class AnalyseTests(unittest.TestCase):
    def ids(self, *records, **options):
        return [row["case_id"] for row in analyse(records, **options)["cases"]]

    def test_same_version_with_both_results_is_unstable(self):
        report = analyse([record("passed"), record("failed"), record("passed")])
        self.assertEqual(
            report["cases"],
            [
                {
                    "case_id": "S-1",
                    "samples": 3,
                    "passed": 2,
                    "pass_rate": 0.667,
                    "sourceCommit": A,
                    "codeFingerprint": "x",
                }
            ],
        )
        self.assertEqual((report["compared"], report["excluded"]), (3, 0))

    def test_fixed_in_another_version_is_not_unstable(self):
        self.assertEqual(self.ids(record("passed", B), record("passed", B), record("failed"), record("failed")), [])
        self.assertEqual(self.ids(record("passed", code="y"), record("failed", code="x")), [])
        self.assertEqual(self.ids(record("passed", case="S-1"), record("failed", case="S-2")), [])

    def test_records_without_version_are_counted_not_compared(self):
        report = analyse(
            [record("passed"), record("failed", None), record("failed", code=None), record("failed", None, None)]
        )
        self.assertEqual((report["cases"], report["compared"], report["excluded"]), ([], 1, 3))

    def test_unexecuted_results_do_not_count(self):
        report = analyse([record("passed"), record("incomplete"), record("skipped", None)])
        self.assertEqual((report["cases"], report["compared"], report["excluded"]), ([], 1, 0))

    def test_latest_unstable_version_is_reported_once(self):
        rows = analyse([record("passed", B), record("failed", B), record("passed"), record("failed")])["cases"]
        self.assertEqual([row["sourceCommit"] for row in rows], [B])

    def test_minimum_samples_apply_to_one_version(self):
        rows = [record("passed", B), record("passed"), record("failed")]
        self.assertEqual(self.ids(*rows), ["S-1"])
        self.assertEqual(self.ids(*rows, min_samples=3), [])


class HistoryTests(unittest.TestCase):
    def test_history_reads_versions_and_honours_the_window(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(history, "DB_PATH", Path(folder) / "h.db"):
            with history._conn() as conn:
                pass
            rows = [
                ("S-1", "failed", {"sourceCommit": A, "codeFingerprint": "x"}),
                ("S-1", "passed", {"sourceCommit": A, "codeFingerprint": "x"}),
                ("S-2", "failed", {"sourceCommit": A, "codeFingerprint": "x"}),
                ("S-2", "passed", {"sourceCommit": B, "codeFingerprint": "x"}),
                ("S-3", "failed", {"codeFingerprint": "x"}),
                ("S-3", "passed", {}),
            ]
            with history._conn() as conn:
                for at, (case, status, metadata) in enumerate(rows):
                    run = conn.execute(
                        "INSERT INTO runs(ts,mode,source,passed,total,metadata_json) VALUES (?,'safe','t',0,1,?)",
                        (at, json.dumps(metadata)),
                    ).lastrowid
                    conn.execute(
                        "INSERT INTO case_results(run_id,case_id,ok,status,ts) VALUES (?,?,0,?,?)",
                        (run, case, status, at),
                    )
            report = history.flaky_report()
            self.assertEqual([row["case_id"] for row in report["cases"]], ["S-1"])
            self.assertEqual((report["compared"], report["excluded"]), (4, 2))
            self.assertEqual(history.flaky_report(window=1)["cases"], [])
            self.assertEqual(history.flaky_report(min_samples=3)["cases"], [])
            with history._conn() as conn:  # 坏数据只排除那一条，不能让整页报错
                conn.execute("UPDATE runs SET metadata_json='' WHERE id=(SELECT MAX(id) FROM runs)")
            self.assertEqual(history.flaky_report()["compared"] + history.flaky_report()["excluded"], 6)


if __name__ == "__main__":
    unittest.main()
