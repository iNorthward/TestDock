"""通用流程的平台接线：接口、任务、历史、重跑和写入门禁。临时库、临时目录、虚构的登记。"""

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import _platform_paths
import execution_jobs as jobs
import server
from flow_kit import (
    Adopted,
    Amount,
    Card,
    DataItem,
    Flow,
    Missing,
    Ready,
    Registry,
    Review,
    Step,
    Subjects,
    host,
    stepping,
)
from panel_fixture import READ, Extension, Handler, PanelCase
from test_flow_steps import FlowCase

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = unittest.skipIf(
    os.environ.get("PLATFORM_OFFLINE_CONTEXT") and os.environ.get("PLATFORM_OFFLINE_LOOPBACK") != "1",
    "real loopback HTTP runs in the regression's loopback phase",
)

FLOW = "DEMO-F01"
OPTIONS = ContextVar("demo_options", default=None)


class Environment:
    def __init__(self):
        self.state, self.calls, self.error = "stopped", [], None

    def status(self):
        return {
            "name": "示例环境",
            "state": self.state,
            "detail": "",
            "url": None,
            "here": False,
            "canStart": self.state in ("stopped", "failed"),
            "canStop": self.state == "running",
            "log": [],
        }

    def start(self):
        self.calls.append("start")
        if self.error:
            raise self.error
        self.state = "starting"

    def stop(self):
        self.calls.append("stop")
        self.state = "stopping"

    def capabilities(self):
        return {"mail": None if self.state == "running" else "环境没有启动"}


class FlowPack(Extension):
    """面板扩展和目录扩展合在一起，与真实 Pack 同形。"""

    def __init__(self, registry):
        super().__init__()
        self.registry = registry

    def flow_registry(self):
        return self.registry

    @contextmanager
    def case_context(self, case, module, options):
        token = OPTIONS.set(options["demo"].get("flow"))
        try:
            yield
        finally:
            OPTIONS.reset(token)


