"""流程步骤模块：重跑判断、步骤报文、接口与启用开关。全部使用临时库、临时目录与虚构案例。"""

import ast
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import _platform_paths
import execution_guard
import execution_jobs as jobs
import execution_provenance as provenance
import run_history as history
import server
from flow_steps import rerun
from flow_steps.store import EvidenceStore
from panel_fixture import DEV, READ, WRITE, Handler, PanelCase

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = unittest.skipIf(
    os.environ.get("PLATFORM_OFFLINE_CONTEXT") and os.environ.get("PLATFORM_OFFLINE_LOOPBACK") != "1",
    "real loopback HTTP runs in the regression's loopback phase",
)


class FlowCase(PanelCase):
    """在关闭该模块的示例项目上，按启用时的方式接好接口。"""

    def setUp(self):
        super().setUp()
        self.evidence_store = EvidenceStore(history.connection, history.redact_secrets)
        for mock in (
            patch.object(history, "flow_steps_enabled", return_value=True),
            patch.object(server, "_GET_CORE_ROUTES", list(server._GET_CORE_ROUTES)),
            patch.object(server, "_POST_ROUTES", list(server._POST_ROUTES)),
            patch.object(server, "artifact_path", side_effect=lambda: self.artifacts),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        server._install_flow_steps()

    def metadata(self, options=None):
        metadata = super().metadata(options)
        plain = options or {}
        return metadata if metadata["executionOptions"] == plain else {**metadata, "executionOptionsRedacted": True}

    def check(self, identifier):
        status, payload = self.get("/api/history/rerun-check?caseResultId=%s" % identifier)
        self.assertEqual(status, 200, payload)
        return payload["data"]

    def post(self, identifier, request_id="req-1", **body):
        handler = Handler("/api/history/rerun", {"caseResultId": identifier, "requestId": request_id, **body})
        handler.do_POST()
        return handler.responses[0]

    def rejected(self, response, code, fragment, status=409):
        self.assertEqual(response[0], status, response)
        self.assertIs(response[1]["ok"], False)
        self.assertEqual(response[1].get("code"), code)
        self.assertIn(fragment, response[1]["error"])
        self.runner.assert_not_called()


class RerunCheckTests(FlowCase):
    def test_allowed_result_has_exact_contract_fields(self):
        result = self.check(self.record())
        self.assertEqual(
            result,
            {
                "allowed": True,
                "code": None,
                "reason": "",
                "caseId": READ,
                "requiresLive": False,
                "needsAcknowledge": False,
                "options": {"demo": {"tenant": "T1"}},
                "codeChanged": False,
                "environment": "dev（http://127.0.0.1:1）",
            },
        )
        self.runner.assert_not_called()

    def test_code_change_is_reported_and_missing_fingerprint_is_unknown(self):
        identifier = self.record()
        self.fingerprint = "code-2"
        changed = self.check(identifier)
        self.assertEqual((changed["allowed"], changed["codeChanged"]), (True, True))
        self.assertIn("现在的版本", changed["reason"])
        self.fingerprint = None
        unknown = self.check(identifier)
        self.assertEqual((unknown["allowed"], unknown["codeChanged"]), (True, None))
        self.assertIn("无法确认", unknown["reason"])

    def test_other_environment_name_or_target_and_missing_label_are_refused(self):
        identifier = self.record()
        without = self.record()
        with closing(sqlite3.connect(history.DB_PATH)) as conn, conn:
            conn.execute(
                "UPDATE runs SET metadata_json=json_remove(metadata_json,'$.environment') WHERE id=("
                "SELECT run_id FROM case_results WHERE id=?)",
                (without,),
            )
        result = self.check(without)
        self.assertEqual((result["allowed"], result["code"]), (False, "ENVIRONMENT_MISMATCH"))
        self.assertIn("历史：没有环境标记；当前：dev", result["reason"])
        self.environment = None
        for record in (identifier, without):
            result = self.check(record)
            self.assertEqual(
                (result["code"], result["reason"]),
                ("ENVIRONMENT_MISMATCH", "当前项目没有环境标记，不能确认历史来自同一环境，不能重跑"),
            )
        self.environment = dict(DEV)
        self.rejected(self.post(without), "ENVIRONMENT_MISMATCH", "没有环境标记")
        for change in ({"name": "qa"}, {"target": "http://127.0.0.1:2"}):
            with self.subTest(change=change):
                self.environment = {**DEV, **change}
                result = self.check(identifier)
                self.assertEqual((result["allowed"], result["code"]), (False, "ENVIRONMENT_MISMATCH"))
                response = self.post(identifier)
                self.rejected(response, "ENVIRONMENT_MISMATCH", "历史：dev（http://127.0.0.1:1）")
                self.assertIn(next(iter(change.values())), response[1]["error"])

    def test_deleted_case_is_refused(self):
        identifier = self.record()
        del self.catalog[READ]
        self.assertEqual(self.check(identifier)["code"], "CASE_MISSING")
        self.rejected(self.post(identifier), "CASE_MISSING", READ)

    def test_unknown_outcome_needs_acknowledgement_only_for_writes(self):
        incomplete = self.record(WRITE, None, "incomplete")
        result = self.check(incomplete)
        self.assertEqual(
            (result["allowed"], result["code"], result["needsAcknowledge"], result["requiresLive"]),
            (False, "UNKNOWN_OUTCOME", True, True),
        )
        self.rejected(self.post(incomplete, confirmLive=WRITE), "UNKNOWN_OUTCOME", "核对原操作")
        self.rejected(
            self.post(incomplete, confirmLive=WRITE, acknowledgeUnknown=False), "UNKNOWN_OUTCOME", "核对原操作"
        )
        for stopped in ("cancelled", "timed_out", "interrupted"):
            identifier = self.record(WRITE, False, "failed", executionStatus=stopped)
            self.assertEqual(self.check(identifier)["code"], "UNKNOWN_OUTCOME", stopped)
        self.assertTrue(self.check(self.record(WRITE, False, "failed"))["allowed"])
        self.assertTrue(self.check(self.record(READ, None, "incomplete"))["allowed"])
        job = self.finish(self.post(incomplete, confirmLive=WRITE, acknowledgeUnknown=True))
        self.assertEqual(job["status"], "done")
        self.runner.assert_called_once_with(WRITE)

    def test_unknown_step_counts_even_when_case_failed_but_unexecuted_steps_do_not(self):
        def record(*steps, status="failed"):
            subs = [
                {
                    "label": str(n),
                    "ok": {"passed": True, "failed": False}.get(state),
                    "status": state,
                    **({"executed": False} if skipped else {}),
                }
                for n, (state, skipped) in enumerate(steps)
            ]
            run_id = history.record_case(
                {"id": WRITE, "ok": False if status == "failed" else None, "status": status, "subs": subs},
                metadata=self.metadata({"demo": {"demo": {"tenant": "T1"}}}),
            )
            return history.run_detail(run_id)["cases"][0]["caseResultId"]

        done, unknown, failed, never = ("passed", 0), ("incomplete", 0), ("failed", 0), ("incomplete", 1)
        for steps, status, expected in (
            ((done, unknown, never, failed), "failed", True),
            ((done, failed, never), "failed", False),
            ((never, never), "incomplete", False),
            ((done, never), "incomplete", True),
        ):
            with self.subTest(steps=steps):
                self.assertIs(self.check(record(*steps, status=status))["needsAcknowledge"], expected)

    def test_latest_unknown_run_also_blocks_older_successful_record(self):
        older = self.record(WRITE)
        latest = self.record(WRITE, None, "incomplete")
        result = self.check(older)
        self.assertEqual(
            (result["allowed"], result["code"], result["needsAcknowledge"]), (False, "UNKNOWN_OUTCOME", True)
        )
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.evidence_store.case_result(latest)["ts"]))
        self.assertIn("最近一次（记录 %d，%s）" % (latest, stamp), result["reason"])
        self.assertNotIn("所选记录", result["reason"])
        self.rejected(self.post(older, confirmLive=WRITE), "UNKNOWN_OUTCOME", "最近一次")
        # 更新的一次已有明确结果时，只看它；更早的不明记录不再拦住其他记录。
        self.record(WRITE)
        self.assertTrue(self.check(older)["allowed"])
        self.assertIn("所选记录（记录 %d，" % latest, self.check(latest)["reason"])

    def test_success_with_other_options_does_not_settle_unknown_run_of_same_options(self):
        first, other = {"tenant": "T1"}, {"tenant": "T2"}
        older = self.record(WRITE, options=first)
        unknown = self.record(WRITE, None, "incomplete", options=first)
        passed_elsewhere = self.record(WRITE, options=other)
        result = self.check(older)
        self.assertEqual((result["allowed"], result["code"]), (False, "UNKNOWN_OUTCOME"))
        self.assertIn("相同参数的最近一次（记录 %d，" % unknown, result["reason"])
        self.rejected(self.post(older, confirmLive=WRITE), "UNKNOWN_OUTCOME", "相同参数的最近一次")
        self.assertTrue(self.check(passed_elsewhere)["allowed"], "另一套参数的记录不受影响")
        self.record(WRITE, options=first)
        self.assertTrue(self.check(older)["allowed"], "同一套参数有了明确结果就不再提醒")

    def test_latest_run_is_limited_to_same_case_name_and_target(self):
        older = self.record(WRITE)
        for change in ({"name": "qa"}, {"target": "http://127.0.0.1:2"}):
            self.environment = {**DEV, **change}
            self.record(WRITE, None, "incomplete")
        self.environment = dict(DEV)
        self.record(READ, None, "incomplete")
        self.assertTrue(self.check(older)["allowed"])

    def test_redacted_missing_or_foreign_options_are_refused(self):
        dropped = self.metadata({"demo": {"demo": {"tenant": "T1"}}})
        dropped["executionOptionsRedacted"] = True
        for metadata, fragment in (
            (self.metadata({"demo": {"demo": {"note": "token=[redacted]"}}}), "遮盖"),
            (dropped, "遮盖"),
            ({"environment": DEV["name"], "environmentTarget": DEV["target"]}, "没有记录执行参数"),
            (self.metadata({"mode": "safe", "source": "nightly"}), "不是面板执行参数"),
            (self.metadata({"demo": {"id": "OTHER"}}), "不是面板执行参数"),
            (self.metadata({"demo": {"confirmLive": WRITE}}), "不是面板执行参数"),
            (self.metadata({"demo": {"demo": {"unknown": "x"}}}), "没有通过当前校验"),
            (self.metadata({"demo": {"old": {"tenant": "T1"}}}), "格式不一致"),
        ):
            with self.subTest(metadata=metadata):
                identifier = self.record(metadata=metadata)
                result = self.check(identifier)
                self.assertEqual((result["allowed"], result["code"], result["options"]), (False, None, {}))
                self.assertIn(fragment, result["reason"])
                self.rejected(self.post(identifier), None, fragment)

    def test_real_execution_marks_options_that_redaction_removed(self):
        handler = Handler("/api/run-case", {"id": READ, "demo": {"tenant": "T1", "password": "x"}})
        handler.do_POST()
        run_id = handler.responses[0][1]["data"]["runId"]
        self.runner.reset_mock()
        identifier = history.run_detail(run_id)["cases"][0]["caseResultId"]
        self.rejected(self.post(identifier), None, "遮盖")

    def test_live_switch_is_visible_in_check(self):
        identifier = self.record(WRITE)
        with patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "0"}):
            result = self.check(identifier)
        self.assertFalse(result["allowed"])
        self.assertIn("PLATFORM_ALLOW_LIVE", result["reason"])

    def test_missing_record_and_invalid_parameters(self):
        self.assertEqual(self.get("/api/history/rerun-check?caseResultId=99")[0], 404)
        for query in (
            "",
            "caseResultId=",
            "caseResultId=0",
            "caseResultId=-1",
            "caseResultId=1.0",
            "caseResultId=x",
            "caseResultId=1&caseResultId=2",
            "caseResultId=1&extra=1",
            "caseResultId=" + "9" * 19,
        ):
            with self.subTest(query=query):
                self.assertEqual(self.get("/api/history/rerun-check?" + query)[0], 400)


