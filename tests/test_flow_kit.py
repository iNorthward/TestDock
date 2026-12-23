"""通用流程：登记校验、参数、数据准备、步骤记录与逐步执行。全部是虚构数据，不启动服务。"""

import importlib
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import _platform_paths
from flow_kit import (
    Adopted,
    Amount,
    Card,
    Choice,
    DataItem,
    Flow,
    Integer,
    Missing,
    Ready,
    Registry,
    Review,
    Step,
    Subjects,
    Text,
    discover,
    host,
    records,
    stepping,
)
from flow_kit.recorder import StepRecorder

ROOT = Path(__file__).resolve().parents[1]


class Stop(RuntimeError):
    """测试用的取消信号。"""


class Unfinished(RuntimeError):
    pass


def idle(*_args):
    """什么都不做的步骤。"""


PEOPLE = Subjects("读者", lambda: [{"id": "A", "name": "甲", "tag": "常用"}, {"id": "B", "name": "乙"}], lambda: "A")


@contextmanager
def open_context(subject, params, recorder):
    yield SimpleNamespace(
        subject=subject, params=params, state={}, unfinished=lambda error: isinstance(error, Unfinished)
    )


def item(name, state, needs=(), prepare=True, log=None):
    """state 里有 name 就算已具备；prepare 把它放进去。"""

    def make(subject):
        (log if log is not None else []).append(name)
        state.add(name)
        return "已放好" + name

    return DataItem(
        name,
        "数据" + name,
        lambda subject: Ready("在") if name in state else Missing("没有"),
        make if prepare is True else prepare,
        needs,
    )


def flow(*steps, **extra):
    return Flow("F1", "借书", "借阅", [Step(title, call) for title, call in steps], **extra)


def registry(flows, data=(), **extra):
    return Registry(flows, data, PEOPLE, open_context=open_context, **extra)


def fail(error):
    def call(ctx):
        raise error

    return call


def wait_for(ready, message="等待超时"):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        value = ready()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError(message)