class FlowBase(FlowCase):
    def setUp(self):
        for mock in (
            patch.object(server, "flow_steps_enabled", return_value=True),
            *(patch.object(host, name, getattr(host, name)) for name in ("signals", "checkpoint", "lock")),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        server.cat._configure_flow_kit()  # 示例项目没有启用，按启用时的方式接好
        super().setUp()
        self.shelf, self.walked, self.hooks = set(), [], {}
        self.sandbox = Environment()

        @contextmanager
        def open_context(subject, params, recorder):
            (self.artifacts / "runs/one").mkdir(parents=True, exist_ok=True)
            if stepping.current():
                stepping.current().evidence("runs/one")
            yield SimpleNamespace(subject=subject, params=params, state={})

        def step(title):
            def call(ctx):
                self.walked.append((title, ctx.subject, ctx.params["price"]))
                return self.hooks.get(title, lambda: None)()

            return Step(title, call)

        def put(name):
            def prepare(subject):
                self.hooks.get(name, lambda: None)()
                self.shelf.add(name)

            return prepare

        items = [
            DataItem(
                name,
                "数据" + name,
                lambda _subject, name=name: Ready() if name in self.shelf else Missing("没有"),
                put(name),
                needs,
            )
            for name, needs in (("card", ()), ("book", ("card",)))
        ]
        self.registry = Registry(
            [
                Flow(
                    FLOW,
                    "借书",
                    "借阅",
                    [step("借"), step("还")],
                    needs=["card"],
                    params=[Amount("price", "押金", "1.00")],
                ),
                Adopted(READ, "旧流程", requires=["mail"]),
            ],
            items,
            Subjects("读者", lambda: [{"id": "A", "name": "甲"}, {"id": "B", "name": "乙"}]),
            self.sandbox,
            open_context,
            lambda subject: ["reader:" + subject],
        )
        self.extension = FlowPack(self.registry)
        rows = {row["id"]: row for row in self.registry.catalog("demo")}
        self.catalog.update(rows)
        module = Mock(spec=["exec_case"], exec_case=lambda case_id: self.registry.run(case_id, OPTIONS.get()))
        for mock in (
            patch.object(server, "PANEL_EXTENSIONS", [("demo", self.extension)]),
            patch.object(server.cat, "CATALOG_EXTENSIONS", [("demo", self.extension)]),
            patch.object(server.cat, "_ALL", list(self.catalog.values())),
            patch.dict(server.cat._EXEC, {FLOW: module}),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def send(self, path, body):
        handler = Handler(path, body)
        handler.do_POST()
        return handler.responses[0]

    def run_flow(self, request_id="run-1", params=None, **body):
        return self.send(
            "/api/run-case",
            {
                "id": FLOW,
                "background": True,
                "requestId": request_id,
                "confirmLive": FLOW,
                "flow": {"subject": "A", "params": params or {}},
                **body,
            },
        )

    def prepare(self, request_id="prepare-1", **body):
        return self.send("/api/flows/prepare", {"subject": "A", "confirmLive": "A", "requestId": request_id, **body})

    def until(self, ready):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = ready()
            if value:
                return value
            time.sleep(0.005)
        self.fail("等待超时")

    def job_of(self, response):
        self.assertEqual(response[0], 200, response)
        return response[1]["data"]["executionId"]

    def live(self, job):
        return self.get("/api/flows/live?job=" + job)

    def waiting(self, job, title):
        def ready():
            status, payload = self.live(job)
            waiting = payload["data"]["waiting"] if status == 200 else None
            return payload["data"] if waiting and waiting["title"] == title else None

        return self.until(ready)

    def statuses(self, result):
        return [(sub["label"], sub["status"], sub.get("executed", True)) for sub in result["subs"]]


class CatalogRouteTests(FlowBase):
    def test_overview_shows_flows_subjects_and_environment(self):
        status, payload = self.get("/api/flows")
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        first, old = [flow for group in data["groups"] for flow in group["flows"]]
        self.assertEqual(
            set(first), {"id", "name", "summary", "group", "writes", "needs", "params", "steps", "blocked"}
        )
        self.assertEqual(
            (first["needs"], first["steps"], first["blocked"]),
            ([{"id": "card", "name": "数据card"}], ["借", "还"], None),
        )
        self.assertEqual(
            set(first["params"][0]),
            {
                "key",
                "label",
                "type",
                "default",
                "required",
                "help",
                "minimum",
                "maximum",
                "scale",
                "maxLength",
                "options",
            },
        )
        self.assertEqual((old["writes"], old["blocked"]), (False, "环境没有启动"))
        self.assertEqual(
            set(data["environment"]), {"name", "state", "detail", "url", "here", "canStart", "canStop", "log"}
        )

    def test_writing_closed_is_explained(self):
        with patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "0"}):
            data = self.get("/api/flows")[1]["data"]
        self.assertIn("PLATFORM_ALLOW_LIVE=1", data["groups"][0]["flows"][0]["blocked"])
        self.assertFalse(data["environment"]["canStart"])

    def test_data_status_and_its_rejections(self):
        status, payload = self.get("/api/flows/data?subject=A")
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["data"]["items"][1],
            {
                "id": "book",
                "name": "数据book",
                "status": "missing",
                "detail": "没有",
                "needs": ["card"],
                "preparable": True,
                "help": "",
            },
        )
        for query in ("", "?subject=", "?subject=Z", "?subject=A&subject=B", "?subject=A&more=1"):
            self.assertEqual(self.get("/api/flows/data" + query)[0], 400, query)

    def test_registry_is_ignored_while_the_module_is_disabled(self):
        with patch.object(server, "flow_steps_enabled", return_value=False):
            self.assertEqual(self.get("/api/flows")[0], 404)
            self.assertEqual(server._flow_registry(), (None, None))

    def test_packs_without_registry_are_unchanged(self):
        self.extension.registry = None
        for path in ("", "/data?subject=A", "/live?job=x", "/environment", "/records"):
            self.assertEqual(self.get("/api/flows" + path)[0], 404, path)
        for path in ("/api/flows/prepare", "/api/flows/step", "/api/flows/environment"):
            self.assertEqual(self.send(path, {})[0], 404, path)
        response = self.send(
            "/api/run-case",
            {
                "id": READ,
                "background": True,
                "requestId": "old-1",
                "demo": {"tenant": "T1"},
                "flow": "不看",
                "stepwise": "不看",
            },
        )
        self.assertEqual(self.finish(response)["status"], "done")
        self.runner.assert_called_once_with(READ)
        record = self.evidence_store.case_result(1)
        self.assertEqual(record["executionMetadata"]["executionOptions"], {"demo": {"demo": {"tenant": "T1"}}})