class RerunExecutionTests(FlowCase):
    def test_rerun_uses_saved_options_and_links_history(self):
        identifier = self.record(options={"tenant": "T9"})
        seen = []
        original = server.cat.exec_case
        with patch.object(
            server.cat,
            "exec_case",
            side_effect=lambda case_id, execution_options=None, ready=None: (
                seen.append(execution_options),
                original(case_id, execution_options),
            )[1],
        ):
            response = self.post(identifier)
            self.assertEqual(
                set(response[1]["data"]), {"ok", "status", "pending", "executionId", "executionStatus", "result"}
            )
            job = self.finish(response)
        self.assertEqual(seen, [{"demo": {"demo": {"tenant": "T9"}}}])
        latest = history.case_history(READ)[0]
        self.assertEqual(latest["executionMetadata"]["rerunOf"], identifier)
        self.assertEqual(latest["executionMetadata"]["executionOptions"], {"demo": {"demo": {"tenant": "T9"}}})
        self.assertNotEqual(latest["caseResultId"], identifier)
        self.assertEqual(job["result"]["runId"], history.recent_runs(1)[0]["id"])
        self.assertTrue(self.check(latest["caseResultId"])["allowed"], "重跑产生的记录也要能再次重跑")

    def test_direct_run_cannot_forge_rerun_link(self):
        handler = Handler("/api/run-case", {"id": READ, "rerunOf": 5})
        handler.do_POST()
        self.assertEqual(handler.responses[0][0], 200)
        self.assertNotIn("rerunOf", history.case_history(READ)[0]["executionMetadata"])

    def test_live_switch_and_confirmation_are_enforced_by_execution_entry(self):
        identifier = self.record(WRITE)
        for confirmation in ({}, {"confirmLive": READ}, {"confirmLive": True}):
            self.rejected(self.post(identifier, **confirmation), None, "LIVE", status=400)
        with patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "0"}):
            self.rejected(self.post(identifier, confirmLive=WRITE), None, "LIVE", status=400)
        self.assertEqual(self.finish(self.post(identifier, confirmLive=WRITE))["status"], "done")

    def test_busy_resource_reports_incomplete_without_running(self):
        identifier = self.record(WRITE)
        with execution_guard.resource_guard(exclusive=["pack:%s:write" % server.cat.PACKS[0]["id"]]):
            job = self.finish(self.post(identifier, confirmLive=WRITE))
        self.assertEqual(job["status"], "incomplete")
        self.assertEqual((job["result"]["subs"][0]["label"], job["result"]["subs"][0]["executed"]), ("执行隔离", False))
        self.runner.assert_not_called()
        # 确定没有执行过，不要求查原单；案例内部才遇到占用时无法确定，仍要确认。
        self.assertTrue(self.check(identifier)["allowed"])
        self.assertFalse(self.check(history.case_history(WRITE)[0]["caseResultId"])["needsAcknowledge"])
        self.runner.side_effect = execution_guard.ExecutionBusy("第二段资源被占用")
        self.assertEqual(self.finish(self.post(identifier, "req-2", confirmLive=WRITE))["status"], "incomplete")
        self.assertNotIn("executed", history.case_history(WRITE)[0]["subs"][0])
        self.assertEqual(self.check(identifier)["code"], "UNKNOWN_OUTCOME")

    def test_request_id_is_deduplicated_and_bound_to_one_record(self):
        first, second = self.record(), self.record()
        one = self.post(first)
        self.finish(one)
        two = self.post(first)
        self.assertEqual(one[1]["data"]["executionId"], two[1]["data"]["executionId"])
        self.assertEqual(self.post(second)[0], 409)
        self.runner.assert_called_once()

    def test_retry_of_same_request_returns_its_own_incomplete_result(self):
        identifier = self.record(WRITE)
        self.runner.side_effect = lambda case_id: {
            "id": case_id,
            "ok": None,
            "status": "incomplete",
            "subs": [{"label": "x", "ok": None, "status": "incomplete"}],
        }
        first = self.post(identifier, confirmLive=WRITE)
        self.assertEqual(self.finish(first)["status"], "incomplete")
        again = self.post(identifier, confirmLive=WRITE)
        self.assertEqual(again[1]["data"]["executionId"], first[1]["data"]["executionId"])
        self.assertEqual(self.post(identifier, "req-2", confirmLive=WRITE)[1]["code"], "UNKNOWN_OUTCOME")
        self.runner.assert_called_once()

    def test_acknowledgement_does_not_cover_unknown_result_that_appears_while_queued(self):
        known = self.record(WRITE, None, "incomplete")
        for index, newer in enumerate((False, True)):
            queued = []
            with patch.object(
                jobs,
                "get_executor",
                return_value=SimpleNamespace(submit=lambda _id, run, queued=queued: queued.append(run)),
            ):
                response = self.post(known, "queue-%d" % index, confirmLive=WRITE, acknowledgeUnknown=True)
            if newer:
                late = self.record(WRITE, None, "incomplete")
            queued[0]()
            job = self.finish(response)
            if newer:
                self.assertEqual((job["status"], job["result"]["code"]), ("incomplete", "UNKNOWN_OUTCOME"))
                self.assertIn("记录 %d，" % late, job["result"]["error"])
            else:
                self.assertEqual(job["status"], "done")
        self.runner.assert_called_once_with(WRITE)

    def test_state_change_after_acceptance_stops_execution(self):
        identifier = self.record()
        before = len(history.recent_runs())
        for change, code in (
            (lambda: self.catalog.pop(READ), "CASE_MISSING"),
            (lambda: self.environment.update(name="qa"), "ENVIRONMENT_MISMATCH"),
        ):
            with self.subTest(code=code):
                queued = []
                executor = SimpleNamespace(submit=lambda _id, operation, queued=queued: queued.append(operation))
                saved = dict(self.catalog)
                with patch.object(jobs, "get_executor", return_value=executor):
                    response = self.post(identifier, "queued-" + code)
                self.assertEqual(response[1]["data"]["executionStatus"], "queued")
                change()
                queued[0]()
                job = self.finish(response)
                self.assertEqual((job["status"], job["result"]["code"]), ("incomplete", code))
                self.assertIn("未执行", job["result"]["error"])
                self.catalog.update(saved)
                self.environment = dict(DEV)
        self.runner.assert_not_called()
        self.assertEqual(len(history.recent_runs()), before)

    def test_body_validation(self):
        identifier = self.record()
        for change in (
            {"caseResultId": True},
            {"caseResultId": 0},
            {"caseResultId": None},
            {"requestId": None},
            {"requestId": " "},
            {"acknowledgeUnknown": "true"},
            {"mode": "live"},
            {"demo": {"tenant": "T2"}},
        ):
            with self.subTest(change=change):
                handler = Handler("/api/history/rerun", {"caseResultId": identifier, "requestId": "r", **change})
                handler.do_POST()
                self.assertEqual(handler.responses[0][0], 400)
        self.assertEqual(self.post(999)[0], 404)
        self.runner.assert_not_called()


