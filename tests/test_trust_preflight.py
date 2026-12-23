"""跑前检查和冒烟的通用流程。全部用虚构的检查和案例。"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import _platform_paths
from trust_kit import preflight
from trust_kit.preflight import Check, Plan, met, unknown, unmet

GOOD = {"ok": True, "status": "passed", "runId": 7}


def broken():
    raise RuntimeError("读不到")


class PreflightTests(unittest.TestCase):
    def go(self, checks, smoke=("A", "B", "C"), results=None, **extra):
        self.ran = []

        def run_case(case_id):
            self.ran.append(case_id)
            result = (results or {}).get(case_id, GOOD)
            if isinstance(result, Exception):
                raise result
            return result

        return preflight.run(Plan(checks, list(smoke), **extra), run_case)

    def test_all_met_runs_smoke_in_order(self):
        report = self.go([Check("服务", lambda: met("在"))])
        self.assertEqual((report["status"], report["exitCode"], self.ran), ("passed", 0, ["A", "B", "C"]))
        self.assertEqual([row["runId"] for row in report["smoke"]], [7, 7, 7])

    def test_any_required_gap_runs_no_case_and_still_lists_every_gap(self):
        for look, status in (
            (lambda: unmet("没有", "去启动"), "unmet"),
            (lambda: unknown("看不到"), "unknown"),
            (broken, "unknown"),
            (lambda: True, "unknown"),
            (lambda: None, "unknown"),
        ):
            with self.subTest(status=status):
                report = self.go([Check("甲", look), Check("乙", lambda: unmet("也没有"))])
                self.assertEqual((report["status"], report["exitCode"], self.ran), ("not_ready", 3, []))
                self.assertEqual([row["status"] for row in report["checks"]], [status, "unmet"])
                self.assertEqual(report["notRun"], ["A", "B", "C"])

    def test_exception_text_is_reported(self):
        self.assertEqual(self.go([Check("甲", broken)])["checks"][0]["detail"], "RuntimeError: 读不到")

    def test_optional_gap_only_warns(self):
        report = self.go([Check("甲", met), Check("乙", lambda: unmet("少了"), required=False)])
        self.assertEqual((report["status"], len(self.ran)), ("passed", 3))
        self.assertIn("（只提示）", preflight.summary(report))

    def test_smoke_stops_at_first_case_that_did_not_pass(self):
        for result, status in (
            ({"ok": False, "status": "failed", "error": "金额不对"}, "failed"),
            ({"ok": None, "status": "incomplete", "error": "没环境"}, "incomplete"),
            ({"ok": None, "status": "skipped"}, "skipped"),
            ({"ok": None, "status": "passed"}, "incomplete"),
            ({"ok": True}, "incomplete"),
            (None, "incomplete"),
            (OSError("断了"), "incomplete"),
        ):
            with self.subTest(result=result):
                report = self.go([Check("甲", met)], results={"B": result})
                self.assertEqual((report["status"], report["exitCode"], self.ran), ("smoke_failed", 4, ["A", "B"]))
                self.assertEqual((report["smoke"][-1]["status"], report["notRun"]), (status, ["C"]))
                self.assertTrue(report["smoke"][-1]["reason"])

    def test_nothing_to_run_is_not_a_pass(self):
        self.assertEqual(self.go([Check("甲", met)], smoke=(), skipped=[("A", "会写数据")])["status"], "smoke_failed")

    def test_empty_checks_are_rejected(self):
        with self.assertRaises(ValueError):
            self.go([])

    def test_command_line(self):
        ran = []
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "a/latest.json"

            def command(look, *argv):
                text = io.StringIO()
                with contextlib.redirect_stdout(text):
                    code = preflight.main(
                        lambda args: Plan(
                            [Check("服务", look)], ["A"], [("Z", "会写数据")] if not args.allow_live else []
                        ),
                        lambda case: ran.append(case) or GOOD,
                        list(argv),
                        output=lambda: target,
                    )
                return code, text.getvalue(), json.loads(target.read_text(encoding="utf-8"))

            code, text, saved = command(met)
            self.assertEqual((code, ran, saved["smokeRequested"]), (0, [], False))
            self.assertIn("只检查，没有跑冒烟", text)
            code, text, saved = command(lambda: unmet("没起来", "先启动"), "--smoke")
            self.assertEqual((code, ran, saved["exitCode"]), (3, [], 3))
            self.assertIn("怎么修：先启动", text)
            code, text, saved = command(met, "--smoke")
            self.assertEqual((code, ran, saved["skipped"]), (0, ["A"], [{"id": "Z", "reason": "会写数据"}]))
            self.assertIn("跳过 Z：会写数据", text)


if __name__ == "__main__":
    unittest.main()