class RunRouteTests(FlowBase):
    def test_run_prepares_walks_saves_history_and_can_be_rerun(self):
        job = self.finish(self.run_flow(params={"price": "12.50"}))
        self.assertEqual(
            (job["status"], self.shelf, self.walked), ("done", {"card"}, [("借", "A", "12.50"), ("还", "A", "12.50")])
        )
        self.assertEqual([sub["kind"] for sub in job["result"]["subs"]], ["setup", "step", "step"])
        record = self.evidence_store.case_result(1)
        self.assertEqual(
            record["executionMetadata"]["executionOptions"],
            {"demo": {"demo": {}, "flow": {"subject": "A", "params": {"price": "12.50"}}}},
        )
        self.assertNotIn("stepwise", json.dumps(record["executionMetadata"]))
        self.assertEqual(record["evidenceRef"], "runs/one")
        self.assertIs(self.check(1)["allowed"], True)
        again = self.finish(self.post(1, "again-1", confirmLive=FLOW))
        self.assertEqual((again["status"], self.walked[2:]), ("done", self.walked[:2]))
        self.assertEqual(self.evidence_store.case_result(2)["executionMetadata"]["rerunOf"], 1)

    def test_records_list_every_run_and_open_one(self):
        self.assertEqual(self.get("/api/flows/records")[1]["data"], {"items": []})
        card = Card("记录", [("备注", "token=abcdef123456")], number="N1", checks=[("有编号", True)])
        self.registry.flows[FLOW] = replace(
            self.registry.flows[FLOW], review=lambda ctx: Review("看编号", "1 条", "1 条", [card])
        )
        first = self.finish(self.run_flow(params={"price": "12.50"}))
        self.hooks["还"] = Mock(side_effect=AssertionError("没还上"))
        second = self.finish(self.run_flow("run-2"))
        items = self.get("/api/flows/records")[1]["data"]["items"]
        self.assertEqual([item["id"] for item in items], [second["id"], first["id"]])
        self.assertEqual([item["headline"] for item in items], ["失败", "通过，和预期一致"])
        view = self.get("/api/flows/records?id=" + first["id"])[1]["data"]
        self.assertEqual((view["name"], view["subject"], view["cards"][0]["number"]), ("借书", "甲", "N1"))
        self.assertEqual(view["params"], [{"label": "押金", "value": "12.50"}])
        self.assertEqual((view["case"]["caseResultId"], view["case"]["hasEvidence"]), (1, True))
        self.assertNotIn("abcdef123456", json.dumps(view))
        with closing(sqlite3.connect(server.rh.DB_PATH)) as db:
            self.assertNotIn(
                "abcdef123456", db.execute("SELECT group_concat(review_json) FROM flow_reviews").fetchone()[0]
            )
        for query, status in (("?id=none", 404), ("?id=", 404), ("?id=a&id=b", 400), ("?other=1", 400)):
            self.assertEqual(self.get("/api/flows/records" + query)[0], status, query)

    def test_rerun_check_uses_the_current_rules_of_this_flow(self):
        self.finish(self.run_flow())
        self.registry.flows[FLOW] = Flow(
            FLOW, "借书", "借阅", [Step("借", print)], params=[Amount("price", "押金", "5.00", minimum="5")]
        )
        result = self.check(1)
        self.assertIs(result["allowed"], False)
        self.assertIn("不能小于 5", result["reason"])

    def test_bad_requests_never_start(self):
        for body, reason in (
            ({"flow": {"subject": "Z"}}, "不存在"),
            ({"flow": {"subject": "A", "params": {"price": 1}}}, "字符串"),
            ({"flow": {"subject": "A", "more": 1}}, "只接受"),
            ({"flow": {"subject": "A", "params": {"x": 1}}}, "没有这些参数"),
            ({"stepwise": 1}, "布尔值"),
            ({"stepwise": True, "background": False}, "后台"),
            ({"confirmLive": "其他"}, "confirmLive"),
            ({"id": "DEMO-W01", "confirmLive": "DEMO-W01"}, "没有登记为流程"),
            ({"id": READ}, "环境没有启动"),
        ):
            with self.subTest(body=body):
                status, payload = self.run_flow(**body)
                self.assertEqual(status, 400, payload)
                self.assertIn(reason, payload["error"])
        self.assertEqual(
            self.send("/api/run", {"mode": "live", "confirmLive": "all", "flow": {"subject": "A"}})[0], 400
        )
        with patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "0"}):
            self.assertEqual(self.run_flow()[0], 400)
        self.assertEqual((self.walked, self.shelf), ([], set()))

    def test_same_request_with_other_stepwise_is_a_conflict(self):
        first = self.run_flow(stepwise=False)
        self.finish(first)
        self.assertEqual(self.job_of(self.run_flow(stepwise=False)), self.job_of(first))
        self.assertEqual(self.run_flow(stepwise=True)[0], 409)
        self.assertEqual(len(self.walked), 2)

    def test_failed_step_is_saved_and_later_steps_are_not_executed(self):
        def broken():
            raise AssertionError("不对")

        self.hooks["借"] = broken
        job = self.finish(self.run_flow())
        self.assertEqual(
            (job["status"], self.statuses(job["result"])[1:]),
            ("failed", [("借", "failed", True), ("还", "incomplete", False)]),
        )

    def test_batch_without_subject_reports_not_executed(self):
        self.catalog.pop("DEMO-W01")
        with patch.object(server.cat, "_ALL", [self.catalog[FLOW]]):
            result = self.send("/api/run", {"mode": "live", "confirmLive": "all", "requestId": "batch-1"})[1]["data"]
        self.assertEqual(result["cases"][0]["status"], "incomplete")
        self.assertIs(result["cases"][0]["subs"][0]["executed"], False)
        self.assertEqual(self.walked, [])