class StepEvidenceTests(FlowCase):
    def evidence(self, identifier, step="S01"):
        return self.get("/api/history/step-evidence?caseResultId=%s&step=%s" % (identifier, step))

    def item(self, sequence=1, **values):
        return {
            "sequence": sequence,
            "kind": "k",
            "method": "GET",
            "path": "/x",
            "params": None,
            "request": None,
            "httpStatus": 200,
            "response": {"a": 1},
            "startedAt": "t",
            **values,
        }

    def test_items_are_whitelisted_and_redacted(self):
        (self.artifacts / "runs/one").mkdir(parents=True)
        identifier = self.record(evidenceRef="runs/one")
        self.extension.payload = {
            "skippedLines": 2,
            "items": [
                self.item(
                    request={"accessToken": "SECRET-1", "note": "Bearer SECRET-2"}, private="SECRET-3", httpStatus=None
                )
            ],
        }
        status, payload = self.evidence(identifier, "S02")
        self.assertEqual(status, 200)
        self.assertEqual(self.extension.calls, [(self.artifacts / "runs/one", "S02")])
        self.assertNotIn("SECRET", json.dumps(payload))
        data = payload["data"]
        self.assertEqual((data["step"], data["truncated"], data["skippedLines"]), ("S02", False, 2))
        self.assertEqual(set(data["items"][0]), set(self.item()))
        self.assertIsNone(data["items"][0]["httpStatus"])

    def test_missing_record_removed_directory_and_missing_reader_have_own_reasons(self):
        self.assertEqual(self.evidence(99), (404, {"ok": False, "code": None, "error": "找不到这条案例记录"}))
        identifier = self.record(evidenceRef="runs/gone")
        self.assertEqual(self.evidence(identifier)[1]["error"], "步骤报文所在目录已清理")
        (self.artifacts / "runs/gone").mkdir(parents=True)
        with patch.object(server, "PANEL_EXTENSIONS", [("demo", SimpleNamespace(dispatch=lambda *a: False))]):
            status, payload = self.evidence(identifier)
        self.assertEqual(status, 404)
        self.assertIn("没有提供", payload["error"])
        self.assertEqual(self.extension.calls, [])

    def test_escape_through_symlink_or_tampered_reference_is_refused(self):
        outside = self.tmp / "outside"
        (outside / "deep").mkdir(parents=True)
        (self.artifacts / "link").symlink_to(outside, target_is_directory=True)
        (self.artifacts / "loop").symlink_to(self.artifacts / "loop")
        for reference in ("link", "link/deep"):
            status, payload = self.evidence(self.record(evidenceRef=reference))
            self.assertEqual((status, payload["error"]), (404, "步骤报文不在产物目录内，已拒绝读取"))
        self.assertEqual(self.evidence(self.record(evidenceRef="loop"))[0], 404)
        identifier = self.record(evidenceRef="runs/x")
        for reference in ("../outside", str(outside), "runs/../../outside", "."):
            with closing(sqlite3.connect(history.DB_PATH)) as conn, conn:
                conn.execute(
                    "UPDATE flow_step_evidence SET evidence_ref=? WHERE case_result_id=?", (reference, identifier)
                )
            self.assertEqual(self.evidence(identifier)[0], 404, reference)
        self.assertEqual(self.extension.calls, [])

    def test_count_and_size_limits(self):
        (self.artifacts / "one").mkdir()
        identifier = self.record(evidenceRef="one")
        self.extension.payload = {"items": [self.item(n) for n in range(1, 51)]}
        data = self.evidence(identifier)[1]["data"]
        self.assertEqual((len(data["items"]), data["truncated"]), (50, False))
        self.extension.payload["items"].append(self.item(51))
        data = self.evidence(identifier)[1]["data"]
        self.assertEqual(([row["sequence"] for row in data["items"]], data["truncated"]), (list(range(1, 51)), True))
        self.extension.payload = {
            "items": [
                self.item(1, response="大" * 200000),
                self.item(2),
                *[self.item(n, response="x" * 100000) for n in range(3, 12)],
            ]
        }
        data = self.evidence(identifier)[1]["data"]
        self.assertTrue(data["truncated"])
        self.assertIn("已省略", data["items"][0]["response"])
        self.assertEqual((data["items"][0]["httpStatus"], data["items"][1]["response"]), (200, {"a": 1}))
        self.assertLessEqual(len(server.jdump(data["items"])), 512 * 1024)

    def test_step_format(self):
        identifier = self.record(evidenceRef="one")
        for step in ("", "s01", "S1", "S01%0A", "../S01", "S01&step=S02"):
            self.assertEqual(self.evidence(identifier, step)[0], 400, step)


