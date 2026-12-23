"""改错验证的流程和结论，用虚构的计价程序。重点是不能把别的失败说成“已发现”。"""

import json
import tempfile
import unittest
from pathlib import Path

import _platform_paths
from trust_kit import proof
from trust_kit.proof import DETECTED, INVALID, MISMATCH, MISSED, UNCONFIRMED

GOOD, OLD = "a" * 40, "b" * 40
SOURCE = "total = price * count\nround(total)\n"
PASS = {"ok": True, "status": "passed", "subs": [{"label": "总价", "ok": True, "status": "passed"}]}


def failed(*subs, **extra):
    return {"ok": False, "status": "failed", "subs": list(subs), **extra}


def sub(label="总价", detail="AssertionError: 实际 5，预期 6", status="failed", **extra):
    return {
        "label": label,
        "status": status,
        "ok": {"passed": True, "failed": False}.get(status),
        "detail": detail,
        **extra,
    }


def mutation(
    name="add",
    old="price * count",
    new="price + count",
    cases=("SHOP-1",),
    file="shop/price.txt",
    step="总价",
    text="预期 6",
):
    return proof.Mutation(
        name, "总价算少", file, old, new, tuple(cases), {case: {"step": step, "text": text} for case in cases}
    )


class Shop:
    """源码里写着 * 就通过；改过以后按 broken 返回。"""

    interface_errors, system_errors = ("ContractError",), ("E500",)

    def __init__(self, workspace, broken=None):
        self.workspace, self.broken, self.log = workspace, broken or failed(sub()), []
        self.start_error, self.stop_error, self.running, self.good = {}, None, False, PASS

    def case_code(self):
        return {"commit": "d" * 40, "changed": ["cases/总价.py"]}

    def export(self, commit, folder):
        path = folder / "shop/price.txt"
        path.parent.mkdir(parents=True)
        path.write_text(SOURCE if commit == GOOD else SOURCE.replace("*", "-"))

    def start(self, folder, version):
        self.log.append("start " + version.replace(GOOD, "good").replace(OLD, "old"))
        self.text = (folder / "shop/price.txt").read_text()
        self.running = True
        if version in self.start_error:
            raise self.start_error[version]
        return ["补了一条合成资料"]

    def run(self, case_id):
        assert self.running
        self.log.append("run " + case_id)
        answer = self.good if self.text == SOURCE else self.broken
        if isinstance(answer, BaseException):
            raise answer
        return dict(answer)

    def stop(self):
        self.log.append("stop")
        if self.stop_error:
            raise self.stop_error
        self.running = False