class StepwiseRouteTests(FlowBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.stop_all)

    def stop_all(self):
        for job in self.store.executing(("catalog-case", "flow-prepare")):
            self.store.cancel(job["id"])
            self.until(lambda job=job: self.store.get(job["id"])["status"] in jobs.TERMINAL)

    def step(self, job, action="next", **extra):
        return self.send("/api/flows/step", {"job": job, "action": action, "requestId": "press", **extra})

    def test_waits_before_each_step_shows_progress_and_finishes(self):
        response = self.run_flow(stepwise=True)
        job = self.job_of(response)
        view = self.waiting(job, "借")
        self.assertEqual((view["stepwise"], view["hasEvidence"], self.walked, self.shelf), (True, True, [], {"card"}))
        self.assertEqual(
            [(step["label"], step["status"]) for step in view["steps"]],
            [("准备数据card", "passed"), ("借", "incomplete"), ("还", "incomplete")],
        )
        self.assertAlmostEqual(self.store.get(job)["deadline_at"] - self.store.get(job)["created_at"], 7200, delta=1)
        self.assertEqual(self.step(job)[0], 200)
        self.waiting(job, "还")
        self.assertEqual([title for title, *_rest in self.walked], ["借"])
        self.assertEqual(self.step(job, "rest")[0], 200)
        self.assertEqual(self.finish(response)["status"], "done")
        self.assertEqual((self.live(job)[0], self.step(job)[0]), (404, 404))

    def test_rest_never_waits_again_and_not_waiting_is_a_conflict(self):
        entered, release = threading.Event(), threading.Event()
        self.hooks["借"] = lambda: (entered.set(), release.wait(5)) and None
        response = self.run_flow(stepwise=True)
        job = self.job_of(response)
        self.waiting(job, "借")
        self.assertEqual(self.step(job, "rest")[0], 200)
        self.assertTrue(entered.wait(5))
        self.assertEqual(self.step(job)[0], 409)
        view = self.live(job)[1]["data"]
        self.assertEqual((view["waiting"], view["stepwise"], view["steps"][1]["running"]), (None, False, True))
        release.set()
        self.assertEqual(self.finish(response)["status"], "done")

    def test_two_pages_only_move_one_step(self):
        job = self.job_of(self.run_flow(stepwise=True))
        turn = self.waiting(job, "借")["waiting"]["turn"]
        self.assertEqual(self.step(job, turn=turn)[0], 200)
        self.waiting(job, "还")
        self.assertEqual(self.step(job, turn=turn)[0], 409)
        self.assertEqual([title for title, *_rest in self.walked], ["借"])

    def stopped(self, response, stop, expected):
        job = self.job_of(response)
        self.waiting(job, "借")
        stop(job)
        finished = self.finish(response)
        self.assertEqual(finished["status"], expected)
        self.assertEqual(
            self.statuses(finished["result"]),
            [("准备数据card", "passed", True), ("借", "incomplete", False), ("还", "incomplete", False)],
        )
        self.assertEqual(self.walked, [])
        self.assertIsNone(stepping.find(job))
        self.assertEqual(self.evidence_store.case_result(1)["status"], "incomplete")

    def test_cancel_while_waiting(self):
        self.stopped(
            self.run_flow(stepwise=True),
            lambda job: self.assertEqual(self.send("/api/execution/cancel", {"id": job})[0], 200),
            "cancelled",
        )

    def test_timeout_while_waiting(self):
        self.stopped(self.run_flow(stepwise=True, timeoutSeconds=1), lambda job: None, "timed_out")

    def test_panel_shutdown_while_waiting(self):
        # begin_shutdown 之后检查点一律按取消处理；这里只换进程标记，不关闭共用的执行器。
        with patch.object(jobs, "_SHUTTING_DOWN_PID", None):
            self.stopped(
                self.run_flow(stepwise=True), lambda job: setattr(jobs, "_SHUTTING_DOWN_PID", os.getpid()), "cancelled"
            )

    def test_waiting_flow_occupies_its_subject(self):
        self.job_of(self.run_flow(stepwise=True))
        self.until(lambda: "card" in self.shelf)
        busy = self.finish(self.run_flow("run-2"))
        self.assertEqual((busy["status"], self.statuses(busy["result"])[0][2]), ("incomplete", False))
        self.assertEqual(self.finish(self.prepare())["status"], "incomplete")

    def test_queued_job_is_not_reported_as_ended(self):
        job, _created = self.store.create(
            kind="catalog-case", metadata={"executionTarget": {"caseIds": [FLOW], "stepwise": True}}
        )
        self.assertEqual(
            self.live(job["id"]),
            (200, {"ok": True, "data": {"steps": [], "waiting": None, "stepwise": True, "hasEvidence": False}}),
        )

    def test_unknown_job_and_bad_step_requests(self):
        self.assertEqual((self.live("没有")[0], self.step("没有")[0]), (404, 404))
        self.assertEqual(self.get("/api/flows/live")[0], 400)
        for body in (
            {"job": "x"},
            {"job": "x", "action": "back"},
            {"job": 1, "action": "next"},
            {"job": "x", "action": "next", "more": 1},
        ):
            self.assertEqual(self.send("/api/flows/step", body)[0], 400, body)

    def test_live_steps_and_evidence_are_redacted(self):
        self.hooks["借"] = lambda: "Bearer abcdefghijklmnop"
        self.extension.payload = {
            "items": [{"sequence": 1, "path": "/x", "request": {"password": "p", "name": "n"}}],
            "skippedLines": 0,
        }
        job = self.job_of(self.run_flow(stepwise=True))
        self.waiting(job, "借")
        self.step(job)
        view = self.waiting(job, "还")
        self.assertEqual(view["steps"][1]["detail"], "Bearer [redacted]")
        status, payload = self.get("/api/flows/live-evidence?job=%s&step=S02" % job)
        self.assertEqual((status, payload["data"]["items"][0]["request"]), (200, {"name": "n"}))
        self.assertEqual(set(payload["data"]), {"step", "items", "truncated", "skippedLines"})
        self.assertEqual(self.get("/api/flows/live-evidence?job=%s&step=../S02" % job)[0], 400)
        for reference, reason in (("../../etc", "没有留存"), (None, "还没有留存"), ("runs/two", "已清理")):
            stepping.find(job).evidence(reference)
            status, payload = self.get("/api/flows/live-evidence?job=%s&step=S02" % job)
            self.assertEqual((status, reason in payload["error"]), (404, True), payload)

    def test_broken_display_does_not_fail_the_flow(self):
        with (
            patch.object(stepping, "dict", side_effect=RuntimeError("显示坏了"), create=True),
            self.assertLogs("flow_kit.stepping"),
        ):
            self.assertEqual(self.finish(self.run_flow())["status"], "done")