class SecretTextTests(unittest.TestCase):
    def test_camel_and_snake_case_secrets_are_redacted_in_text_and_nested_json(self):
        for name in (
            "accessToken",
            "refreshToken",
            "appSecret",
            "apiKey",
            "clientSecret",
            "privateKey",
            "access_token",
            "refresh_token",
            "app_secret",
            "api_key",
            "client_secret",
            "private_key",
            "secretKey",
        ):
            once = json.dumps({name: 'HIDDEN "HIDDEN', "keep": "K"})
            for text in (
                "http://x/?a=1&%s=HIDDEN&b=2" % name,
                "%s: 'HIDDEN HIDDEN'" % name,
                once,
                json.dumps({"raw": once}),
            ):
                with self.subTest(text=text):
                    safe = history.redact_secrets(text)
                    self.assertNotIn("HIDDEN", safe)
                    self.assertIn("[redacted]", safe)
            self.assertEqual(json.loads(history.redact_secrets(once)), {name: "[redacted]", "keep": "K"})
            nested = history.redact_secrets(json.dumps({"raw": json.dumps({name: "HIDDEN", "keep": "K"})}))
            self.assertEqual(json.loads(json.loads(nested)["raw"]), {name: "[redacted]", "keep": "K"})

    def test_values_that_start_with_a_delimiter_are_redacted_when_the_name_is_quoted(self):
        for first in ",}]&":
            once = json.dumps({"password": first + "HIDE", "keep": "K"})
            self.assertEqual(json.loads(history.redact_secrets(once)), {"password": "[redacted]", "keep": "K"})
            nested = json.loads(history.redact_secrets(json.dumps({"raw": once})))
            self.assertEqual(json.loads(nested["raw"]), {"password": "[redacted]", "keep": "K"})
        for value in ('{"url":"http://x?token=","keep":"K"}', '{"token":"","keep":"K"}'):
            self.assertEqual(json.loads(history.redact_secrets(value))["keep"], "K")

    def test_long_runs_of_backslashes_are_handled_in_linear_time(self):
        for tail in ('",', "x", "", "'}"):
            started = time.process_time()
            safe = history.redact_secrets("token=" + "\\" * 50000 + tail)
            self.assertLess(time.process_time() - started, 1)
            self.assertNotIn("x", safe)

    def test_public_identifiers_and_coin_fields_are_untouched(self):
        for text in (
            "appKey=PUBLIC",
            '{"appKey":"PUBLIC","onChainToken":"USDT","tokenSymbol":"USDT","tokenType":"ERC20"}',
        ):
            self.assertEqual(history.redact_secrets(text), text)


