"""案例中途停止后历史必须留下未完成记录；历史必须写明当时的环境。"""

import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import _platform_paths
import execution_jobs as jobs
import execution_provenance as provenance
import run_history as history
import server
from case_result_status import normalize_case_result
from panel_fixture import DEV, READ, WRITE, Handler, PanelCase

ROOT = Path(__file__).resolve().parents[1]


class InterruptedHistoryTests(PanelCase):
    def assert_newest(self, status, count):
        rows = history.case_history(WRITE)
        self.assertEqual(len(rows), count)
        self.assertEqual((rows[0]["status"], rows[0]["ok"]), ("incomplete", None))
        self.assertEqual(rows[0]["executionMetadata"]["executionStatus"], status)

    def test_real_cancel_and_timeout_leave_incomplete_history(self):
        self.record(WRITE)
        for count, status in enumerate(("cancelled", "timed_out"), 2):
            with self.subTest(status=status):
                entered = threading.Event()

                def run(_case_id, entered=entered):
                    entered.set()
                    jobs.cooperative_sleep(5)

                self.runner.side_effect = run
                response = self.start("run-" + status, **({"timeoutSeconds": 0.2} if status == "timed_out" else {}))
                self.assertTrue(entered.wait(3))
                if status == "cancelled":
                    cancel = Handler("/api/execution/cancel", {"id": response[1]["data"]["executionId"]})
                    cancel.do_POST()
                    self.assertEqual(cancel.responses[0][0], 200)
                job = self.finish(response)
                self.assertEqual(
                    (job["status"], job["result"]["id"], job["result"]["historySaved"]), (status, WRITE, True)
                )
                self.assert_newest(status, count)

    def test_process_level_interruption_keeps_signal_and_history(self):
        self.runner.side_effect = KeyboardInterrupt()
        body = {"id": WRITE, "requestId": "sync", "confirmLive": WRITE, "demo": {"tenant": "T1"}}
        with self.assertRaises(KeyboardInterrupt):
            server._run_panel_request(body, batch=False)
        self.assertEqual(self.store.request_receipt("sync", kind="catalog-case")["status"], "interrupted")
        self.assert_newest("interrupted", 1)
        self.runner.side_effect = SystemExit(1)
        job = self.finish(self.start())
        self.assertEqual((job["status"], job["result"]["id"]), ("interrupted", WRITE))
        self.assert_newest("interrupted", 2)

    def test_partial_result_from_pack_is_kept_and_malformed_one_is_replaced(self):
        steps = [
            {"label": "下单", "ok": True, "status": "passed", "stepId": "S01", "durationMs": 3},
            {"label": "付款", "ok": None, "status": "incomplete", "stepId": "S02"},
            {"label": "对账", "ok": None, "status": "incomplete", "stepId": "S03", "executed": False},
        ]
        loop, deep = {}, []
        loop["self"] = loop
        for _ in range(100000):
            deep = [deep]
        good = {"id": "OTHER", "ok": None, "status": "incomplete", "subs": steps, "path": Path("x")}
        for index, partial in enumerate((good, "text", loop, {"subs": deep}, {"subs": 5})):
            signal = jobs.JobCancelled("取消")
            signal.partial_result = partial
            self.runner.side_effect = signal
            self.assertEqual(self.finish(self.start("p-%d" % index))["status"], "cancelled")
            self.assert_newest("cancelled", index + 1)
            subs = self.newest()["subs"]
            if index == 0:
                self.assertEqual(subs, steps)
            else:
                self.assertEqual([sub["label"] for sub in subs], ["执行停止"])

    def test_history_failure_does_not_swallow_signal(self):
        self.runner.side_effect = jobs.JobCancelled("取消")
        with (
            patch.object(history, "record_case", side_effect=OSError("disk")),
            self.assertLogs(server.__name__, "ERROR"),
        ):
            job = self.finish(self.start())
        self.assertEqual((job["status"], job["result"]["historySaved"]), ("cancelled", False))

    def test_cancelled_before_start_writes_no_history(self):
        queued = []
        executor = SimpleNamespace(submit=lambda _id, run: queued.append(run))
        with patch.object(jobs, "get_executor", return_value=executor):
            response = self.start()
        self.store.cancel(response[1]["data"]["executionId"])
        queued[0]()
        self.assertEqual(self.finish(response)["status"], "cancelled")
        # 已取到执行名额但案例还没开始，以及正在等资源时收到取消。
        for index, name in enumerate(("checkpoint", "resource_guard")):
            with patch.object(server.cat, name, side_effect=jobs.JobCancelled("取消")):
                self.assertEqual(self.finish(self.start("run-%d" % (index + 2)))["status"], "cancelled")
        self.runner.assert_not_called()
        self.assertEqual(history.recent_runs(), [])

    def test_stale_code_never_leaves_a_pass_in_a_stopped_batch(self):
        def run(case_id):
            if case_id == "DEMO-W02":
                raise SystemExit(1)
            return self.passed(case_id)

        with patch.object(server, "stale_code_reason", return_value="代码已过期"):
            self.assertEqual(self.finish(self.batch(run))["status"], "interrupted")
        detail = history.run_detail(1)
        self.assertEqual((detail["status"], detail["passed"], detail["incomplete"]), ("incomplete", 0, 4))

    def test_batch_stop_separates_finished_running_and_untouched_cases(self):
        for index, (signal, status) in enumerate(
            ((jobs.JobCancelled("取消"), "cancelled"), (SystemExit(1), "interrupted"))
        ):
            with self.subTest(status=status):

                def run(case_id, signal=signal):
                    if case_id == "DEMO-W02":
                        raise signal
                    return self.passed(case_id)

                self.assertEqual(self.finish(self.batch(run, "batch-%d" % index))["status"], status)
                self.assertEqual(len(history.recent_runs()), index + 1)
                rows = {name: self.newest(name) for name in (READ, WRITE, "DEMO-W02", "DEMO-W03")}
                self.assertEqual(
                    [row["status"] for row in rows.values()], ["passed", "passed", "incomplete", "incomplete"]
                )
                self.assertNotIn("executed", rows["DEMO-W02"]["subs"][0])
                self.assertIs(rows["DEMO-W03"]["subs"][0]["executed"], False)

    def recover(self):
        return self.store.recover(server._record_interrupted_job)

    def die(self, kind):
        """另起进程，在案例执行到一半时直接退出，留下无人负责的 running 任务。"""
        script = (
            "import os,sys\nfrom pathlib import Path\nimport test_interrupted_history as T\n"
            "class Child(T.InterruptedHistoryTests):\n"
            "    def directory(self): return Path(sys.argv[1])\n"
            "    def runTest(self):\n"
            "        stop=lambda case_id: os._exit(9) if case_id != T.READ else self.passed(case_id)\n"
            "        self.runner.side_effect=stop\n"
            "        self.finish(self.start('dead') if sys.argv[2]=='case' else self.batch(stop,'dead'))\n"
            "Child().debug()\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.tmp), kind],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "tests"), *filter(None, sys.path)])},
        )
        self.assertEqual(result.returncode, 9, result.stderr)
        receipt = self.store.request_receipt("dead", kind="catalog-" + kind)
        self.assertEqual(receipt["status"], "running")
        return receipt["id"]

    def reopen(self, identifier):
        with self.store.connection() as conn:
            conn.execute("UPDATE execution_jobs SET status='running' WHERE id=?", (identifier,))

    def test_dead_process_is_recorded_once_in_its_own_environment(self):
        self.record(WRITE)
        identifier = self.die("case")
        with (
            patch.object(history, "record_interrupted", side_effect=OSError("disk")),
            self.assertLogs("execution_jobs", "ERROR"),
        ):
            self.assertEqual(self.recover(), 0)
        self.assertEqual(self.store.get(identifier)["status"], "running", "没写成历史就不能结束任务")
        # 重启时面板已连到别的环境，补写的记录仍属于当时的环境。
        self.environment = {"name": "qa", "target": "other"}
        self.assertEqual((self.recover(), self.recover()), (1, 0))
        self.assertEqual(self.store.get(identifier)["status"], "interrupted")
        self.assertEqual(self.newest()["executionMetadata"]["environment"], DEV["name"])
        self.assertNotIn("executionTarget", self.newest()["executionMetadata"])
        self.reopen(identifier)
        self.assertEqual(self.recover(), 1)
        self.assert_newest("interrupted", 2)

    def test_panel_startup_records_the_dead_job(self):
        self.die("case")
        with (
            patch.object(sys, "argv", ["server.py"]),
            patch.object(server.logging, "basicConfig"),
            patch.object(server, "_start_catalog_watcher", side_effect=RuntimeError("stop here")),
            self.assertRaisesRegex(RuntimeError, "stop here"),
        ):
            server.main()
        self.assert_newest("interrupted", 1)

    def test_dead_batch_marks_every_write_case_unknown(self):
        self.record(READ)
        self.die("batch")
        self.batch(self.passed, "good")  # 让当前目录也认识这一批案例
        self.finish((200, {"data": {"executionId": self.store.request_receipt("good", kind="catalog-batch")["id"]}}))
        self.assertEqual(self.recover(), 1)
        self.assertEqual(self.newest(READ)["status"], "passed")
        for name in (WRITE, "DEMO-W02", "DEMO-W03"):
            self.assertEqual(self.newest(name)["status"], "incomplete")

    def test_recovery_ignores_queued_finished_and_unidentified_jobs(self):
        executor = SimpleNamespace(submit=lambda _id, _run: None)
        with patch.object(jobs, "get_executor", return_value=executor):
            self.start("queued")
        done = self.finish(self.start("done"))
        self.reopen(done["id"])  # 历史已保存，进程在写任务终态之前退出
        old, _ = self.store.create(kind="catalog-case", metadata={})
        self.store.start(old["id"])
        with patch.object(jobs, "_owner_alive", return_value=False), self.assertLogs(server.__name__, "WARNING"):
            self.assertEqual(self.recover(), 3)
        self.assertEqual([row["status"] for row in history.case_history(WRITE)], ["passed"])