class PrepareRouteTests(FlowBase):
    def test_prepares_in_order_with_progress(self):
        entered, release = threading.Event(), threading.Event()
        self.hooks["book"] = lambda: (entered.set(), release.wait(5))
        response = self.prepare()
        self.assertTrue(entered.wait(5))
        items = self.get("/api/execution/job?id=" + self.job_of(response))[1]["data"]["progress"]["items"]
        self.assertEqual([(row["id"], row["status"]) for row in items], [("card", "done"), ("book", "running")])
        release.set()
        job = self.finish(response)
        self.assertEqual(
            (job["kind"], job["status"], job["result"]["ok"], self.shelf),
            ("flow-prepare", "done", True, {"card", "book"}),
        )

    def test_selected_items_and_repeat_request(self):
        first = self.prepare(items=["card"])
        self.assertEqual([row["id"] for row in self.finish(first)["result"]["items"]], ["card"])
        self.assertEqual(self.job_of(self.prepare(items=["card"])), self.job_of(first))
        self.assertEqual(self.prepare()[0], 409)

    def test_failure_and_cancel(self):
        def broken():
            raise OSError("写不进去")

        self.hooks["card"] = broken
        job = self.finish(self.prepare())
        self.assertEqual(
            (job["status"], [row["status"] for row in job["result"]["items"]]), ("failed", ["failed", "skipped"])
        )
        self.hooks["card"] = lambda: self.store.cancel(self.store.executing(("flow-prepare",))[0]["id"])
        job = self.finish(self.prepare("prepare-2"))
        self.assertEqual(
            (job["status"], [row["status"] for row in job["result"]["items"]]), ("cancelled", ["done", "skipped"])
        )

    def test_gates_and_bad_requests(self):
        for body in (
            {"confirmLive": "B"},
            {"confirmLive": True},
            {"subject": "Z", "confirmLive": "Z"},
            {"items": []},
            {"items": ["没有"]},
            {"more": 1},
            {"requestId": None},
        ):
            with self.subTest(body=body):
                given = {"subject": "A", "confirmLive": "A", "requestId": "bad", **body}
                self.assertEqual(
                    self.send("/api/flows/prepare", {key: value for key, value in given.items() if value is not None})[
                        0
                    ],
                    400,
                )
        with patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "0"}):
            self.assertEqual(self.prepare()[0], 403)
        self.registry.isolated = lambda: False
        self.assertEqual(self.prepare()[0], 409)
        self.assertEqual(self.shelf, set())


