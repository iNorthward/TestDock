"""Panel executions never report a pass from case code older than the disk.

Reproduces "edit a case, run it within the watcher interval" with a synthetic
Pack in a temporary platform copy. The probe imports the panel server without
starting its catalog watcher, so only the pre-run synchronization can pick up
the edit.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _platform_paths
import create_project_pack
from test_external_packs_root import platform_copy

PROBE = r"""
import json, os, sys, uuid
from pathlib import Path
root, case_file, helper = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
sys.path[:0] = [str(root), str(root / "test-platform"), str(root / "scripts")]
import server
import run_history as rh

def run(batch=False):
    data = {"suite": "drift_app-readonly"} if batch else {"id": "DRIFT_APP-R01"}
    result = server._run_panel_request({**data, "requestId": uuid.uuid4().hex}, batch=batch)
    stored = rh.run_detail(result["runId"])
    cases = result["cases"] if batch else [result]
    meta = result["executionMetadata"]
    return {
        "status": result["status"],
        "caseStatuses": [case["status"] for case in cases],
        "subLabels": [sub["label"] for case in cases for sub in case["subs"]],
        "details": [sub.get("detail") for case in cases for sub in case["subs"]],
        "codeGate": meta["codeGate"],
        "codeDrift": meta["codeDrift"],
        "restartRequired": meta["codeEvidence"]["restartRequired"],
        "historyStatus": stored["status"],
        "historyCaseStatuses": [case["status"] for case in stored["cases"]],
        "historyGate": stored["executionMetadata"]["codeGate"],
        "historyDetails": [sub.get("detail") for case in stored["cases"] for sub in case["subs"]],
    }

def same_second_edit(text):
    # Equal length and same whole-second mtime: the case a timestamp pyc cannot tell apart.
    before = case_file.stat()
    case_file.write_text(text)
    os.utime(case_file, ns=(before.st_atime_ns, before.st_mtime_ns + 1000))

original = case_file.read_text()
injected = original.replace('!= "ready"', '!= "reade"')
assert injected != original and len(injected) == len(original)
report = {"baseline": run()}
same_second_edit(injected)
report["injected"] = run()
report["injectedBatch"] = run(batch=True)
case_file.write_text(original + "\nthis is not python\n")
report["broken"] = run()
report["brokenBatch"] = run(batch=True)
case_file.write_text(original)
report["restored"] = run()
helper.write_text(helper.read_text() + "\n# drift after load\n")
report["helper"] = run()
report["helperBatch"] = run(batch=True)
print(json.dumps(report, ensure_ascii=False))
"""


class StaleCaseExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        base = Path(cls.directory.name).resolve()
        root = platform_copy(cls.directory.name)
        pack = create_project_pack.create("drift_app", "漂移", 18943, root=root)
        flags = ["-S"] if os.environ.get("PLATFORM_OFFLINE_CONTEXT") else []
        env = {key: os.environ[key] for key in ("PATH", "TMPDIR", "LANG") if key in os.environ}
        env.update(
            PLATFORM_ENV_FILE="/dev/null",
            PLATFORM_PACKS="drift_app",
            PLATFORM_PACK_DATA_DIR=str(base / "data"),
            PLATFORM_ARTIFACT_ROOT=str(base / "artifacts"),
            PYTHONPYCACHEPREFIX=str(base / "pycache"),
            TZ="Asia/Shanghai",
        )
        completed = subprocess.run(
            [
                sys.executable,
                *flags,
                "-c",
                PROBE,
                str(root),
                str(pack / "cases/readonly_cases.py"),
                str(pack / "transport.py"),
            ],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        cls.directory.cleanup()
        if completed.returncode:
            raise AssertionError(completed.stderr)
        cls.report = json.loads(completed.stdout.strip().splitlines()[-1])

    def test_baseline_passes_with_current_code(self):
        baseline = self.report["baseline"]
        self.assertEqual(baseline["status"], "passed")
        self.assertEqual(baseline["codeGate"], {"outcome": "current", "reason": None, "reloadedCaseSources": []})
        self.assertFalse(baseline["codeDrift"])

    def test_edit_then_run_immediately_executes_the_edit(self):
        for key in ("injected", "injectedBatch"):
            with self.subTest(key):
                outcome = self.report[key]
                # The injected assertion fails; the old code would have passed.
                self.assertEqual(outcome["status"], "failed")
                self.assertEqual(outcome["historyStatus"], "failed")
                self.assertFalse(outcome["codeDrift"])
                self.assertEqual(outcome["codeGate"]["outcome"], "current")
        self.assertEqual(
            self.report["injected"]["codeGate"]["reloadedCaseSources"], ["packs/drift_app/cases/readonly_cases.py"]
        )

    def test_failed_reload_blocks_execution_and_records_reason(self):
        for key in ("broken", "brokenBatch"):
            with self.subTest(key):
                outcome = self.report[key]
                self.assertEqual(outcome["status"], "incomplete")
                self.assertEqual(outcome["caseStatuses"], ["incomplete"])
                self.assertEqual(outcome["subLabels"], ["案例重载"])
                self.assertEqual(outcome["codeGate"]["outcome"], "blocked")
                self.assertIn("未执行旧代码", outcome["codeGate"]["reason"])
                self.assertEqual(outcome["historyStatus"], "incomplete")
                self.assertEqual(outcome["historyGate"]["outcome"], "blocked")
                self.assertIn("执行前重载案例源码失败", outcome["historyDetails"][0])
        self.assertEqual(self.report["restored"]["status"], "passed")

    def test_helper_drift_downgrades_pass_and_keeps_drift_metadata(self):
        for key in ("helper", "helperBatch"):
            with self.subTest(key):
                outcome = self.report[key]
                self.assertEqual(outcome["status"], "incomplete")
                self.assertEqual(outcome["caseStatuses"], ["incomplete"])
                self.assertIn("运行源码", outcome["subLabels"])
                self.assertTrue(outcome["codeDrift"])
                self.assertTrue(outcome["restartRequired"])
                self.assertEqual(outcome["codeGate"]["outcome"], "downgraded")
                self.assertIn("packs/drift_app/transport.py", outcome["codeGate"]["reason"])
                self.assertIn("需重启", outcome["codeGate"]["reason"])
                self.assertEqual(outcome["historyStatus"], "incomplete")
                self.assertEqual(outcome["historyCaseStatuses"], ["incomplete"])
                self.assertTrue(any("需重启" in (detail or "") for detail in outcome["historyDetails"]))


if __name__ == "__main__":
    unittest.main()