@LOOPBACK
class HttpProtectionTests(FlowCase):
    def test_token_origin_and_content_type_protect_all_routes(self):
        identifier = self.record()
        httpd = server.PanelHTTPServer(("127.0.0.1", 0), server.H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def request(method, path, body=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            try:
                connection.request(
                    method,
                    path,
                    body=body,
                    headers={
                        "X-TestDock-Token": httpd.session_token,
                        "Content-Type": "application/json",
                        **{key.replace("_", "-"): value for key, value in headers.items()},
                    },
                )
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        body = json.dumps({"caseResultId": identifier, "requestId": "http-1"})
        routes = (
            ("GET", "/api/history/rerun-check?caseResultId=%d" % identifier, None),
            ("GET", "/api/history/step-evidence?caseResultId=%d&step=S01" % identifier, None),
            ("POST", "/api/history/rerun", body),
            ("GET", "/api/history/steps?id=1", None),
        )
        for method, path, data in routes:
            self.assertEqual(request(method, path, data, X_TestDock_Token="")[0], 403, path)
            self.assertEqual(request(method, path, data, Origin="http://evil.example")[0], 403, path)
        self.assertEqual(request("POST", "/api/history/rerun", body, Content_Type="text/plain")[0], 415)
        self.runner.assert_not_called()
        self.assertEqual(request(*routes[0])[0], 200)
        self.assertEqual(request(*routes[1])[0], 404)
        self.assertEqual(request(*routes[3])[1]["data"]["cases"][0]["caseResultId"], identifier)
        status, payload = request(*routes[2])
        self.assertEqual(self.finish((status, payload))["status"], "done")
        self.runner.assert_called_once_with(READ)


class UnknownOutcomeTests(FlowCase):
    """真实走一遍中途停止，再看重跑判断。"""

    def test_stopped_write_needs_acknowledgement_from_every_record(self):
        good = self.record(WRITE)
        for index, signal in enumerate((jobs.JobCancelled("取消"), jobs.JobTimedOut("超时"), SystemExit(1))):
            with self.subTest(signal=type(signal).__name__):
                self.runner.side_effect = signal
                self.finish(self.start("stop-%d" % index))
                stopped = self.newest()["caseResultId"]
                calls = self.runner.call_count
                for identifier in (good, stopped):
                    self.assertEqual(self.check(identifier)["code"], "UNKNOWN_OUTCOME")
                    response = self.post(identifier, "no-ack-%d-%d" % (index, identifier), confirmLive=WRITE)
                    self.assertEqual(response[1]["code"], "UNKNOWN_OUTCOME")
                self.assertEqual(self.runner.call_count, calls)
                self.runner.side_effect = self.passed
                job = self.finish(self.post(stopped, "ack-%d" % index, confirmLive=WRITE, acknowledgeUnknown=True))
                self.assertEqual(job["status"], "done")
                self.assertTrue(self.check(good)["allowed"])

    def test_record_that_never_ran_does_not_hide_an_earlier_unknown_run(self):
        def busy():
            with execution_guard.resource_guard(exclusive=["pack:%s:write" % server.cat.PACKS[0]["id"]]):
                self.finish(self.start("busy"))

        def untouched_batch():
            def run(_case_id):
                raise jobs.JobCancelled("取消")

            self.finish(self.batch(run, "batch"))  # 停在第一个案例，WRITE 还没轮到

        def blocked_by_reload():
            with patch.object(server, "_sync_case_sources_before_run", return_value=([], "重载失败")):
                self.finish(self.start("blocked"))

        def skipped():
            self.record(WRITE, True, "skipped")

        def setup_failed():
            setup = {"label": "准备", "ok": False, "status": "failed", "kind": "setup"}
            step = {"label": "下单", "ok": None, "status": "incomplete", "kind": "step", "executed": False}
            self.record(WRITE, False, "failed", subs=[setup, step])

        def broken_before_start():
            start = {"label": "启动", "ok": False, "status": "failed", "executed": False}
            self.record(WRITE, False, "failed", error="配置损坏", subs=[start])

        for not_run in (busy, untouched_batch, blocked_by_reload, skipped, setup_failed, broken_before_start):
            with self.subTest(not_run=not_run.__name__):
                good, unknown = self.record(WRITE), self.record(WRITE, None, "incomplete")
                not_run()
                newest = self.newest()["caseResultId"]
                self.assertNotEqual(newest, unknown)
                for identifier in (good, newest):
                    result = self.check(identifier)
                    self.assertEqual(result["code"], "UNKNOWN_OUTCOME")
                    self.assertIn("最近一次（记录 %d，" % unknown, result["reason"])
                # 之后走到业务步骤并有明确结果，才不再要求确认。
                self.record(WRITE, False, "failed")
                self.assertTrue(self.check(good)["allowed"])

    def test_batch_stop_only_asks_about_the_running_case(self):
        def run(case_id):
            if case_id == "DEMO-W02":
                raise jobs.JobCancelled("取消")
            return self.passed(case_id)

        self.finish(self.batch(run))
        asked = [
            name
            for name in (WRITE, "DEMO-W02", "DEMO-W03")
            if self.check(self.newest(name)["caseResultId"])["needsAcknowledge"]
        ]
        self.assertEqual(asked, ["DEMO-W02"])


class LostOutcomeTests(FlowCase):
    """不能因为历史暂时缺一条，或写成了别的样子，就漏掉重跑前的确认。"""

    def test_failure_before_the_case_starts_does_not_settle_an_earlier_unknown_run(self):
        good, unknown = self.record(WRITE), self.record(WRITE, None, "incomplete")
        broken = SimpleNamespace(before_case=lambda *_args: (_ for _ in ()).throw(RuntimeError("登录失败")))
        with patch.object(server.cat, "CATALOG_EXTENSIONS", [("demo", broken)]):
            job = self.finish(self.start("hook"))
        self.assertEqual(job["status"], "failed")
        self.runner.assert_not_called()
        result = self.check(good)
        self.assertEqual(result["code"], "UNKNOWN_OUTCOME")
        self.assertIn("记录 %d，" % unknown, result["reason"])

    def test_stop_signal_swallowed_by_the_case_still_needs_acknowledgement(self):
        for index, stopped in enumerate(("cancelled", "timed_out")):

            def swallow(case_id, stopped=stopped):
                if stopped == "cancelled":
                    self.store.cancel(jobs.current_job_id())
                try:
                    jobs.cooperative_sleep(5)
                except Exception as exc:
                    step = {"label": "付款", "ok": False, "status": "failed", "detail": str(exc)}
                    return {"id": case_id, "ok": False, "status": "failed", "subs": [step]}

            with self.subTest(stopped=stopped):
                self.runner.side_effect = swallow
                extra = {"timeoutSeconds": 1} if stopped == "timed_out" else {}
                job = self.finish(self.start("swallow-%d" % index, **extra))
                self.assertEqual((job["status"], job["result"]["executionStatus"]), ("failed", stopped))
                self.assertEqual(self.newest()["status"], "failed")
                self.assertEqual(self.check(self.newest()["caseResultId"])["code"], "UNKNOWN_OUTCOME")

    def test_rerun_waits_for_a_running_execution_of_the_same_case(self):
        good = self.record(WRITE)
        entered, release = threading.Event(), threading.Event()

        def slow(case_id):
            entered.set()
            release.wait(5)
            return self.passed(case_id)

        self.runner.side_effect = slow
        response = self.start("slow")
        self.assertTrue(entered.wait(5))
        result = self.check(good)
        self.assertEqual((result["allowed"], result["code"]), (False, None))
        self.assertIn("正在执行", result["reason"])
        self.assertEqual(self.post(good, confirmLive=WRITE)[0], 409)
        release.set()
        self.finish(response)
        self.assertTrue(self.check(good)["allowed"])

    def test_result_that_appears_while_waiting_for_the_resource_stops_the_rerun(self):
        good = self.record(WRITE)
        original = server.cat.exec_case

        def late(case_id, execution_options=None, ready=None):
            # 第一次判断已经通过；取得资源之前，另一次执行留下了不明结果。
            self.record(WRITE, None, "incomplete")
            return original(case_id, execution_options, ready=ready)

        before = len(history.recent_runs())
        with patch.object(server.cat, "exec_case", side_effect=late):
            job = self.finish(self.post(good, confirmLive=WRITE))
        self.assertEqual((job["status"], job["result"]["code"]), ("incomplete", "UNKNOWN_OUTCOME"))
        self.runner.assert_not_called()
        self.assertEqual(len(history.recent_runs()), before + 1, "没有执行的重跑不写历史")

    def test_history_that_failed_to_save_is_written_before_the_next_decision(self):
        good = self.record(WRITE)
        self.runner.side_effect = jobs.JobCancelled("取消")
        with patch.object(history, "_conn", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs("server", "ERROR"):
                job = self.finish(self.start("unsaved"))
        self.assertIs(job["result"]["historySaved"], False)
        self.assertEqual(self.newest()["caseResultId"], good)
        with (
            patch.object(history, "record_run", side_effect=OSError("disk")),
            self.assertLogs("server", "ERROR"),
        ):
            result = self.check(good)
        self.assertEqual((result["allowed"], result["code"]), (False, None))
        self.assertIn("没有写进历史", result["reason"])
        self.assertEqual(self.check(good)["code"], "UNKNOWN_OUTCOME")
        rows = history.case_history(WRITE)
        self.assertEqual([row["status"] for row in rows], ["incomplete", "passed"])
        self.assertEqual(rows[0]["executionMetadata"]["executionId"], job["id"])
        self.assertIs(self.store.get(job["id"])["result"]["historySaved"], True)
        self.check(good)
        self.assertEqual(len(history.case_history(WRITE)), 2, "只补写一次")

    def test_late_history_never_hides_a_later_unknown_run(self):
        good = self.record(WRITE)
        self.runner.side_effect = self.passed
        with patch.object(history, "_conn", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs(server.__name__, "ERROR"):
                early = self.finish(self.start("early"))
        with self.store.connection() as conn:
            conn.execute("UPDATE execution_jobs SET updated_at=updated_at-60 WHERE id=?", (early["id"],))
        self.runner.side_effect = jobs.JobCancelled("取消")
        self.finish(self.start("later"))
        unknown = self.newest()["caseResultId"]
        result = self.check(good)
        self.assertEqual(result["code"], "UNKNOWN_OUTCOME")
        self.assertIn("记录 %d，" % unknown, result["reason"])
        rows = {row["executionMetadata"].get("executionId"): row for row in history.case_history(WRITE)}
        self.assertEqual(rows[early["id"]]["ts"], int(early["updated_at"] - 60), "时间是当时结束的时间")
        self.assertEqual(self.newest()["caseResultId"], unknown, "补写的记录不显示成最新")
        self.assertEqual(history.case_badges()[WRITE]["status"], "incomplete")

    def test_result_that_history_cannot_store_only_affects_its_own_case(self):
        good = self.record(WRITE)
        self.runner.side_effect = lambda case_id: {**self.passed(case_id), "durationMs": {"bad": 1}}
        self.catalog["DEMO-W02"] = {"id": "DEMO-W02", "suite": "demo", "mode": "live"}
        server.cat._ALL.append(self.catalog["DEMO-W02"])
        server.cat._EXEC["DEMO-W02"] = server.cat._EXEC[WRITE]
        with self.assertLogs(server.__name__, "ERROR"):
            job = self.finish(self.start("bad", id="DEMO-W02", confirmLive="DEMO-W02"))
            self.assertIs(job["result"]["historySaved"], False)
            self.assertTrue(self.check(good)["allowed"])
        row = history.case_history("DEMO-W02")[0]
        self.assertEqual((row["status"], row["executionMetadata"]["executionId"]), ("incomplete", job["id"]))
        self.assertEqual(self.check(row["caseResultId"])["code"], "UNKNOWN_OUTCOME")

    def test_result_without_a_case_id_does_not_block_the_case_forever(self):
        good = self.record(WRITE)
        self.runner.side_effect = lambda case_id: {**self.passed(case_id), "id": None}
        with self.assertLogs(server.__name__, "ERROR"):
            job = self.finish(self.start("no-id"))
        self.assertIs(job["result"]["historySaved"], False)
        self.assertTrue(self.check(good)["allowed"])
        self.assertIs(self.store.get(job["id"])["result"]["historySaved"], True)

    def test_reruns_that_start_together_do_not_both_give_up(self):
        good = self.record(WRITE)
        self.runner.side_effect = self.passed
        original, together, seen = jobs.JobStore.executing, threading.Barrier(2), threading.local()

        def executing(store, kinds):
            if jobs.current_job_id() is None:
                return []  # 两个请求都在排队时被受理
            if not getattr(seen, "waited", False):
                seen.waited = True
                together.wait(5)  # 两个任务都已开始，才做第一次判断
            return original(store, kinds)

        with patch.object(jobs.JobStore, "executing", executing):
            responses = [self.post(good, name, confirmLive=WRITE) for name in ("one", "two")]
            for response in responses:
                self.finish(response)
        self.assertGreaterEqual(self.runner.call_count, 1)

    def test_incomplete_result_with_a_reason_stays_incomplete_when_cancelled(self):
        def unanswered(case_id):
            self.store.cancel(jobs.current_job_id())
            step = {"label": "付款", "ok": None, "status": "incomplete"}
            return {"id": case_id, "ok": None, "status": "incomplete", "error": "付款没有回应", "subs": [step]}

        self.runner.side_effect = unanswered
        job = self.finish(self.start("unanswered"))
        self.assertEqual((job["status"], self.newest()["status"]), ("incomplete", "incomplete"))
        self.assertEqual(self.check(self.newest()["caseResultId"])["code"], "UNKNOWN_OUTCOME")

    def unsaved(self):
        self.runner.side_effect = jobs.JobCancelled("取消")
        with patch.object(history, "_conn", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs(server.__name__, "ERROR"):
                return self.finish(self.start("unsaved"))

    def test_late_history_is_written_only_once_by_concurrent_requests(self):
        self.unsaved()
        original = history.run_of_execution

        def slow(execution_id):
            found = original(execution_id)
            time.sleep(0.05)
            return found

        with patch.object(history, "run_of_execution", side_effect=slow):
            workers = [threading.Thread(target=server._save_missing_history) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertEqual([row["status"] for row in history.case_history(WRITE)], ["incomplete"])

    def test_late_history_never_claims_a_source_version(self):
        bound = {"sourceCommit": "a" * 40, "sourceCommitFrom": "demo"}
        hook = Mock(return_value=tuple(bound.values()))
        with (
            patch.object(provenance.hooks, "load", return_value=hook),
            patch.object(server, "execution_metadata", side_effect=lambda options: {**self.metadata(options), **bound}),
        ):
            job = self.unsaved()
            server._save_missing_history()
        self.assertEqual(self.store.get(job["id"])["meta"]["sourceCommit"], bound["sourceCommit"])
        metadata = history.case_history(WRITE)[0]["executionMetadata"]
        self.assertIs(metadata["recordedLate"], True)
        self.assertEqual((metadata["sourceCommit"], metadata["sourceCommitFrom"]), (None, None))

    def test_startup_writes_late_history_before_cleaning_old_jobs(self):
        job = self.unsaved()
        with self.store.connection() as conn:
            conn.execute("UPDATE execution_jobs SET updated_at=updated_at-8*86400 WHERE id=?", (job["id"],))
        with (
            patch.object(sys, "argv", ["server.py"]),
            patch.object(server.logging, "basicConfig"),
            patch.object(server, "_start_catalog_watcher", side_effect=RuntimeError("stop here")),
            self.assertRaisesRegex(RuntimeError, "stop here"),
        ):
            server.main()
        self.assertEqual([row["status"] for row in history.case_history(WRITE)], ["incomplete"])

    def test_partial_result_with_a_reason_but_no_steps_stays_incomplete(self):
        signal = jobs.JobCancelled("取消")
        signal.partial_result = {"ok": None, "status": "incomplete", "error": "付款没有回应"}
        self.runner.side_effect = signal
        job = self.finish(self.start("reason"))
        self.assertEqual((job["status"], self.newest()["status"]), ("cancelled", "incomplete"))


class StoreTests(FlowCase):
    def test_reference_is_kept_in_its_own_table_and_never_returned(self):
        identifier = self.record(evidenceRef="runs/one")
        plain = self.record()
        status, payload = self.get("/api/history/steps?id=1")
        self.assertEqual((status, payload["data"]["cases"][0]["hasEvidence"]), (200, True))
        self.assertIs(self.get("/api/history/steps?id=2")[1]["data"]["cases"][0]["hasEvidence"], False)
        self.assertNotIn("runs/one", json.dumps(payload))
        with closing(sqlite3.connect(history.DB_PATH)) as conn:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(case_results)")]
            rows = conn.execute("SELECT * FROM flow_step_evidence").fetchall()
        self.assertNotIn("evidence_ref", columns)
        self.assertEqual(rows, [(identifier, "runs/one")])
        self.assertNotEqual(identifier, plain)

    def test_unsafe_references_are_dropped_without_losing_the_result(self):
        for value in ("../x", "/etc", "a//b", "a/./b", "a\\b", "a\nb", "", 5, "x" * 513):
            with self.subTest(value=value):
                identifier = self.record(evidenceRef=value)
                self.assertEqual(self.evidence_store.with_evidence([identifier]), set())
                self.assertEqual(self.evidence_store.case_result(identifier)["status"], "passed")

    def test_module_failure_never_loses_history(self):
        with patch.object(EvidenceStore, "save", side_effect=OSError("disk")), self.assertLogs("run_history", "ERROR"):
            identifier = self.record(evidenceRef="runs/one")
        self.assertEqual(self.evidence_store.case_result(identifier)["status"], "passed")

    def test_batch_references_follow_their_own_case(self):
        cases = [
            {**self.passed(name), **({"evidenceRef": "runs/" + name} if name != READ else {})}
            for name in (WRITE, READ, "DEMO-W02")
        ]
        detail = history.run_detail(history.record_run({"mode": "live", "cases": cases}, metadata={}))
        kept = {
            row["id"]: self.evidence_store.case_result(row["caseResultId"])["evidenceRef"] for row in detail["cases"]
        }
        self.assertEqual(kept, {WRITE: "runs/DEMO-W01", READ: None, "DEMO-W02": "runs/DEMO-W02"})

    def test_steps_query_is_strict(self):
        self.record()
        for query, status in (
            ("id=1&x=1", 400),
            ("id=1&id=2", 400),
            ("", 400),
            ("id=a", 400),
            ("id=0", 400),
            ("id=9", 404),
        ):
            self.assertEqual(self.get("/api/history/steps?" + query)[0], status, query)


class SwitchTests(unittest.TestCase):
    PATHS = ("/api/history/steps", "/api/history/step-evidence", "/api/history/rerun-check", "/api/history/rerun")

    def test_disabled_project_has_no_routes_no_table_and_does_not_load_the_module(self):
        code = (
            "import sys,tempfile,sqlite3;from pathlib import Path;import server,run_history as h\n"
            "h.DB_PATH=Path(tempfile.mkdtemp())/'h.db'\n"
            "h.record_case({'id':'DEMO-R01','ok':True,'subs':[{'ok':True,'status':'passed'}],'evidenceRef':'runs/x'})\n"
            "assert not [n for n in sys.modules if n.split('.')[0]=='flow_steps']\n"
            'names=[r[0] for r in sqlite3.connect(h.DB_PATH).execute("SELECT name FROM sqlite_master")]\n'
            "assert 'flow_step_evidence' not in names\n"
            "tables=(server._GET_CORE_ROUTES,server._GET_ROUTES,server._POST_ROUTES)\n"
            "assert not [p for p in %r for t in tables if server._find_route(t,p)]\n" % (self.PATHS,)
        )
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_manifest_switch_is_a_strict_boolean(self):
        import pack_registry

        self.assertFalse(pack_registry.flow_steps_enabled({}))
        self.assertTrue(pack_registry.flow_steps_enabled({"flow_steps": {"enabled": True}}))
        for value in (True, {"enabled": 1}, {"enabled": "true"}, {"enabled": True, "x": 1}):
            manifest = {
                **json.loads((ROOT / "packs/demo_pack/pack.json").read_text(encoding="utf-8")),
                "flow_steps": value,
            }
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "flow_steps"):
                pack_registry._validate_manifest(
                    {**manifest, "root": ROOT / "packs/demo_pack"}, ROOT / "packs/demo_pack/pack.json"
                )


class ExampleTests(unittest.TestCase):
    def test_shipped_example_runs_reads_evidence_and_reruns(self):
        code = """
import json, server, execution_jobs as jobs
from urllib.parse import urlparse
class Handler:
    def _json(self, status, payload): self.reply = status, json.loads(server.jdump(payload))
def get(url):
    handler, parsed = Handler(), urlparse(url)
    server._find_route(server._GET_CORE_ROUTES, parsed.path)(handler, parsed, {})
    assert handler.reply[0] == 200, handler.reply
    return handler.reply[1]["data"]
def run(case, **extra):
    return server._run_panel_request({"id": case, "confirmLive": case, "requestId": case, **extra}, batch=False)
assert run("FLOW-R01")["status"] == "passed"
done = run("FLOW-W01")
row = get("/api/history/steps?id=%d" % done["runId"])["cases"][0]
assert [sub["stepId"] for sub in row["subs"]] == ["S01", "S02", "S03"] and row["hasEvidence"], row
item = get("/api/history/step-evidence?caseResultId=%d&step=S01" % row["caseResultId"])["items"][0]
assert item["path"] == "/orders" and "never-shown" not in json.dumps(item), item
assert get("/api/history/rerun-check?caseResultId=%d" % row["caseResultId"])["allowed"]
stopped = run("FLOW-W02", timeoutSeconds=0.3)
assert (stopped["status"], stopped["executionStatus"]) == ("incomplete", "timed_out"), stopped
row = get("/api/history/steps?id=%d" % stopped["runId"])["cases"][0]
assert [sub["status"] for sub in row["subs"]] == ["passed", "incomplete", "incomplete"], row
assert get("/api/history/rerun-check?caseResultId=%d" % row["caseResultId"])["code"] == "UNKNOWN_OUTCOME"
"""
        with tempfile.TemporaryDirectory() as directory:
            environment = {
                **os.environ,
                "PYTHONPATH": os.pathsep.join(filter(None, sys.path)),
                "PLATFORM_PACKS_ROOT": str(ROOT / "examples/flow_steps/packs"),
                "PLATFORM_PACKS": "flow_demo",
                "PLATFORM_PACK_DATA_DIR": directory + "/data",
                "PLATFORM_ARTIFACT_ROOT": directory + "/artifacts",
                "PLATFORM_ALLOW_LIVE": "1",
            }
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=ROOT, env=environment, capture_output=True, text=True, timeout=60
            )
        self.assertEqual(result.returncode, 0, result.stderr)


class ModuleBoundaryTests(unittest.TestCase):
    def test_shared_files_only_need_the_standard_library(self):
        allowed = {
            "rerun.py": {"__future__", "json", "re", "dataclasses", "datetime", "pathlib", "typing"},
            "recorder.py": {"threading", "time"},
        }
        for name, expected in allowed.items():
            tree = ast.parse((ROOT / "test-platform/flow_steps" / name).read_text(encoding="utf-8"))
            names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
            names |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
            self.assertEqual(names, expected, name)

    def test_write_rule_matches_the_execution_entry(self):
        for case in ({}, {"mode": "safe"}, {"mode": "live"}, {"requires_write_opt_in": True},
                     {"mode": "safe", "requires_unscoped_write_opt_in": True}):  # fmt: skip
            self.assertIs(rerun.writes_data(case), server.cat.case_writes_data(case))


if __name__ == "__main__":
    unittest.main()