class EnvironmentRouteTests(FlowBase):
    def switch(self, action, **body):
        return self.send("/api/flows/environment", {"action": action, "confirm": action, "requestId": "press", **body})

    def test_repeated_presses_start_and_stop_once(self):
        self.assertEqual([self.switch("start")[1]["data"]["state"] for _ in range(2)], ["starting"] * 2)
        self.assertEqual(self.switch("stop")[0], 409)
        self.sandbox.state = "running"
        self.assertEqual(self.switch("start")[1]["data"]["state"], "running")
        self.assertEqual([self.switch("stop")[1]["data"]["state"] for _ in range(2)], ["stopping"] * 2)
        self.sandbox.state = "stopped"
        self.assertEqual(self.switch("stop")[1]["data"]["state"], "stopped")
        self.assertEqual(self.sandbox.calls, ["start", "stop"])

    def test_concurrent_presses_start_once(self):
        original = self.sandbox.start
        self.sandbox.start = lambda: (time.sleep(0.05), original())
        presses = [threading.Thread(target=self.switch, args=("start",)) for _ in range(4)]
        [press.start() for press in presses]
        [press.join(5) for press in presses]
        self.assertEqual(self.sandbox.calls, ["start"])

    def test_gates_and_failures(self):
        for action, body in (
            ("start", {"confirm": "stop"}),
            ("start", {"confirm": True}),
            ("restart", {}),
            ("start", {"more": 1}),
        ):
            self.assertEqual(self.switch(action, **body)[0], 400)
        with patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "0"}):
            self.assertEqual(self.switch("start")[0], 403)
        self.assertEqual(self.sandbox.calls, [])
        self.sandbox.error = RuntimeError("端口被占用")
        status, payload = self.switch("start")
        self.assertEqual((status, "端口被占用" in payload["error"]), (409, True))
        self.registry.environment = None
        self.assertEqual((self.get("/api/flows/environment")[0], self.switch("start")[0]), (404, 404))


