"""步骤记录器：编号、归属、嵌套、名单与中断。"""

import threading
import unittest

import _platform_paths
from case_result_status import normalize_case_result
from execution_jobs import JobCancelled
from flow_steps import recorder

PLAN = ("下单", "付款", "对账")


class Unfinished(Exception):
    pass


class RecorderTests(unittest.TestCase):
    def setUp(self):
        self.rows = []
        self.steps = recorder.StepRecorder(lambda error: isinstance(error, (Unfinished, JobCancelled)))

    def run_plan(self, action, plan=PLAN, expected=None):
        try:
            with self.steps.section(self.rows, "整段", plan):
                action()
        except BaseException as error:
            self.assertIs(type(error), expected, error)
            return error
        self.assertIsNone(expected)

    def states(self):
        return [(row["stepId"], row["title"], row["status"]) for row in self.rows]

    def walk(self, *titles, error=None):
        for title in titles:
            with self.steps.step(title):
                if error is not None and title == titles[-1]:
                    raise error

    def test_success_numbers_every_step_in_order(self):
        self.run_plan(lambda: self.walk(*PLAN))
        self.assertEqual(
            self.states(), [("S01", "下单", "passed"), ("S02", "付款", "passed"), ("S03", "对账", "passed")]
        )
        for sub in recorder.subs(self.rows, "通过"):
            self.assertEqual((sub["ok"], sub["detail"], type(sub["durationMs"])), (True, "通过", int))

    def test_failure_marks_the_rest_as_not_executed(self):
        self.run_plan(lambda: self.walk("下单", "付款", error=AssertionError("金额不符")), expected=AssertionError)
        self.assertEqual([row[2] for row in self.states()], ["passed", "failed", "incomplete"])
        subs = recorder.subs(self.rows)
        self.assertEqual(subs[1]["detail"], "AssertionError: 金额不符")
        self.assertEqual([sub.get("executed") for sub in subs], [None, None, False])
        self.assertNotIn("durationMs", subs[2])
        self.assertEqual(normalize_case_result({"id": "x", "ok": False, "subs": subs})["status"], "failed")

    def test_unknown_and_control_signals_are_neither_pass_nor_failure(self):
        for error in (Unfinished("没有回应"), JobCancelled("取消"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                raised = self.run_plan(lambda error=error: self.walk("下单", "付款", error=error), expected=type(error))
                self.assertIs(raised, error)
                self.assertEqual([row[2] for row in self.states()], ["passed", "incomplete", "incomplete"])
                self.assertNotIn("executed", self.rows[1])

    def test_error_outside_every_step_is_kept_where_it_broke(self):
        def action():
            self.walk("下单")
            self.assertEqual(self.steps.attribution(), "S04")
            raise KeyError("missing")

        self.run_plan(action, expected=KeyError)
        self.assertEqual([row[:2] for row in self.states()],
                         [("S01", "下单"), ("S04", recorder.OUTSIDE), ("S02", "付款"), ("S03", "对账")])  # fmt: skip

    def test_cleanup_keeps_its_declared_place(self):
        def action():
            try:
                self.walk("下单", error=AssertionError("x"))
            finally:
                self.walk("对账")

        self.run_plan(action, expected=AssertionError)
        self.assertEqual([row[2] for row in self.states()], ["failed", "incomplete", "passed"])

    def test_nested_steps_belong_to_the_outermost(self):
        def action():
            with self.steps.step("下单"), self.steps.step("内部"):
                self.assertEqual(self.steps.attribution(), "S01")
            self.walk("付款", "对账")

        self.run_plan(action)
        self.assertEqual([row[1] for row in self.states()], list(PLAN))

    def test_repeated_titles_match_in_order_and_unwalked_step_cannot_pass(self):
        self.run_plan(lambda: self.walk("查询"), plan=("查询", "查询"))
        self.assertEqual([row[2] for row in self.states()], ["passed", "incomplete"])
        self.assertEqual(self.rows[1]["detail"], recorder.NOT_WALKED)

    def test_without_a_plan_the_whole_section_is_one_step(self):
        self.run_plan(lambda: None, plan=None)
        self.assertEqual(self.states(), [("S01", "整段", "passed")])

    def test_worker_threads_see_the_current_step(self):
        seen = []

        def action():
            with self.steps.step("下单"):
                worker = threading.Thread(target=lambda: seen.append(self.steps.attribution()))
                worker.start()
                worker.join()
            self.walk("付款", "对账")

        self.run_plan(action)
        self.assertEqual(seen, ["S01"])

    def test_change_callback_failure_does_not_leave_a_step_open(self):
        self.steps.on_change = lambda: (_ for _ in ()).throw(OSError("disk"))
        self.run_plan(lambda: self.walk("下单"), expected=OSError)
        self.assertIsNone(self.steps.current)
        self.assertIsNone(self.steps.rows)


if __name__ == "__main__":
    unittest.main()