class Sandbox(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.host = Shop(self.root / "work")

    def go(self, *trials):
        report = proof.run(self.host, GOOD, list(trials) or [proof.broken(GOOD, mutation())], lambda text: None)
        self.assertEqual(list((self.root / "work").glob("*")), [], "源码副本要删掉")
        return report

    def verdict(self, broken=None):
        if broken is not None:
            self.host.broken = broken
        report = self.go()
        return report["trials"][0]["cases"][0], report["exitCode"]


class VerdictTests(Sandbox):
    def test_failed_assertion_is_detected_and_named(self):
        case, code = self.verdict(
            failed(
                sub("数量", status="passed"),
                sub(),
                sub("运费", "ContractError: 少了字段"),
                sub("收尾", "前面没过", "incomplete", executed=False),
            )
        )
        self.assertEqual((case["verdict"], code), (DETECTED, 0))
        self.assertEqual([row["label"] for row in case["assertions"]], ["总价", "运费"])
        self.assertIn("预期 6", case["assertions"][0]["detail"])

    def test_passing_case_is_missed(self):
        case, code = self.verdict(PASS)
        self.assertEqual((case["verdict"], code, case["assertions"]), (MISSED, 3, []))

    def test_other_failures_are_invalid(self):
        for name, result, reason in (
            (
                "未完成",
                {"ok": None, "status": "incomplete", "subs": [sub("总价", "缺少服务", "incomplete")]},
                "缺少服务",
            ),
            ("跳过", {"ok": None, "status": "skipped", "subs": []}, "没有写明原因"),
            (
                "准备步骤",
                failed(sub("建商品", kind="setup"), sub("总价", "没执行", "incomplete", executed=False)),
                "准备或收尾",
            ),
            (
                "只有收尾没过",
                failed(sub(status="passed"), sub("恢复价格", "ContractError: E500", kind="setup")),
                "准备或收尾",
            ),
            ("先断线后失败", failed(sub("下单", "连接中断", "incomplete"), sub()), "连接中断"),
            ("脚本出错", failed(sub(detail="KeyError: 'total'")), "KeyError"),
            ("连接错误", failed(sub(detail="ConnectionRefusedError: 61")), "ConnectionRefusedError"),
            ("案例中断", failed(sub(), error="TypeError: 不能相乘"), "TypeError"),
            ("没有断言", failed(), "没有写明是哪条断言"),
            ("自称通过", {"ok": False, "status": "passed"}, "未完成"),
            ("执行异常", RuntimeError("进程退出"), "进程退出"),
            ("没有结果", RuntimeError(""), "RuntimeError"),
        ):
            with self.subTest(name):
                case, code = self.verdict(result)
                self.assertEqual((case["verdict"], code, case["assertions"]), (INVALID, 4, []))
                self.assertIn(reason, case["reason"])

    def test_assertion_reported_only_as_case_error(self):
        self.host.broken = {"ok": False, "status": "failed", "error": "AssertionError: 实际 5"}
        case = self.go(proof.before_fix(OLD, ["SHOP-1"]))["trials"][0]["cases"][0]
        self.assertEqual((case["verdict"], case["assertions"][0]["detail"]), (DETECTED, "AssertionError: 实际 5"))

    def test_failure_must_be_the_expected_one(self):
        for name, broken in (
            ("别的步骤", sub("运费")),
            ("别的内容", sub(detail="AssertionError: 实际 7，预期 8")),
            ("别的步骤报系统错误", sub("下单", "ContractError: E500")),
        ):
            with self.subTest(name):
                case, code = self.verdict(failed(broken))
                self.assertEqual((case["verdict"], code), (MISMATCH, 4))
                self.assertIn("预期“总价”失败，内容里有“预期 6”", case["reason"])
                self.assertEqual(len(case["assertions"]), 1, "实际失败的内容要留下")

    def test_interface_error_counts_when_it_is_the_expected_one(self):
        self.host.broken = failed(sub("下单", "ContractError: E500"))
        report = self.go(proof.broken(GOOD, mutation(step="下单", text="E500")))
        self.assertEqual(report["status"], DETECTED)

    def test_before_fix_without_expectation_needs_a_look_at_system_errors(self):
        for detail, texts, verdict in (
            ("AssertionError: 实际 5", None, DETECTED),
            ("ContractError: 少了字段", None, UNCONFIRMED),
            ("AssertionError: 实际 (500, E500)", None, UNCONFIRMED),
            ("AssertionError: 实际 E5001", None, DETECTED),
            ("AssertionError: 实际 (500, E500)", {"SHOP-1": "(500, E500)"}, DETECTED),
            ("AssertionError: 实际 5", {"SHOP-1": "预期 6"}, MISMATCH),
        ):
            with self.subTest(detail, texts=texts):
                self.host.broken = failed(sub(detail=detail))
                report = self.go(proof.before_fix(OLD, ["SHOP-1"], texts))
                self.assertEqual((report["status"], report["exitCode"]), (verdict, 0 if verdict == DETECTED else 4))

    def test_error_names_in_any_spelling_are_not_assertions(self):
        for detail in (
            "timeout: timed out",
            "gaierror: [Errno 8]",
            "pymysql.err.OperationalError: 预期 6",
            "socket.timeout: 预期 6",
            "KeyError:",
        ):
            with self.subTest(detail):
                self.assertEqual(self.verdict(failed(sub(detail=detail)))[0]["verdict"], INVALID)
        for detail in ("shop.ContractError: 预期 6", "总价不对: 预期 6", "实际 5，预期 6"):
            with self.subTest(detail):
                self.assertEqual(self.verdict(failed(sub(detail=detail)))[0]["verdict"], DETECTED)


class FlowTests(Sandbox):
    def test_one_baseline_serves_every_check(self):
        report = self.go(
            proof.before_fix(OLD, ["SHOP-1"]),
            proof.broken(GOOD, mutation("add", cases=("SHOP-1", "SHOP-2"))),
            proof.broken(GOOD, mutation("no-round", "round(total)", "total")),
        )
        self.assertEqual(report["status"], DETECTED)
        self.assertEqual(
            self.host.log,
            [
                "start good",
                "run SHOP-1",
                "run SHOP-2",
                "stop",
                "start old",
                "run SHOP-1",
                "stop",
                "start good+add",
                "run SHOP-1",
                "run SHOP-2",
                "stop",
                "start good+no-round",
                "run SHOP-1",
                "stop",
            ],
        )

    def test_failing_baseline_makes_everything_invalid_without_starting_more(self):
        self.host.good = failed(sub())
        report = self.go(proof.broken(GOOD, mutation()), proof.before_fix(OLD, ["SHOP-1"]))
        self.assertEqual([row["cases"][0]["verdict"] for row in report["trials"]], [INVALID] * 2)
        self.assertIn("没改的代码上就没通过", report["trials"][0]["cases"][0]["reason"])
        self.assertEqual(self.host.log, ["start good", "run SHOP-1", "stop"])

    def test_environment_that_does_not_start_is_invalid_and_stopped(self):
        for version in (GOOD, GOOD + "+add"):
            with self.subTest(version):
                self.host.log, self.host.start_error = [], {version: RuntimeError("编译失败：缺分号")}
                report = self.go()
                case = report["trials"][0]["cases"][0]
                self.assertEqual((case["verdict"], report["exitCode"]), (INVALID, 4))
                self.assertIn("缺分号", case["reason"])
                self.assertEqual(self.host.log[-1], "stop")

    def test_missed_wins_over_invalid_in_the_exit_code(self):
        answers = iter([PASS, PASS, PASS, RuntimeError("退出")])

        def run(case_id):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.host.run = run
        report = self.go(proof.broken(GOOD, mutation(cases=("SHOP-1", "SHOP-2"))))
        self.assertEqual([case["verdict"] for case in report["trials"][0]["cases"]], [MISSED, INVALID])
        self.assertEqual(report["exitCode"], 3)

    def test_interrupt_stops_the_environment_and_keeps_the_report(self):
        self.host.broken = KeyboardInterrupt()
        report = self.go(proof.broken(GOOD, mutation()), proof.before_fix(OLD, ["SHOP-1"]))
        self.assertEqual((self.host.running, self.host.log[-1], report["exitCode"]), (False, "stop", 130))
        self.assertEqual([row["cases"][0]["verdict"] for row in report["trials"]], [INVALID] * 2)
        self.assertNotIn("start old", self.host.log)

    def test_environment_that_will_not_stop_ends_the_run(self):
        self.host.stop_error = RuntimeError("容器还在")
        report = self.go()
        self.assertEqual((self.host.log, report["exitCode"]), (["start good", "run SHOP-1", "stop"], 4))
        self.assertIn("容器还在", proof.markdown(report))


class DefinitionTests(Sandbox):
    def test_original_text_must_match_exactly_once(self):
        for old, message in (("price / count", "0 次"), ("total", "2 次")):
            with self.subTest(old), self.assertRaisesRegex(proof.DefinitionError, message):
                self.go(proof.broken(GOOD, mutation()), proof.broken(GOOD, mutation("bad", old)))
        for file in ("shop/none.txt", "../outside.txt", "/etc/hosts"):
            with self.subTest(file), self.assertRaisesRegex(proof.DefinitionError, "没有文件"):
                self.go(proof.broken(GOOD, mutation(file=file)))
        self.assertEqual(self.host.log, [], "写错的定义不启动环境")
        self.assertEqual(list((self.root / "work").glob("*")), [])

    def test_files_are_checked_when_loaded(self):
        good = {
            "id": "add",
            "effect": "总价算少",
            "file": "a",
            "old": "x",
            "new": "",
            "cases": ["SHOP-1"],
            "expect": {"SHOP-1": {"step": "总价", "text": "预期 6"}},
        }
        path = self.root / "add.json"
        path.write_text(json.dumps(good))
        self.assertEqual(proof.load_mutations(self.root)["add"].cases, ("SHOP-1",))
        for change in (
            {"id": "other"},
            {"old": ""},
            {"new": "x"},
            {"cases": []},
            {"cases": "SHOP-1"},
            {"effect": 1},
            {"more": 1},
            {"expect": {}},
            {"expect": {"SHOP-2": {"step": "总价", "text": "6"}}},
            {"expect": {"SHOP-1": {"step": "总价"}}},
            {"expect": {"SHOP-1": {"step": "总价", "text": " "}}},
        ):
            with self.subTest(change), self.assertRaises(proof.DefinitionError):
                path.write_text(json.dumps({**good, **change}))
                proof.load_mutations(self.root)
        path.write_text("{")
        with self.assertRaises(proof.DefinitionError):
            proof.load_mutations(self.root)


class ReportTests(Sandbox):
    def test_report_shows_the_change_and_the_failed_assertion(self):
        path = proof.save(self.go(), self.root / "out")
        text = path.read_text()
        for part in (
            "已发现 1，没发现 0，无效 0",
            "总价算少",
            "- price * count",
            "+ price + count",
            "实际 5，预期 6",
            "补了一条合成资料",
            GOOD,
            "案例代码 `" + "d" * 40,
            "1 个文件没有提交：cases/总价.py",
            "和预期相符：内容里有“预期 6”",
        ):
            self.assertIn(part, text)
        self.assertEqual(json.loads((self.root / "out/report.json").read_text())["exitCode"], 0)

    def test_mismatch_shows_what_was_expected_and_what_happened(self):
        self.host.broken = failed(sub("下单", "ContractError: E500"))
        text = proof.markdown(self.go())
        for part in ("失败了，但原因不符 1", "预期“总价”失败，内容里有“预期 6”", "下单 → `ContractError: E500`"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