class WriteSwitchTests(PanelCase):
    """目录扩展确认是隔离环境时，只放行逐条开关，不放行没有资源范围的写入。"""

    def setUp(self):
        super().setUp()
        patch.stopall()  # 需要真实的写开关

    def guard(self, answer, **case):
        def probe():
            if isinstance(answer, Exception):
                raise answer
            return answer

        with (
            patch.object(server.cat, "CATALOG_EXTENSIONS", [("demo", SimpleNamespace(isolated_environment=probe))]),
            patch.dict(os.environ, clear=True),
        ):
            return server.cat._case_write_guard({"id": "DEMO-W01", **case})

    def test_only_strict_true_opens_the_case_switch(self):
        self.assertIsNone(self.guard(True, requires_write_opt_in=True))
        for answer in (False, None, 1, "true", [1]):
            self.assertIsNotNone(self.guard(answer, requires_write_opt_in=True), answer)
        with self.assertLogs("catalog", level="WARNING"):
            self.assertIsNotNone(self.guard(OSError("断开"), requires_write_opt_in=True))

    def test_unscoped_writes_stay_closed(self):
        self.assertIsNotNone(self.guard(True, requires_unscoped_write_opt_in=True))
        self.assertIsNotNone(self.guard(True, requires_unscoped_write_opt_in=True, requires_write_opt_in=True))