class DeclaredIncompleteTests(PanelCase):
    """执行方明确说“未完成”时，附带的原因不能把它变成失败。"""

    def test_reason_is_kept_without_turning_into_a_failure(self):
        declared = {"id": WRITE, "ok": None, "status": "incomplete", "error": "连接中断，结果未知"}
        same = {
            **declared,
            "subs": [{"label": "提交", "ok": None, "status": "incomplete", "detail": declared["error"]}],
        }
        for value in (declared, same):
            self.assertEqual(normalize_case_result(value)["status"], "incomplete")
            stored = history.run_detail(history.record_case(dict(value)))["cases"][0]
            self.assertEqual(
                (stored["status"], [sub["detail"] for sub in stored["subs"]]), ("incomplete", [value["error"]])
            )
        self.runner.side_effect = lambda case_id: {**declared, "id": case_id}
        self.assertEqual(self.finish(self.start())["status"], "incomplete")
        self.assertEqual(self.newest()["status"], "incomplete")

    def test_error_without_a_consistent_declaration_still_fails(self):
        declared = {"id": "x", "ok": None, "status": "incomplete", "error": "boom"}
        for value in (
            {"id": "x", "error": "boom"},
            {**declared, "ok": False},
            {**declared, "ok": True},
            {**declared, "status": "skipped"},
            {**declared, "status": None},
            {"id": "x", "status": "incomplete", "error": "boom"},
            {**declared, "subs": [{"ok": False, "status": "failed", "detail": "金额不符"}]},
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_case_result(value)["status"], "failed")


