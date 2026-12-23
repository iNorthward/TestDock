"""通用判定规则：用虚构的记录和提交关系，不碰库和 git。"""

import itertools
import unittest

import _platform_paths
from trust_kit import verdict as v

FIX, OLD, NEW, GONE = "a" * 40, "b" * 40, "c" * 40, "d" * 40


def contains(commit, version):
    return {(FIX, FIX): True, (FIX, NEW): True, (FIX, OLD): False, (NEW, NEW): True, (NEW, FIX): False}.get(
        (commit, version)
    )


def run(number, status, ts=None, commit=NEW, versioned=True, source="one"):
    return {
        "source": source,
        "id": number,
        "ts": ts or 100 + number,
        "status": status,
        "versioned": versioned,
        "commit": commit,
    }


def legacy(number, status, **more):
    return run(number, status, commit=None, versioned=False, **more)


def why(*failed, cause="env", note="说明", ref=None):
    return {"failures": [v.key(r) for r in failed], "cause": cause, "note": note, "ref": ref}


class VerdictTests(unittest.TestCase):
    def judge(self, records, reasons=(), commits=(FIX,), after=100, **more):
        return v.judge(records, after, list(commits), contains, reasons, **more)

    def expect(self, state, records, reasons=(), **more):
        result = self.judge(records, reasons, **more)
        self.assertEqual(result["state"], state, result["reason"])
        return result

    def test_latest_result_wins(self):
        self.expect(v.MISSING, [])
        self.expect(v.PASSED, [run(1, "passed")])
        self.expect(v.FAILED, [run(1, "passed"), run(2, "failed")])
        self.expect(v.FAILED, [run(2, "failed"), run(1, "passed")])  # 传入顺序不影响

    def test_records_before_the_change_are_ignored(self):
        for record in (
            legacy(1, "passed", ts=99),
            run(1, "failed", ts=99, commit=None),
            run(1, "failed", ts=99, commit=OLD),
        ):
            result = self.expect(v.MISSING, [record])
            self.assertEqual(result["ignored"], [])
        self.expect(v.PASSED, [legacy(1, "failed", ts=99), run(2, "passed")])
        self.expect(v.MISSING, [run(1, "passed", ts=99)], commits=())  # 没有相关提交时只能按时间算

    def test_version_with_the_change_counts_whatever_the_clock_says(self):
        self.expect(v.PASSED, [run(1, "passed", ts=50)])
        self.expect(v.FAILED, [run(1, "failed", ts=50)])
        self.expect(v.NEEDS_REASON, [run(1, "failed", ts=50), run(2, "passed")])

    def test_everything_after_an_early_proven_record_is_judged(self):
        good = run(1, "passed", ts=50)
        for bad in (
            run(2, "failed", ts=60, commit=None),
            run(2, "failed", ts=60, commit=GONE),
            legacy(2, "failed", ts=60),
        ):
            self.expect(v.FAILED, [good, bad])
            self.expect(v.NEEDS_REASON, [good, bad, run(3, "passed", ts=70)])
            early = dict(bad, id=0, ts=40)  # 起点之前：不影响结论，但要列出来
            self.assertEqual(self.expect(v.PASSED, [early, good])["earlier"], [early])
        failed = run(1, "failed", ts=50)
        for weak in (legacy(2, "passed", ts=60), run(2, "passed", ts=60, commit=None)):
            self.expect(v.FAILED, [failed, weak])  # 起点提前不能让旧记录、版本不明的通过变成算数
        self.expect(v.MISSING, [run(1, "incomplete", ts=50), legacy(2, "passed", ts=60)])
        self.expect(v.MISSING, [dict(good, excluded=True), legacy(2, "passed", ts=60)])

    def test_no_failure_disappears_in_any_combination(self):
        """穷举：每次失败都要列在某一栏；结论是通过时，依据之后只可能有旧版本上的失败。"""
        versions = {"bound": (True, NEW), "old": (True, OLD), "unknown": (True, None), "unbound": (False, None)}

        def check(size, statuses):
            kinds = list(itertools.product(statuses, versions, (50, 150)))
            for combo in itertools.product(kinds, repeat=size):
                records = [
                    run(n, status, ts=base + n, commit=versions[version][1], versioned=versions[version][0])
                    for n, (status, version, base) in enumerate(combo)
                ]
                result = self.judge(records)
                listed = {r["id"] for field in ("failures", "ignored", "earlier") for r in result[field]}
                failed = {r["id"] for r in records if r["status"] == "failed"}
                if listed != failed:
                    self.fail("失败没有列全：%s" % (combo,))
                if result["state"] in v.ACCEPTED:
                    last = result["passes"][-1]["ts"]
                    later = {combo[r["id"]][1] for r in records if r["status"] == "failed" and r["ts"] > last}
                    if later - {"old"}:
                        self.fail("通过之后还有失败：%s" % (combo,))

        check(3, ("passed", "failed", "incomplete"))
        check(4, ("passed", "failed"))

    def test_label_is_used_in_messages(self):
        self.assertIn("run one#1 失败", self.judge([dict(run(1, "failed"), label="one#1")])["reason"])

    def test_retry_needs_a_reason_bound_to_that_failure(self):
        first, second = run(1, "failed"), run(3, "failed")
        records = [first, run(2, "passed")]
        self.expect(v.NEEDS_REASON, records)
        result = self.expect(v.PASSED, records, [why(first)])
        self.assertEqual((result["run"]["id"], len(result["reasons"])), (2, 1))
        records += [second]
        self.expect(v.FAILED, records, [why(first), why(second)])  # 写了原因也不能把失败变成通过
        records += [run(4, "passed")]
        self.expect(v.NEEDS_REASON, records, [why(first)])
        self.expect(v.NEEDS_REASON, records, [why(second)])  # 每次失败都要有说明
        self.expect(v.PASSED, records, [why(first), why(second)])

    def test_same_number_in_another_source_is_another_failure(self):
        here, there = run(1, "failed"), run(1, "failed", source="two")
        self.expect(v.NEEDS_REASON, [here, there, run(2, "passed")], [why(here)])

    def test_unknown_cause_until_rewritten(self):
        failed = run(1, "failed")
        records = [failed, run(2, "passed")]
        self.expect(v.UNKNOWN_CAUSE, records, [why(failed, cause="unknown")])
        self.expect(v.PASSED, records, [why(failed, cause="unknown"), why(failed)])
        self.expect(v.UNKNOWN_CAUSE, records, [why(failed), why(failed, cause="unknown")])
        later = run(3, "failed")
        self.expect(v.UNKNOWN_CAUSE, records + [later, run(4, "passed")], [why(failed, cause="unknown"), why(later)])

    def test_incomplete_reasons_do_not_count(self):
        failed = run(1, "failed")
        records = [failed, run(2, "passed")]
        for bad in (why(failed, cause="source"), why(failed, cause="luck"), why(failed, note=" ")):
            with self.subTest(bad=bad):
                self.expect(v.NEEDS_REASON, records, [bad])
        self.expect(v.PASSED, records, [why(failed, cause="source", ref="报告.md")])

    def test_version_must_contain_every_related_commit(self):
        self.expect(v.VERSION_OLD, [run(1, "passed", commit=OLD)])
        self.expect(v.PASSED, [run(1, "passed", commit=FIX)])
        self.expect(v.VERSION_OLD, [run(1, "passed", commit=FIX)], commits=(FIX, NEW))
        self.assertIn("查不到", self.expect(v.VERSION_UNKNOWN, [run(1, "passed", commit=GONE)])["reason"])

    def test_old_version_does_not_change_the_result_but_failures_are_listed(self):
        for records in (
            [run(1, "passed"), run(2, "failed", commit=OLD)],
            [run(2, "failed", commit=OLD), run(3, "passed")],
        ):
            result = self.expect(v.PASSED, records)
            self.assertEqual(([r["id"] for r in result["ignored"]], result["failures"]), ([2], []))
        self.expect(v.FAILED, [run(1, "failed"), run(2, "passed", commit=OLD)])
        self.assertIn(
            "run 1 在旧版本上失败过",
            self.expect(v.VERSION_OLD, [run(1, "failed", commit=OLD), run(2, "passed", commit=OLD)])["reason"],
        )

    def test_old_version_seen_later_cancels_a_record_without_version(self):
        for status in ("failed", "passed", "incomplete"):
            with self.subTest(status=status):
                self.expect(v.VERSION_OLD, [legacy(1, "passed"), run(2, status, commit=OLD)])
                self.expect(v.PASSED, [run(1, "passed"), run(2, status, commit=OLD)])  # 版本明确的通过不受影响
        self.expect(v.PASSED_UNBOUND, [run(1, "failed", commit=OLD), legacy(2, "passed")])  # 之后才升级的服务
        self.expect(v.FAILED, [legacy(1, "failed"), run(2, "passed", commit=OLD)])  # 旧记录的失败不能这样抵消
        self.expect(v.FAILED, [run(1, "failed"), legacy(2, "passed"), run(3, "passed", commit=OLD)])

    def test_records_without_version_after_the_field_appeared(self):
        since = {"versioned_since": {"one": 5}}
        self.expect(v.PASSED_UNBOUND, [legacy(4, "passed")], **since)
        self.expect(v.VERSION_UNKNOWN, [legacy(6, "passed")], **since)
        self.expect(v.PASSED_UNBOUND, [legacy(6, "passed", source="two")], **since)  # 各库各算
        self.expect(v.FAILED, [run(5, "passed"), legacy(6, "failed")], **since)

    def test_unresolved_failure(self):
        for records, expected in (
            ([run(1, "failed", commit=OLD)], True),
            ([run(1, "failed", commit=OLD), run(2, "passed", commit=None)], True),
            ([run(1, "failed")], True),
            ([run(1, "failed", commit=OLD), run(2, "passed")], False),
            ([run(1, "passed", commit=OLD)], False),
            ([run(1, "incomplete")], False),
            ([], False),
        ):
            with self.subTest(records=records):
                self.assertEqual(v.unresolved_failure(self.judge(records)), expected)

    def test_excluded_records_are_only_listed(self):
        result = self.expect(v.PASSED, [run(1, "passed"), dict(run(2, "failed"), excluded=True)])
        self.assertEqual([r["id"] for r in result["excluded"]], [2])
        self.expect(v.FAILED, [run(1, "failed"), dict(run(2, "passed"), excluded=True)])

    def test_unknown_version_failure_counts_but_pass_does_not(self):
        for commit in (None, "abc", 7, "A" * 40, GONE):
            with self.subTest(commit=commit):
                self.expect(v.VERSION_UNKNOWN, [run(1, "passed", commit=commit)])
                self.expect(
                    v.FAILED, [run(1, "passed"), run(2, "failed", commit=commit), run(3, "passed", commit=commit)]
                )
                self.expect(v.NEEDS_REASON, [run(1, "failed", commit=commit), run(2, "passed")])

    def test_unknown_version_pass_counts_when_no_version_is_required(self):
        free = {"commits": (), "require_version": False}
        unknown = run(2, "passed", commit=None)
        self.expect(v.PASSED_UNKNOWN, [unknown], **free)
        self.expect(v.VERSION_UNKNOWN, [unknown], commits=())  # 不传参数就是严格规则
        self.assertEqual(self.expect(v.PASSED, [run(1, "passed"), unknown], **free)["run"]["id"], 1)
        self.expect(v.PASSED_UNBOUND, [legacy(1, "passed"), unknown], **free)
        self.expect(v.FAILED, [unknown, run(3, "failed", commit=None)], **free)
        failed = run(1, "failed")
        self.expect(v.NEEDS_REASON, [failed, unknown], **free)
        self.expect(v.PASSED_UNKNOWN, [failed, unknown], [why(failed)], **free)

    def test_records_without_version_field_count_but_are_marked(self):
        self.expect(v.PASSED_UNBOUND, [legacy(1, "passed")])
        self.expect(v.FAILED, [run(1, "passed"), legacy(2, "failed")])
        self.assertEqual(self.expect(v.PASSED, [run(1, "passed"), legacy(2, "passed")])["run"]["id"], 1)
        self.expect(
            v.PASSED_UNBOUND, [run(1, "passed"), legacy(2, "failed"), legacy(3, "passed")], [why(legacy(2, "failed"))]
        )

    def test_unfinished_runs_do_not_change_the_result(self):
        for status in ("incomplete", "skipped"):
            with self.subTest(status=status):
                self.expect(v.FAILED, [run(1, "failed"), run(2, status)])
                self.expect(v.NEEDS_REASON, [run(1, "failed"), run(2, status), run(3, "passed")])
                self.assertEqual(len(self.expect(v.PASSED, [run(1, "passed"), run(2, status)])["incomplete"]), 1)
                self.assertIn("没跑完", self.expect(v.MISSING, [run(1, status)])["reason"])

    def test_same_second(self):
        self.expect(v.NEEDS_REASON, [run(1, "failed", ts=100), run(2, "passed", ts=100)])
        for one, two in (("one", "two"), ("two", "one")):  # 分不出先后时按失败算
            self.expect(v.FAILED, [run(9, "failed", ts=100, source=one), run(1, "passed", ts=100, source=two)])


if __name__ == "__main__":
    unittest.main()