@LOOPBACK
class ExampleTests(unittest.TestCase):
    """真实启动示例面板，只靠示例 Pack 的登记走完整条流程。"""

    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.port = probe.getsockname()[1]
        environment = {
            **os.environ,
            "PLATFORM_ENV_FILE": "/dev/null",
            "PLATFORM_PACKS_ROOT": str(ROOT / "examples/flow_steps/packs"),
            "PLATFORM_PACKS": "flow_demo",
            "PLATFORM_PACK_DATA_DIR": directory.name + "/data",
            "PLATFORM_ARTIFACT_ROOT": directory.name + "/artifacts",
            "PLATFORM_ALLOW_LIVE": "1",
            "PLATFORM_PANEL_PORT": str(cls.port),
        }
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "test-platform/server.py")],
            cwd=ROOT,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.addClassCleanup(process.wait, 15)
        cls.addClassCleanup(process.terminate)
        cls.token = ""
        deadline = time.monotonic() + 20
        while not cls.token:
            try:
                cls.token = cls.request("GET", "/api/session")["token"]
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    @classmethod
    def request(cls, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        headers = {"X-TestDock-Token": cls.token, "Content-Type": "application/json"}
        try:
            connection.request(method, path, body=body and json.dumps(body).encode(), headers=headers)
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()

    def data(self, method, path, body=None):
        payload = self.request(method, path, body)
        self.assertTrue(payload["ok"], payload)
        return payload.get("data")

    def until(self, read, ready):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = read()
            if ready(value):
                return value
            time.sleep(0.02)
        self.fail("等待超时：%r" % (value,))

    def finish(self, job):
        return self.until(
            lambda: self.data("GET", "/api/execution/job?id=" + job), lambda row: row["status"] in jobs.TERMINAL
        )

    def waiting(self, job, title):
        def ready(payload):
            return payload["ok"] and (payload["data"]["waiting"] or {}).get("title") == title

        return self.until(lambda: self.request("GET", "/api/flows/live?job=" + job), ready)["data"]

    def run_case(self, case_id, request_id, stepwise=False, **flow):
        body = {"id": case_id, "background": True, "requestId": request_id, "confirmLive": case_id}
        return self.data("POST", "/api/run-case", {**body, "stepwise": stepwise, "flow": flow})["executionId"]

    def statuses(self, subject):
        return [row["status"] for row in self.data("GET", "/api/flows/data?subject=" + subject)["items"]]

    def last_case(self, job):
        run = self.data("GET", "/api/history/steps?id=%d" % job["result"]["runId"])
        return run["cases"][0]

    def test_prepare_step_read_evidence_rerun_and_cancel(self):
        overview = self.data("GET", "/api/flows")
        flows = [flow["id"] for group in overview["groups"] for flow in group["flows"]]
        self.assertEqual(flows, ["FLOW-F01", "FLOW-R01", "FLOW-W01"])
        self.assertEqual((self.statuses("S1"), self.statuses("S3")), (["ready"] * 2, ["missing"] * 2))
        body = {"subject": "S3", "confirmLive": "S3", "requestId": "prepare"}
        prepared = self.finish(self.data("POST", "/api/flows/prepare", body)["executionId"])
        self.assertEqual([row["status"] for row in prepared["progress"]["items"]], ["done", "done"])
        self.assertEqual(self.statuses("S3"), ["ready"] * 2)

        params = {"amount": "20.10", "channel": "card"}
        job = self.run_case("FLOW-F01", "steps", stepwise=True, subject="S3", params=params)
        for title in ("下单", "付款", "对账"):
            turn = self.waiting(job, title)["waiting"]["turn"]
            self.data("POST", "/api/flows/step", {"job": job, "action": "next", "turn": turn})
        done = self.finish(job)
        self.assertEqual(done["status"], "done", done)
        row = self.last_case(done)
        self.assertEqual([sub["kind"] for sub in row["subs"]], ["setup", "setup", "step", "step", "step"])
        paid = "/api/history/step-evidence?caseResultId=%d&step=%s" % (row["caseResultId"], row["subs"][3]["stepId"])
        item = self.data("GET", paid)["items"][0]
        self.assertEqual((item["request"], item["response"]["amount"]), ({"channel": "card"}, "20.10"))
        view = self.data("GET", "/api/flows/records?id=" + job)
        self.assertEqual((view["headline"], view["actual"]), ("通过，和预期一致", "订单 已付款 1 笔"))
        self.assertEqual(
            view["cards"][0]["rows"][1:], [{"label": "金额", "value": "20.10"}, {"label": "付款方式", "value": "刷卡"}]
        )

        again = {"caseResultId": row["caseResultId"], "requestId": "again", "confirmLive": "FLOW-F01"}
        rerun = self.finish(self.data("POST", "/api/history/rerun", again)["executionId"])
        self.assertEqual(rerun["status"], "done", rerun)
        options = rerun["result"]["executionMetadata"]["executionOptions"]
        self.assertEqual(options, {"flow_demo": {"flow": {"subject": "S3", "params": params}}})

        job = self.run_case("FLOW-F01", "cancel", stepwise=True, subject="S1")
        self.waiting(job, "下单")
        self.data("POST", "/api/execution/cancel", {"id": job})
        stopped = self.finish(job)
        self.assertEqual(stopped["status"], "cancelled")
        self.assertEqual(
            [sub.get("executed", True) for sub in self.last_case(stopped)["subs"]], [True] * 2 + [False] * 3
        )

    def test_adopted_case_uses_the_chosen_shop_and_can_be_stepped(self):
        job = self.run_case("FLOW-W01", "adopted", stepwise=True, subject="S2")
        self.waiting(job, "创建订单")
        self.data("POST", "/api/flows/step", {"job": job, "action": "next"})
        self.waiting(job, "支付订单")
        item = self.data("GET", "/api/flows/live-evidence?step=S01&job=" + job)["items"][0]
        self.assertEqual(item["response"]["shop"], "S2")
        self.data("POST", "/api/flows/step", {"job": job, "action": "rest"})
        self.assertEqual(self.finish(job)["status"], "done")
        plain = self.finish(self.run_case("FLOW-R01", "readonly", subject="S1"))
        self.assertEqual(plain["status"], "done")

    def test_environment_card_starts_and_stops(self):
        for action, moving, settled in (("start", "starting", "running"), ("stop", "stopping", "stopped")):
            view = self.data("POST", "/api/flows/environment", {"action": action, "confirm": action})
            self.assertEqual(view["state"], moving)
            self.until(lambda: self.data("GET", "/api/flows/environment")["state"], settled.__eq__)


@LOOPBACK
class SessionProtectionTests(FlowBase):
    def test_every_route_needs_the_session_token(self):
        httpd = server.PanelHTTPServer(("127.0.0.1", 0), server.H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def request(method, path, body, token):
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            try:
                connection.request(
                    method,
                    path,
                    body=body and json.dumps(body).encode(),
                    headers={"X-TestDock-Token": token, "Content-Type": "application/json"},
                )
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        start = {"action": "start", "confirm": "start"}
        routes = (
            ("GET", "/api/flows", None),
            ("GET", "/api/flows/data?subject=A", None),
            ("GET", "/api/flows/environment", None),
            ("GET", "/api/flows/live?job=x", None),
            ("GET", "/api/flows/live-evidence?job=x&step=S01", None),
            ("POST", "/api/flows/prepare", {"subject": "A", "confirmLive": "A", "requestId": "r"}),
            ("POST", "/api/flows/step", {"job": "x", "action": "next"}),
            ("POST", "/api/flows/environment", start),
        )
        for method, path, body in routes:
            self.assertEqual(request(method, path, body, "")[0], 403, path)
        self.assertEqual((self.shelf, self.sandbox.calls), (set(), []))
        statuses = [request(method, path, body, httpd.session_token)[0] for method, path, body in routes]
        self.assertEqual(statuses, [200, 200, 200, 404, 404, 200, 404, 200])
        self.until(lambda: self.shelf == {"card", "book"})


if __name__ == "__main__":
    unittest.main()