class EnvironmentTests(unittest.TestCase):
    def fields(self, value):
        with patch.object(provenance, "_ENVIRONMENT_PROVIDER", lambda: value):
            return provenance.environment_fields()

    def test_pack_hook_names_the_environment_in_new_history(self):
        extension = SimpleNamespace(run_environment=lambda: dict(DEV))
        with patch.object(server.cat, "CATALOG_EXTENSIONS", [("demo", extension)]):
            metadata = provenance.execution_metadata()
        self.assertEqual((metadata["environment"], metadata["environmentTarget"]), (DEV["name"], DEV["target"]))

    def test_pack_without_the_hook_adds_nothing(self):
        self.assertEqual(self.fields(None), {})
        with patch.object(server.cat, "CATALOG_EXTENSIONS", [("demo", SimpleNamespace())]):
            self.assertNotIn("environment", provenance.execution_metadata())

    def test_credentials_in_the_target_are_removed(self):
        target = "https://tester:p%40ss@host.test:8443/api?token=abc123&zone=1"
        self.assertEqual(
            self.fields({"name": "qa", "target": target})["environmentTarget"],
            "https://host.test:8443/api?token=[redacted]&zone=1",
        )

    def test_malformed_declaration_is_refused(self):
        for value in ("dev", {}, {"name": ""}, {"name": " "}, {"name": 1}, {"name": "x" * 65}, {"name": "a\nb"},
                      {"name": "dev", "target": None}, {"name": "dev", "target": "x" * 513}):  # fmt: skip
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.fields(value)


if __name__ == "__main__":
    unittest.main()