class HostCase(unittest.TestCase):
    def setUp(self):
        self.checks = []
        for name, value in (
            ("signals", (Stop,)),
            ("checkpoint", lambda: [check() for check in self.checks]),
            ("lock", host.lock),
        ):
            mock = patch.object(host, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def statuses(self, result):
        return [
            (sub["stepId"], sub["kind"], sub["label"], sub["status"], sub.get("executed", True))
            for sub in result["subs"]
        ]


class RegistrationTests(unittest.TestCase):
    def test_missing_or_circular_needs_are_rejected_when_loading(self):
        with self.assertRaisesRegex(ValueError, "不存在：没有这项"):
            registry([flow(("一", idle), needs=["没有这项"])])
        with self.assertRaisesRegex(ValueError, "数据项 甲 需要的数据项不存在"):
            registry([], [item("甲", set(), ["乙"])])
        with self.assertRaisesRegex(ValueError, "循环依赖：甲 → 乙 → 甲"):
            registry([], [item("甲", set(), ["乙"]), item("乙", set(), ["甲"])])

    def test_duplicate_identifiers_are_rejected(self):
        one = flow(("一", idle))
        with self.assertRaisesRegex(ValueError, "流程编号重复：F1"):
            registry([one, Adopted("F1", "借阅")])
        with self.assertRaisesRegex(ValueError, "数据项编号重复"):
            registry([], [item("甲", set()), item("甲", set())])
        with self.assertRaisesRegex(ValueError, "params 有重复"):
            flow(("一", idle), params=[Text("a", "甲", "x"), Text("a", "乙", "x")])

    def test_broken_registrations_are_rejected(self):
        for build in (
            lambda: Flow("F", "名", "组", []),
            lambda: Step("", idle),
            lambda: Step("一", None),
            lambda: Amount("a", "数", 1),
            lambda: Amount("a", "数", "0.00"),
            lambda: Integer("a", "数", True, 0, 1),
            lambda: Choice("a", "选", [("x", "甲")], "y"),
            lambda: Choice("a", "选", [], "y"),
            lambda: registry(["不是流程"]),
            lambda: Registry([flow(("一", idle))], [], PEOPLE),
        ):
            with self.assertRaises(ValueError):
                build()

    def write_package(self, **modules):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        name = "flow_kit_sample_%d" % id(temporary)
        package = Path(temporary.name) / name
        package.mkdir()
        for module, source in {"__init__": "", **modules}.items():
            (package / (module + ".py")).write_text(source, encoding="utf-8")
        importlib.invalidate_caches()
        sys.path.insert(0, temporary.name)
        self.addCleanup(sys.path.remove, temporary.name)
        return name

    def test_discover_collects_by_file_name_and_reports_duplicates(self):
        source = "from flow_kit import Adopted\nFLOWS = [Adopted('%s', '组')]\n"
        package = self.write_package(b=source % "2", a=source % "1", helper="VALUE = 1\n")
        self.assertEqual([found.id for found in discover(package)], ["1", "2"])
        with self.assertRaisesRegex(ValueError, "流程编号重复：1（a 和 b）"):
            discover(self.write_package(a=source % "1", b=source % "1"))

    def test_catalog_rows_only_cover_new_flows(self):
        rows = registry(
            [
                flow(("一", idle), timeout=60),
                Adopted("OLD", "旧"),
                Flow("F2", "查书", "借阅", [Step("一", idle)], writes=False),
            ]
        ).catalog("suite-1")
        self.assertEqual(
            [(row["id"], row["mode"], row["flow"], row["suite"], row.get("timeoutSeconds")) for row in rows],
            [("F1", "live", True, "suite-1", 60), ("F2", "safe", True, "suite-1", None)],
        )
        for row in rows:
            self.assertLessEqual({"id", "suite", "group", "desc", "mode", "expected"}, set(row))


class OptionTests(unittest.TestCase):
    def setUp(self):
        self.registry = registry(
            [
                flow(
                    ("一", idle),
                    params=[
                        Text("note", "备注", required=False, max_length=3),
                        Amount("price", "价格", "1.00", maximum="100"),
                        Integer("count", "数量", 1, 1, 5),
                        Choice("way", "方式", [("x", "甲"), ("y", "乙")], "x"),
                    ],
                )
            ]
        )

    def options(self, params=None, subject="A", **extra):
        given = {"subject": subject, **({} if params is None else {"params": params}), **extra}
        return self.registry.options({"id": "F1", "flow": given})

    def test_defaults_are_filled_and_result_is_stable(self):
        first = self.options({"price": "12.50"})
        self.assertEqual(first, {"subject": "A", "params": {"note": "", "price": "12.50", "count": 1, "way": "x"}})
        self.assertEqual(self.registry.options({"id": "F1", "flow": first}), first)
        self.assertIsNone(self.registry.options({"id": "F1"}))

    def test_amount_accepts_only_plain_decimal_strings_in_range(self):
        for value in (
            12.5,
            12,
            True,
            None,
            "1e2",
            "1E+2",
            "1.001",
            "0.00",
            "100.01",
            "-1",
            "+1",
            " 1",
            "1 ",
            "01",
            ".5",
            "1.",
            "NaN",
            "Infinity",
            "",
            "１",
            "1\n",
            "1" * 80,
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.options({"price": value})
        for value in ("0.01", "100", "100.00", "7.5"):
            self.assertEqual(self.options({"price": value})["params"]["price"], value)

    def test_other_types_are_strict(self):
        for params in (
            {"count": "1"},
            {"count": 1.0},
            {"count": True},
            {"count": 0},
            {"count": 6},
            {"way": "z"},
            {"way": 1},
            {"note": 1},
            {"note": "四个字了"},
            {"note": None},
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.options(params)

    def test_extra_fields_and_unknown_subject_are_rejected(self):
        for call, reason in (
            (lambda: self.options({"other": 1}), "没有这些参数：other"),
            (lambda: self.options({}, more=1), "只接受 subject 和 params"),
            (lambda: self.options([]), "必须是对象"),
            (lambda: self.options({}, subject="Z"), "所选读者不存在：Z"),
            (lambda: self.options({}, subject=1), "请选择读者"),
            (lambda: self.registry.options({"id": "F1", "flow": None}), "只接受 subject 和 params"),
            (lambda: self.registry.options({"id": "OTHER", "flow": {"subject": "A"}}), "没有登记为流程"),
        ):
            with self.assertRaisesRegex(ValueError, reason):
                call()


class OverviewTests(unittest.TestCase):
    def test_groups_names_and_blocked_reasons(self):
        environment = SimpleNamespace(
            status=lambda: {"state": "running"}, capabilities=lambda: {"net": None, "mail": "没有邮箱"}
        )
        flows = [
            flow(("一", idle), requires=["net"]),
            Adopted("OLD", "借阅", steps=["甲"], requires=["mail", "disk"]),
            Adopted("GONE", "其他"),
        ]
        view = registry(flows, environment=environment).overview(
            lambda case_id: {"desc": "旧案例", "mode": "safe"} if case_id == "OLD" else None,
            lambda case: case["mode"] == "live",
        )
        first, old, gone = [found for group in view["groups"] for found in group["flows"]]
        self.assertEqual([group["name"] for group in view["groups"]], ["借阅", "其他"])
        self.assertEqual((first["blocked"], first["writes"], first["steps"]), (None, True, ["一"]))
        self.assertEqual(
            (old["name"], old["writes"], old["blocked"]), ("旧案例", False, "没有邮箱；当前环境没有提供“disk”")
        )
        self.assertIn("不在当前目录里", gone["blocked"])
        self.assertEqual(view["subject"]["default"], "A")
        self.assertEqual((view["environment"]["state"], view["environment"]["canStop"]), ("running", False))

    def test_only_a_strict_true_counts_as_isolated(self):
        def broken():
            raise OSError("断开")

        for isolated in (lambda: False, lambda: 1, lambda: "True", broken):
            found = registry(
                [flow(("一", idle)), Flow("F2", "查", "组", [Step("一", idle)], writes=False)], isolated=isolated
            )
            self.assertIn("隔离环境", found.blocked("F1"))
            self.assertIsNone(found.blocked("F2"))
        self.assertIsNone(registry([flow(("一", idle))], isolated=lambda: True).blocked("F1"))

    def test_lookup_failures_are_shown_instead_of_breaking_the_page(self):
        def broken():
            raise OSError("断开")

        view = Registry(
            [Adopted("OLD", "组", requires=["net"])],
            [],
            Subjects("读者", broken),
            SimpleNamespace(status=broken, capabilities=broken),
        ).overview(lambda _id: {"desc": "旧"})
        self.assertEqual((view["subject"]["items"], view["environment"]["state"]), ([], "failed"))
        self.assertIn("断开", view["subject"]["error"])
        self.assertIn("断开", view["groups"][0]["flows"][0]["blocked"])


class DataTests(HostCase):
    def prepare(self, data, items=None, seen=None):
        return registry([], data).prepare(
            "A", items, on_change=lambda rows: seen.append(rows) if seen is not None else None
        )

    def rows(self, result):
        return {row["id"]: row["status"] for row in result["items"]}

    def test_dependencies_first_and_ready_items_are_skipped(self):
        state, log, seen = {"乙"}, [], []
        data = [item("丙", state, ["甲", "乙"], log=log), item("甲", state, log=log), item("乙", state, log=log)]
        result = self.prepare(data, seen=seen)
        self.assertEqual((result["ok"], log), (True, ["甲", "丙"]))
        self.assertEqual(
            [(row["id"], row["status"]) for row in result["items"]], [("甲", "done"), ("乙", "ready"), ("丙", "done")]
        )
        self.assertEqual([row["status"] for row in seen[0]], ["running", "pending", "pending"])
        self.assertEqual(self.prepare(data)["status"], "passed")
        self.assertEqual(log, ["甲", "丙"])

    def test_selected_item_brings_its_dependencies_only(self):
        state = set()
        data = [item("甲", state), item("乙", state, ["甲"]), item("丙", state)]
        self.assertEqual(self.rows(self.prepare(data, ["乙"])), {"甲": "done", "乙": "done"})
        for items in ([], "乙", [1], ["没有"]):
            with self.assertRaises(ValueError):
                self.prepare(data, items)

    def test_failed_item_blocks_dependents_and_the_rest_continue(self):
        state = set()
        data = [
            item("甲", state, prepare=fail(OSError("写不进去"))),
            item("乙", state, ["甲"]),
            item("丙", state, ["乙"]),
            item("丁", state),
        ]
        result = self.prepare(data)
        self.assertEqual(
            (result["ok"], self.rows(result)), (False, {"甲": "failed", "乙": "skipped", "丙": "skipped", "丁": "done"})
        )
        self.assertIn("写不进去", result["items"][0]["detail"])
        gap = OSError("服务没有启动")
        gap.case_status = "incomplete"
        self.assertEqual(self.prepare([item("甲", set(), prepare=fail(gap))])["status"], "incomplete")
        self.assertEqual(state, {"丁"})

    def test_check_error_is_unknown_and_never_prepared(self):
        log = []
        broken = DataItem("甲", "数据甲", fail(OSError("连不上")), log.append)
        found = registry([], [broken, DataItem("乙", "数据乙", lambda subject: True, log.append)])
        self.assertEqual([row["status"] for row in found.data_status("A")["items"]], ["unknown", "unknown"])
        self.assertIn("连不上", found.data_status("A")["items"][0]["detail"])
        result = found.prepare("A")
        self.assertEqual(
            (result["ok"], result["status"], self.rows(result)),
            (None, "incomplete", {"甲": "unknown", "乙": "unknown"}),
        )
        self.assertEqual(log, [])

    def test_item_without_prepare_and_ineffective_prepare(self):
        result = self.prepare(
            [
                item("甲", set(), prepare=None),
                DataItem("乙", "数据乙", lambda subject: Missing("还是没有"), lambda subject: ""),
            ]
        )
        self.assertEqual((result["ok"], self.rows(result)), (False, {"甲": "missing", "乙": "failed"}))

    def test_cancel_stops_and_keeps_what_was_done(self):
        state = set()
        self.checks.append(lambda: "甲" in state and fail(Stop("取消"))(None))
        with self.assertRaises(Stop) as caught:
            self.prepare([item("甲", state), item("乙", state)])
        self.assertEqual(self.rows(caught.exception.partial_result), {"甲": "done", "乙": "skipped"})
        self.checks.clear()
        with self.assertRaises(Stop) as caught:
            self.prepare([item("丙", state, prepare=fail(Stop("取消"))), item("丁", state)])
        self.assertEqual(self.rows(caught.exception.partial_result), {"丙": "unknown", "丁": "skipped"})

    def test_unknown_subject(self):
        with self.assertRaisesRegex(ValueError, "不存在"):
            registry([]).data_status("Z")


class RunTests(HostCase):
    def run_flow(self, *steps, data=(), params=None, extra=None, **options):
        found = registry([flow(*steps, **options)], data, **(extra or {}))
        return found.run("F1", {"subject": "A", "params": params or {}})

    def test_prepares_then_walks_and_keeps_notes(self):
        def borrow(ctx):
            ctx.state["book"] = ctx.subject
            return "借到了"

        state = {"乙"}
        result = self.run_flow(
            ("借", borrow),
            ("还", lambda ctx: ctx.state["book"]),
            data=[item("甲", state), item("乙", state, ["甲"])],
            needs=["乙"],
        )
        self.assertEqual(
            self.statuses(result),
            [
                ("S01", "setup", "准备数据甲", "passed", True),
                ("S02", "setup", "准备数据乙", "passed", True),
                ("S03", "step", "借", "passed", True),
                ("S04", "step", "还", "passed", True),
            ],
        )
        self.assertEqual([sub["detail"] for sub in result["subs"]], ["已放好甲", "在", "借到了", "A"])
        self.assertEqual((result["id"], result["ok"], result["status"]), ("F1", True, "passed"))

    def test_failed_unfinished_and_crashed_steps(self):
        for error, status, ok in (
            (AssertionError("不对"), "failed", False),
            (KeyError("x"), "failed", False),
            (Unfinished("不知道"), "incomplete", None),
        ):
            with self.subTest(type(error).__name__):
                result = self.run_flow(("一", idle), ("二", fail(error)), ("三", idle))
                self.assertEqual((result["ok"], result["status"]), (ok, status))
                self.assertEqual(
                    [(sub["status"], sub.get("executed", True)) for sub in result["subs"]],
                    [("passed", True), (status, True), ("incomplete", False)],
                )

    def test_failed_preparation_runs_no_step(self):
        for data, status in (
            (item("甲", set(), prepare=fail(OSError("坏"))), "failed"),
            (DataItem("甲", "甲", fail(OSError("坏")), idle), "incomplete"),
        ):
            walked = []
            result = self.run_flow(("一", walked.append), data=[data], needs=["甲"])
            self.assertEqual((result["status"], walked), (status, []))
            self.assertEqual(self.statuses(result)[1], ("S02", "step", "一", "incomplete", False))

    def test_context_failure_is_visible(self):
        found = Registry([flow(("一", idle))], [], PEOPLE, open_context=lambda *args: fail(OSError("打不开"))(None))
        result = found.run("F1", {"subject": "A"})
        self.assertEqual(result["status"], "failed")
        self.assertIn("打不开", result["subs"][0]["detail"])
        self.assertIs(result["subs"][1]["executed"], False)

    def test_signal_carries_partial_result(self):
        with self.assertRaises(Stop) as caught:
            self.run_flow(("一", idle), ("二", fail(Stop("取消"))), ("三", idle))
        self.assertEqual(
            [(sub["status"], sub.get("executed", True)) for sub in caught.exception.partial_result["subs"]],
            [("passed", True), ("incomplete", True), ("incomplete", False)],
        )

    def test_cancel_between_steps_leaves_the_next_step_not_executed(self):
        walked = []
        self.checks.append(lambda: walked and fail(Stop("取消"))(None))
        with self.assertRaises(Stop) as caught:
            self.run_flow(("一", walked.append), ("二", walked.append))
        self.assertEqual(
            [
                (sub["label"], sub["status"], sub.get("executed", True))
                for sub in caught.exception.partial_result["subs"]
            ],
            [("一", "passed", True), ("二", "incomplete", False)],
        )

    def test_context_cleanup_steps_run_even_after_cancel(self):
        restored = []

        @contextmanager
        def restoring(subject, params, recorder):
            yield SimpleNamespace(subject=subject, params=params, state={})
            self.checks.append(lambda: fail(Stop("取消"))(None))
            with recorder.step("恢复设置", "cleanup"):
                restored.append(subject)

        found = Registry([flow(("一", idle))], [], PEOPLE, open_context=restoring)
        result = found.run("F1", {"subject": "A", "params": {}})
        self.assertEqual(
            (restored, result["subs"][-1]["label"], result["subs"][-1]["status"]), (["A"], "恢复设置", "passed")
        )

    def test_refused_before_start_is_not_executed(self):
        walked = []

        @contextmanager
        def busy(keys):
            raise RuntimeError("正在被占用：" + keys[0])
            yield

        found = registry([flow(("一", walked.append))], prepare_locks=lambda subject: ["key:" + subject])
        with patch.object(host, "lock", busy):
            results = [(found.run("F1", {"subject": "A", "params": {}}), "正在被占用：key:A")]
        results += [
            (found.run("F1", None), "没有选择读者"),
            (found.run("F1", {"subject": "Z", "params": {}}), "不存在"),
            (self.run_flow(("一", walked.append), extra={"isolated": lambda: False}), "隔离环境"),
        ]
        for result, reason in results:
            self.assertEqual(
                (result["ok"], result["status"], result["subs"][0]["executed"]), (None, "incomplete", False)
            )
            self.assertIn(reason, result["subs"][0]["detail"])
        self.assertEqual(walked, [])

    def test_locks_are_held_until_the_flow_ends(self):
        events = []

        @contextmanager
        def lock(keys):
            events.append(keys)
            yield
            events.append("放开")

        with patch.object(host, "lock", lock):
            self.run_flow(("一", lambda ctx: events.append("走")), extra={"prepare_locks": lambda subject: [subject]})
        self.assertEqual(events, [["A"], "走", "放开"])


class ReviewTests(HostCase):
    """跑完后的复核信息：提取、结论和显示。"""

    @staticmethod
    def extract(ctx):
        checks = [("数量正确", ctx.state.get("count") == 1)]
        card = Card("记录", [("数量", ctx.state.get("count")), ("说明", None)], number="N1", tone="good", checks=checks)
        return Review("看数量", "记录 1 条", "记录 %s 条" % ctx.state.get("count", 0), [card])

    def run_flow(self, *steps, review=None, **extra):
        self.registry = registry([flow(*steps, review=review or self.extract, **extra)])
        return self.registry.run("F1", {"subject": "A", "params": {}})

    def view(self, result, execution=None, **changes):
        row = {"id": "x", "at": 1, "caseId": "F1", "caseName": "旧名", "executionStatus": execution, "durationMs": 5}
        row.update(status=result["status"], subs=result["subs"], caseResultId=3, hasEvidence=False)
        row.update(flow={"subject": "A", "params": {}}, review=result.get("review"))
        return records.detail(self.registry, {**row, **changes})

    def test_matching_run_is_reported_as_expected(self):
        result = self.run_flow(("一", lambda ctx: ctx.state.update(count=1)))
        self.assertEqual(result["status"], "passed")
        view = self.view(result)
        self.assertEqual((view["tone"], view["headline"], view["problems"]), ("good", "通过，和预期一致", []))
        self.assertEqual((view["name"], view["subject"], view["subjectLabel"]), ("借书", "甲", "读者"))
        self.assertEqual(view["cards"][0]["rows"], [{"label": "数量", "value": "1"}])

    def test_passed_run_that_left_something_else_is_flagged(self):
        view = self.view(self.run_flow(("一", lambda ctx: ctx.state.update(count=2))))
        self.assertEqual((view["tone"], view["headline"]), ("warn", "通过，但有 2 处请你复核"))
        self.assertIn("应为记录 1 条，实际记录 2 条", view["problems"][0])
        self.assertIn("记录 N1：数量正确", view["problems"][1])

    def test_failed_and_cancelled_runs_still_keep_the_information(self):
        failed = self.run_flow(("一", lambda ctx: ctx.state.update(count=1)), ("二", fail(AssertionError("不对"))))
        self.assertEqual((failed["status"], failed["review"]["actual"]), ("failed", "记录 1 条"))
        view = self.view(failed)
        self.assertEqual((view["tone"], view["headline"]), ("bad", "失败"))
        self.assertIn("停在“二”：AssertionError: 不对", view["problems"][0])
        with self.assertRaises(Stop) as caught:
            self.run_flow(("一", lambda ctx: ctx.state.update(count=1)), ("二", fail(Stop("取消"))))
        partial = caught.exception.partial_result
        self.assertEqual(partial["review"]["actual"], "记录 1 条")
        self.assertEqual(self.view(partial, "cancelled")["headline"], "已取消")

    def test_broken_extraction_never_changes_the_result(self):
        for broken in (fail(OSError("断开")), lambda ctx: "不是 Review", lambda ctx: Review(cards=[1])):
            with self.assertLogs("flow_kit.registry", "WARNING"):
                result = self.run_flow(("一", idle), review=broken)
            self.assertEqual(result["status"], "passed")
            view = self.view(result)
            self.assertEqual(view["tone"], "warn")
            self.assertIn("没有提取成功", view["problems"][0])

    def test_stop_signal_during_extraction_is_not_swallowed(self):
        with self.assertRaises(Stop):
            self.run_flow(("一", idle), review=fail(Stop("取消")))

    def test_flows_without_review_and_old_parameters(self):
        self.registry = registry([flow(("一", idle), params=[Choice("way", "方式", [("x", "甲种")], "x")])])
        result = self.registry.run("F1", {"subject": "A", "params": {}})
        self.assertNotIn("review", result)
        view = self.view(result, flow={"subject": "GONE", "params": {"way": "x", "old": 1}})
        self.assertEqual((view["headline"], view["subject"], view["cards"]), ("全部步骤通过", "GONE", []))
        self.assertEqual(view["params"], [{"label": "方式", "value": "甲种"}, {"label": "old", "value": "1"}])
        self.assertEqual(self.view(result, flow=None)["params"], [])
        waiting = [{"label": "一", "status": "incomplete", "executed": False, "detail": "资源被占用"}]
        view = self.view({"status": "incomplete", "subs": waiting})
        self.assertEqual((view["headline"], view["problems"]), ("未完成", ["没有执行：资源被占用"]))

    def test_wrong_registration_is_refused(self):
        for build in (
            lambda: Card(""),
            lambda: Card("x", tone="red"),
            lambda: Card("x", rows=[("只有一项",)]),
            lambda: Card("x", checks=[("文字", 1)]),
            lambda: Review(expected=1),
            lambda: flow(("一", idle), review="x"),
        ):
            with self.assertRaises(ValueError):
                build()


class RecorderWatchTests(unittest.TestCase):
    def setUp(self):
        self.asked, self.seen, self.refuse = [], [], None
        self.recorder = StepRecorder(lambda error: isinstance(error, Stop), watch=self)

    def before_step(self, title, kind):
        self.asked.append((title, kind))
        if title == self.refuse:
            raise Stop("取消")

    def changed(self, rows):
        self.seen.append(rows)

    def test_only_outermost_steps_ask_and_every_change_is_shown(self):
        rows = []
        with self.assertRaises(ValueError):
            with self.recorder.section(rows, "总", ("甲", "乙", "丙")):
                with self.recorder.step("甲") as row:
                    row.note("好了")
                    with self.recorder.step("里面") as inner:
                        inner.note("不显示")
                with self.recorder.step("乙"):
                    raise ValueError("坏")
        self.assertEqual(self.asked, [("甲", "step"), ("乙", "step")])
        self.assertEqual([sub["status"] for sub in self.seen[0]], ["incomplete"] * 3)
        self.assertEqual(
            [(sub["status"], sub["detail"]) for sub in self.seen[-1][:2]],
            [("passed", "好了"), ("failed", "ValueError: 坏")],
        )

    def test_refused_step_was_never_registered(self):
        self.refuse = "乙"
        planned, single = [], []
        with self.assertRaises(Stop):
            with self.recorder.section(planned, "总", ("甲", "乙")):
                with self.recorder.step("甲"):
                    pass
                with self.recorder.step("乙"):
                    self.fail("没有放行就不能执行")
        self.assertEqual(
            [(row["title"], row["status"], row.get("executed", True)) for row in planned],
            [("甲", "passed", True), ("乙", "incomplete", False)],
        )
        with self.assertRaises(Stop):
            with self.recorder.section(single, "乙"):
                self.fail("没有放行就不能执行")
        self.assertEqual([(row["title"], row["executed"]) for row in single], [("乙", False)])

    def test_steps_after_a_failure_are_cleanup_and_never_wait(self):
        self.refuse = "恢复"
        rows, restored = [], []
        with self.assertRaises(ValueError):
            with self.recorder.section(rows, "总", ("甲", "恢复")):
                try:
                    with self.recorder.step("甲"):
                        raise ValueError("坏")
                finally:
                    with self.recorder.step("恢复"):
                        restored.append(1)
        self.assertEqual((restored, self.asked), ([1], [("甲", "step")]))


class SteppingTests(unittest.TestCase):
    def setUp(self):
        self.reason, self.cleaning, self.errors = None, False, []

    def checkpoint(self):
        if self.reason:
            raise Stop(self.reason)

    def session(self, stepwise=True):
        return stepping.Session(stepwise, self.checkpoint, lambda: not self.cleaning)

    def walk(self, session, *titles):
        done = []

        def work():
            try:
                for title in titles:
                    session.before_step(title)
                    done.append(title)
            except Stop as error:
                self.errors.append(error)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        return thread, done

    def waiting(self, session, title):
        return wait_for(lambda: (session.view()["waiting"] or {}).get("title") == title and session.view()["waiting"])

    def test_next_moves_one_step_and_rest_never_waits_again(self):
        session = self.session()
        thread, done = self.walk(session, "一", "二", "三", "四")
        self.waiting(session, "一")
        self.assertEqual(done, [])
        session.advance("next")
        self.waiting(session, "二")
        self.assertEqual(done, ["一"])
        session.advance("rest")
        thread.join(5)
        self.assertEqual((done, session.view()["stepwise"]), (["一", "二", "三", "四"], False))
        with self.assertRaises(stepping.NotWaiting):
            session.advance("next")

    def test_two_pages_pressing_next_move_one_step(self):
        session = self.session()
        _thread, done = self.walk(session, "一", "二", "三")
        turn = self.waiting(session, "一")["turn"]
        barrier, outcomes = threading.Barrier(2), []

        def press():
            barrier.wait(5)
            try:
                session.advance("next", turn)
                outcomes.append("走")
            except stepping.NotWaiting:
                outcomes.append("拒绝")

        presses = [threading.Thread(target=press) for _ in range(2)]
        [press.start() for press in presses]
        [press.join(5) for press in presses]
        self.assertEqual(sorted(outcomes), ["拒绝", "走"])
        self.waiting(session, "二")
        # 第二个页面晚到：等的已经是下一步，旧的序号不能把它放行。
        with self.assertRaises(stepping.NotWaiting):
            session.advance("next", turn)
        self.assertEqual(done, ["一"])
        session.advance("rest")

    def test_cancel_or_timeout_while_waiting(self):
        for reason in ("取消", "超时"):
            self.reason, self.errors = None, []
            session = self.session()
            thread, done = self.walk(session, "一")
            self.waiting(session, "一")
            self.reason = reason
            thread.join(5)
            self.assertEqual((str(self.errors[0]), done, session.view()["waiting"]), (reason, [], None))

    def test_setup_cleanup_and_normal_runs_do_not_wait(self):
        self.session().before_step("准备", "setup")
        self.session().before_step("恢复", "cleanup")
        self.session(stepwise=False).before_step("一")
        self.cleaning = True
        self.session().before_step("恢复")

    def test_rows_merge_by_step_and_running_text_is_neutral(self):
        session = self.session()
        row = {"stepId": "S01", "label": "一", "status": "incomplete", "ok": None, "detail": "执行中断", "kind": "step"}
        later = {**row, "stepId": "S02", "label": "二", "executed": False}
        session.changed([row, later])
        first, second = session.view()["steps"]
        self.assertEqual(
            (first["running"], first["detail"], second["detail"], "running" in second), (True, "", "", False)
        )
        session.changed([{**row, "status": "passed", "ok": True, "detail": "好", "durationMs": 1}])
        session.changed([{**row, "stepId": "S03"}])
        self.assertEqual(
            [(step["stepId"], step["detail"]) for step in session.view()["steps"]],
            [("S01", "好"), ("S02", ""), ("S03", "")],
        )

    def test_display_errors_never_reach_the_flow(self):
        session = self.session()
        with self.assertLogs("flow_kit.stepping", level="ERROR"):
            session.changed([{"没有编号": 1}])
            session.changed(None)
        self.assertEqual(session.view()["steps"], [])

    def test_session_exists_only_while_running(self):
        self.assertIsNone(stepping.current())
        with self.assertRaises(ValueError):
            with stepping.session("job-1", stepwise=True) as session:
                self.assertIs(stepping.current(), session)
                self.assertIs(stepping.find("job-1"), session)
                raise ValueError
        self.assertEqual((stepping.current(), stepping.find("job-1")), (None, None))


class GuideTests(HostCase):
    def test_guide_example_really_runs(self):
        """文档里的两段登记原样执行，只替换虚构项目自己的接口。"""
        guide = (ROOT / "docs/guides/通用流程接入.md").read_text(encoding="utf-8")
        flows, wiring = [block.split("```")[0] for block in guide.split("```python\n")[1:3]]
        cards, loans = set(), []

        class Api:
            def __init__(self, step=None):
                self.step = step

            def __enter__(self):
                return self

            def __exit__(self, *_error):
                return False

            def has_card(self, subject):
                return subject in cards

            def open_card(self, subject):
                cards.add(subject)

            def borrow(self, subject, days):
                return loans.append(subject) or "L1"

            def give_back(self, loan):
                loans.pop()

            def loans(self, subject):
                return loans

        names = {}
        exec(flows, names)
        wiring = "\n".join(line for line in wiring.splitlines() if not line.startswith("from ."))

        def environment():
            return SimpleNamespace(is_disposable=lambda: True)

        space = {"Api": Api, "ServiceDown": OSError, "LibraryEnvironment": environment}
        with patch("flow_kit.discover", lambda package: names["FLOWS"]):
            exec(wiring, space)
        found = space["REGISTRY"]
        result = found.run("LIB-F01", found.options({"id": "LIB-F01", "flow": {"subject": "R1"}}))
        self.assertEqual(
            [(sub["label"], sub["status"], sub["detail"]) for sub in result["subs"]],
            [
                ("准备借书证", "passed", "已办借书证"),
                ("借书", "passed", "借阅单 L1"),
                ("归还", "passed", ""),
                ("核对没有遗留", "passed", ""),
            ],
        )


if __name__ == "__main__":
    unittest.main()
