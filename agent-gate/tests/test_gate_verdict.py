"""门禁判定：最近一次结果、失败原因、被测版本。用临时 Git 仓库和构造的历史库。

运行：python3 -m unittest discover -s agent-gate/tests
"""

import json
import os
import shutil
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gate import gate  # noqa: E402
from test_gate_probe import ProbeCase  # noqa: E402

NO_FIELD = object()


class VerdictCase(ProbeCase):
    def setUp(self):
        super().setUp()
        self.affected([{"id": "K", "commits": [self.c2]}])
        self.clock = int(time.time()) - 500
        # 这里不测源项目改动检查，每个用例只拍一次快照，省掉大部分 git 调用
        real, snapshots = gate.source_snapshot, {}
        patcher = patch.object(
            gate,
            "source_snapshot",
            lambda repo, skip=None: snapshots.get(repo) or snapshots.setdefault(repo, real(repo, skip)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_case(self, status, version=NO_FIELD, case="K", db=None, **metadata):
        """写一条运行，时间依次往后；version 不给就是没有版本字段的旧记录。"""
        self.clock += 1
        if version is not NO_FIELD:
            metadata.update(sourceCommit=version, sourceCommitFrom="isolated" if version else None)
        run_id = self.record(status, {case: status}, db=db, ts=self.clock)
        conn = sqlite3.connect(str(db or self.db))
        conn.execute("UPDATE runs SET metadata_json=? WHERE id=?", (json.dumps(metadata), run_id))
        conn.commit()
        conn.close()
        return run_id

    def begin(self):
        """开始验收，并把提交覆盖说明清楚，只剩案例 K 决定能不能结束。"""
        self.start_range()
        self.clock = int(time.time())
        for sha in (self.c1, self.c2, self.c3):
            self.ok("skip-commit", sha, "--reason", "只看案例")
        self.ok("add", "A", "说明")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())

    def explain(self, cause="env", *extra):
        return self.ok("explain-retry", "K", "--cause", cause, "--note", "服务当时在重启", *extra)

    def pending(self):
        return json.loads(self.ok("pending", "src", "--json"))[0]["cases"]["K"]


class HistoryTest(VerdictCase):
    def test_pass_then_fail_is_not_a_pass(self):
        self.affected([{"id": "K", "commits": [self.c2]}, {"id": "N", "commits": [self.c2]}])
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.run_case("passed", self.c3)
        failed = self.run_case("failed", self.c3)
        self.begin()
        self.assertIn("K（run %d 失败" % failed, self.deny("finish"))
        self.assertIn("最近一次失败 1 个：K", self.ok("status"))
        # 失败了再说明不跑：可以结束，但最多 ⚠️；没跑过的 N 仍按原来的说法列出
        self.ok("skip-case", "K", "N", "--reason", "需要用户批准写数据")
        self.assertIn("说明不跑 1，还差 0，失败后说明不再跑 1", self.ok("status"))
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertIn(
            "必测案例失败了、说明不再跑（1 个，不能得到 ✅）：K（run 2 失败）。理由：需要用户批准写数据", summary
        )
        self.assertIn("必测案例未跑（1 个）：N。理由", summary)
        entry = self.ledger()[-1]
        self.assertIsNone(entry["accepted_to"])
        self.assertEqual((entry["gaps"]["abandoned_cases"], entry["gaps"]["skipped_cases"]), (["K"], ["N"]))
        self.assertIn("必测案例失败后说明不再跑 1 个（K）", self.ok("pending"))
        self.assertIn("共 3 个提交", self.ok("start", "--goal", "再验收", "--since-last"))
        self.ok("abort", "--reason", "换成手动", "--user-quote", "我自己验收")
        self.assertIn("其中失败过的 1 个：K", self.ok("accept", "--note", "手测", "--user-quote", "缺口我看过了"))
        entry = self.ledger()[-1]
        self.assertEqual((entry["failed_cases"], entry["missing_cases"]), (["K"], ["K", "N"]))

    def test_skip_case_that_never_ran_can_still_be_green(self):
        self.begin()
        self.ok("skip-case", "K", "--reason", "需要用户批准写数据")
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertNotIn("不再跑", summary)

    def test_fail_then_pass_needs_a_reason(self):
        failed = self.run_case("failed", self.c3)
        passed = self.run_case("passed", self.c3)
        self.begin()
        self.assertIn("还没写原因：K（run %d 失败，run %d 通过）" % (failed, passed), self.deny("finish"))
        self.ok("skip-case", "K", "--reason", "不想写原因")
        self.assertIn("还没写原因", self.deny("finish"))  # 不能用“不跑”绕过
        self.explain()
        self.assertIn("已写原因 K", self.ok("status"))
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertIn("K：run %d 失败，run %d 通过。原因：环境，服务当时在重启" % (failed, passed), summary)

    def test_new_failure_needs_a_new_reason(self):
        self.run_case("failed", self.c3)
        self.run_case("passed", self.c3)
        self.begin()
        self.explain()
        self.assertIn("全部条件已满足", self.ok("status"))
        self.run_case("failed", self.c3)
        self.assertIn("失败", self.deny("check"))
        self.run_case("passed", self.c3)
        self.assertIn("还没写原因", self.deny("check"))
        self.explain("data")
        self.assertIn("✅ 完成", self.ok("finish"))

    def test_unknown_cause_finishes_without_green(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.run_case("failed", self.c3)
        self.run_case("passed", self.c3)
        self.begin()
        self.explain("unknown")
        self.ok("skip-case", "K", "--reason", "换个办法绕过")
        self.assertIn("失败原因不明 1 个：K", self.ok("status"))
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        entry = self.ledger()[-1]
        self.assertIsNone(entry["accepted_to"])
        self.assertEqual(entry["gaps"]["unknown_cases"], ["K"])
        self.assertIn("失败原因不明 1 个（K）", self.ok("pending"))

    def test_version_must_contain_the_change(self):
        self.run_case("passed", self.c1)
        self.begin()
        self.assertIn("版本 %s 不含相关改动" % self.c1[:10], self.deny("finish"))
        self.run_case("passed", "f" * 40)  # 源项目里没有的提交：不崩溃，按版本不明处理
        self.assertIn("查不到", self.deny("finish"))
        self.run_case("passed", self.c2)
        old = self.run_case("failed", self.c1)  # 旧版本上的失败不算到新版本头上，但要列出来
        line = "在不含相关改动的版本上失败过、没有计入 1 个：K（run %d）" % old
        self.assertIn(line, self.ok("status"))
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertIn(line, summary)

    def test_failure_on_an_unknown_commit_still_counts(self):
        self.run_case("passed", self.c3)
        self.run_case("failed", "f" * 40)
        self.begin()
        self.assertIn("失败", self.deny("finish"))

    def test_failure_counts_when_git_cannot_answer(self):
        self.run_case("passed", self.c3)
        self.run_case("failed", self.c1)
        self.begin()
        real = gate.version_contains

        def flaky(repo, versions):
            contains = real(repo, versions)
            return lambda a, b: None if b == self.c1 else contains(a, b)

        with patch.object(gate, "version_contains", flaky):
            self.assertIn("失败", self.deny("finish"))
        (self.src / ".git" / "objects").rename(self.src / ".git" / "gone")  # git 真的出错：什么版本都证明不了
        verdicts, _ = gate.judge_cases(gate.load_config(), "src", {"K": {"after": 1, "commits": [self.c2]}})
        self.assertEqual(verdicts["K"]["state"], "failed")

    def test_old_service_seen_after_a_legacy_pass_cancels_it(self):
        self.run_case("passed")
        failed = self.run_case("failed", self.c1)
        self.begin()
        self.assertIn("run %d 的版本 %s 不含相关改动" % (failed, self.c1[:10]), self.deny("finish"))
        self.assertIn("没有计入 1 个：K", self.ok("status"))

    def test_skip_after_a_failure_on_an_old_version_is_not_green(self):
        self.affected([{"id": "K", "commits": [self.c1, self.c3]}])
        self.ok("accept", "--to", self.c0, "--note", "起点")
        failed = self.run_case("failed", self.c2)
        self.begin()
        self.ok("skip-case", "K", "--reason", "不想再跑了")
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertIn("说明不再跑（1 个，不能得到 ✅）：K（", summary)
        self.assertIn("run %d 在旧版本上失败过" % failed, summary)
        self.assertNotIn("必测案例未跑", summary)
        self.assertEqual(self.ledger()[-1]["gaps"]["abandoned_cases"], ["K"])
        self.assertIn("没有计入 1 个：K（run %d）" % failed, self.ok("pending"))

    def test_legacy_record_written_after_the_field_appeared(self):
        self.run_case("passed", self.c3, case="OTHER")
        self.begin()
        self.run_case("passed")
        self.assertIn("版本不明", self.deny("finish"))

    def test_unknown_version_pass_is_not_evidence(self):
        run_id = self.run_case("passed", None)
        self.begin()
        self.assertIn("run %d 的版本不明" % run_id, self.deny("finish"))
        self.assertIn("跑的版本不明 1 个：K", self.ok("status"))
        self.run_case("passed", self.c3)
        self.assertIn("全部条件已满足", self.ok("status"))
        self.run_case("failed", None)  # 版本不明的失败照样算
        self.assertIn("失败", self.deny("finish"))

    def test_case_without_commits_needs_the_whole_range(self):
        self.affected([{"id": "K"}])
        self.run_case("passed", self.c2)
        self.begin()
        self.assertIn("不含相关改动", self.deny("finish"))
        self.run_case("passed", self.c3)
        self.assertIn("✅ 完成", self.ok("finish"))

    def test_legacy_records_count_and_are_reported(self):
        self.run_case("passed")
        self.begin()
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertIn("旧记录没绑定提交 1 个：K；确认当时服务已经是新代码", summary)

    def test_legacy_record_during_the_task_also_asks_to_confirm(self):
        self.begin()
        self.run_case("passed")
        self.assertIn("确认当时服务已经是新代码", self.ok("finish"))

    def test_bound_record_is_not_reported_as_unbound(self):
        self.run_case("passed", self.c3)
        self.begin()
        summary = self.ok("finish")
        self.assertNotIn("没绑定提交", summary)
        self.assertNotIn("确认当时服务已经是新代码", summary)

    def test_incomplete_between_does_not_hide_the_failure(self):
        self.run_case("failed", self.c3)
        self.run_case("incomplete", self.c3)
        self.run_case("passed", self.c3)
        self.run_case("incomplete", self.c3)
        self.begin()
        self.assertIn("还没写原因", self.deny("finish"))
        self.assertIn("最近有没跑完的 1 个", self.ok("status"))

    def test_two_history_databases_are_merged(self):
        other = self.root / "data" / "q" / "run_history.db"
        other.parent.mkdir()
        shutil.copy(str(self.db), str(other))
        self.run_case("passed", self.c3)
        self.run_case("failed", self.c3, db=other)
        self.begin()
        self.assertIn("失败", self.deny("finish"))
        self.run_case("passed", self.c3)
        self.assertIn("还没写原因", self.deny("finish"))
        self.explain()
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        # 两个库都有 run 1，要写明是哪个库
        self.assertIn("K：run data/q/run_history.db#1 失败，run data/p/run_history.db#2 通过", summary)

    def test_rejected_environment_does_not_clear_a_failure(self):
        self.run_case("failed", self.c3)
        self.run_case("passed", self.c3, environmentSourceAcceptance=False)
        self.run_case("failed", self.c3, environmentSourceAcceptance=False)
        self.begin()
        self.assertIn("失败", self.deny("finish"))
        self.assertIn("运行环境不能当验收证据、没有计入 2 条（其中失败 1 条）：K（run 2、3）", self.ok("status"))
        self.run_case("passed", self.c3)
        self.explain()
        self.assertIn("没有计入 2 条", self.ok("finish"))

    def test_many_versions_need_one_git_call(self):
        for version in (self.c1, self.c2, self.c3, "f" * 40) * 3:
            self.run_case("passed", version)
        real, calls = gate.subprocess.run, []

        def spy(argv, *args, **kwargs):
            calls.append((argv, kwargs))
            return real(argv, *args, **kwargs)

        with patch.object(gate.subprocess, "run", spy):
            verdicts, _ = gate.judge_cases(
                gate.load_config(),
                "src",
                {"K": {"after": 1, "commits": [self.c2, self.c3]}, "N": {"after": 1, "commits": [self.c1]}},
            )
        self.assertEqual(verdicts["K"]["state"], "passed")
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][1]["env"]["GIT_OPTIONAL_LOCKS"], "0")

    def test_failure_before_the_commit_time_is_not_lost(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.clock -= 5000  # 提交来自时钟偏快的机器：运行时间反而更早
        failed = self.run_case("failed", self.c3)
        self.clock = int(time.time()) - 100
        self.run_case("passed", self.c3)
        self.assertIn("K（run %d 失败" % failed, self.ok("pending"))
        self.begin()
        self.assertIn("还没写原因", self.deny("finish"))

    def test_pending_uses_the_same_rules(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.run_case("passed", self.c1)
        self.assertIsNone(self.pending()["run"])
        self.run_case("passed", self.c3)
        self.assertIsNotNone(self.pending()["run"])
        self.run_case("failed", self.c3)
        self.assertIsNone(self.pending()["run"])
        self.assertIn("待跑 1 个", self.ok("pending"))
        self.run_case("passed", self.c3)
        self.assertIsNone(self.pending()["run"])
        self.assertIn("还没写原因 1 个：K", self.ok("remind"))
        self.begin()
        self.explain()
        self.assertIsNotNone(self.pending()["run"])
        self.assertIn("已写原因 K", self.ok("pending"))


class EvidenceTest(VerdictCase):
    def test_registered_evidence_does_not_outlive_a_later_failure(self):
        self.start_range()
        self.clock = int(time.time())
        self.ok("add", "A", "必测", "--covers", self.c1, self.c2, self.c3)
        good = self.run_case("passed", self.c3)
        self.ok("done", "A", "--result", "pass", "--evidence", "run:%d" % good)
        self.assertIn("全部条件已满足", self.ok("status"))
        self.run_case("failed", self.c3)
        self.assertIn("失败", self.deny("finish"))
        self.ok("skip-case", "K", "--reason", "说明不跑")  # 清单项仍拿它当通过的证据，不能放行
        self.assertIn("[A] 必测 还不能算通过：K", self.deny("finish"))

    def test_declared_and_undeclared_evidence_cases(self):
        self.ok("start", "--goal", "专项")
        self.clock = int(time.time())
        self.ok("add", "D", "声明案例", "--cases", "D1")
        self.ok("add", "E", "没声明案例")
        for item, case in (("D", "D1"), ("E", "E1")):
            good = self.run_case("passed", self.c3, case=case)
            self.ok("done", item, "--result", "pass", "--evidence", "run:%d" % good)
        self.assertIn("全部条件已满足", self.ok("status"))
        for case in ("D1", "E1"):
            self.run_case("failed", self.c3, case=case)
        err = self.deny("finish")
        self.assertIn("[D] 声明案例 还不能算通过：D1", err)
        self.assertIn("[E] 没声明案例 还不能算通过：E1", err)
        for case in ("D1", "E1"):
            self.run_case("passed", self.c3, case=case)
        self.ok("explain-retry", "D1", "E1", "--cause", "unknown", "--note", "查不出来原因")
        self.assertIn("⚠️ 部分完成", self.ok("finish"))

    def finish_early_case(self, case, *runs):
        """任务开始前（对必测案例 K 是提交时间之前）按顺序跑几次，再拿报告文件当证据去结束。"""
        self.clock = self.early
        numbers = [self.run_case(status, version, case=case) for status, version in runs]
        self.start_range()
        self.ok("add", "A", "一项", "--covers", self.c1, self.c2, self.c3, "--cases", case)
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        return numbers

    def test_failure_after_an_early_pass_is_not_lost(self):
        for case, early in (("K", int(time.time()) - 5000), ("D1", int(time.time()) - 500)):
            for version in (None, NO_FIELD):
                with self.subTest(case=case, version=version):
                    self.early = early
                    if case != "K":
                        self.affected([{"id": "OTHER", "commits": [self.c2]}])
                        self.run_case("passed", self.c3, case="OTHER")
                    _, failed = self.finish_early_case(case, ("passed", self.c3), ("failed", version))
                    self.assertIn("%s（run %d 失败" % (case, failed), self.deny("finish"))
                    self.ok("abort", "--reason", "换一组", "--user-quote", "下一组数据")
                    self.clear_history()

    def test_failure_before_an_early_pass_is_listed(self):
        for case, early in (("K", int(time.time()) - 5000), ("D1", int(time.time()) - 500)):
            with self.subTest(case=case):
                self.early = early
                if case != "K":
                    self.affected([{"id": "OTHER", "commits": [self.c2]}])
                    self.run_case("passed", self.c3, case="OTHER")
                failed, _ = self.finish_early_case(case, ("failed", None), ("passed", self.c3))
                line = "更早失败过、不在判定范围 1 个（共 1 条），版本不明的先列：%s（run %d）" % (case, failed)
                self.assertIn(line, self.ok("status"))
                self.assertIn(line, self.ok("finish"))
                self.clear_history()

    def test_unknown_version_is_listed_before_older_version_failures(self):
        old = [{"id": n, "ts": 100 + n, "commit": self.c1} for n in range(6)]
        empty = {"state": "passed", "ignored": [], "excluded": [], "incomplete": [], "reasons": []}
        lines = gate.verdict_lines(
            {"K": dict(empty, earlier=old), "D1": dict(empty, earlier=[{"id": 9, "ts": 1, "commit": None}])}
        )
        self.assertIn("版本不明的先列：D1（run 9）、K（run 5）", "\n".join(lines))

    def clear_history(self):
        conn = sqlite3.connect(str(self.db))
        conn.executescript("DELETE FROM runs; DELETE FROM case_results;")
        conn.close()

    def test_unknown_version_counts_only_without_a_source_range(self):
        self.ok("start", "--goal", "专项")
        self.clock = int(time.time())
        self.ok("add", "D", "声明案例", "--cases", "D1")
        good = self.run_case("passed", None, case="D1")
        self.ok("done", "D", "--result", "pass", "--evidence", "run:%d" % good)
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertIn("通过，但版本不明 1 个：D1", summary)

    def test_evidence_version_is_checked(self):
        self.start_range()
        self.clock = int(time.time())
        self.ok("add", "A", "必测", "--covers", self.c1, self.c2, self.c3)
        self.ok("add", "B", "声明", "--cases", "B1")
        for version in (None, self.c1):
            for item, case in (("A", "K"), ("B", "B1")):
                run_id = self.run_case("passed", version, case=case)
                self.ok("done", item, "--result", "pass", "--evidence", "run:%d" % run_id)
            err = self.deny("finish")
            self.assertIn("没有通过记录：K（", err)
            self.assertIn("[B] 声明 还不能算通过：B1", err)


class UnreadableHistoryTest(VerdictCase):
    def setUp(self):
        super().setUp()
        self.other = self.root / "data" / "q" / "run_history.db"
        self.other.parent.mkdir()
        shutil.copy(str(self.db), str(self.other))
        self.run_case("passed", self.c3)

    def test_broken_database_blocks_green(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.begin()
        self.assertNotIn("读不了", self.ok("status"))
        self.other.write_text("不是数据库" * 100)
        self.assertIn("data/q/run_history.db", self.ok("pending"))
        self.assertIn("运行历史库读不了：data/q/run_history.db", self.ok("status"))
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertIn("运行历史库读不了：data/q/run_history.db", summary.split("**已完成**")[0])
        entry = self.ledger()[-1]
        self.assertIsNone(entry["accepted_to"])
        self.assertIn("data/q/run_history.db", entry["gaps"]["unreadable_history"][0])
        self.assertIn("运行历史库读不了", self.ok("accept", "--note", "手测", "--user-quote", "缺口我看过了"))
        self.assertIn("unreadable_history", self.ledger()[-1])

    def test_missing_table_locked_and_missing_file(self):
        def broken(ids=("K",)):
            return gate.history_records(gate.load_config(), list(ids))[1]

        self.assertEqual(broken(), [])
        conn = sqlite3.connect(str(self.other), isolation_level=None)
        conn.execute("BEGIN EXCLUSIVE")
        with patch.object(gate, "HISTORY_TIMEOUT", 0.05):
            self.assertIn("locked", broken()[0])
        conn.execute("ROLLBACK")
        conn.execute("DROP TABLE case_results")
        conn.close()
        self.assertIn("no such table", broken()[0])
        self.assertIn("no such table", broken(ids=())[0])  # 没有案例要判定时也要报
        self.other.unlink()
        self.assertEqual(broken(), [])

    def test_database_deleted_or_added_during_the_task(self):
        self.begin()
        late = self.root / "data" / "z" / "run_history.db"
        late.parent.mkdir()
        shutil.copy(str(self.db), str(late))
        self.assertIn("新出现的运行历史库没有计入：data/z/run_history.db", self.ok("status"))
        self.other.unlink()
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertIn("data/q/run_history.db（任务开始时还在，现在不见了）", summary)
        self.assertIn("没有计入：data/z/run_history.db", summary)

    def test_evidence_in_a_broken_database_is_a_problem_not_a_crash(self):
        self.ok("start", "--goal", "专项")
        self.clock = int(time.time())
        self.ok("add", "D", "声明案例", "--cases", "D1")
        good = self.run_case("passed", self.c3, case="D1")
        self.ok("done", "D", "--result", "pass", "--evidence", "run:%d" % good)
        self.db.write_text("不是数据库" * 100)
        code, _, err = self.hook()
        self.assertEqual(code, 2)  # 钩子出错会放行，所以不能崩
        self.assertIn("核对不了运行 %d，运行历史库读不了" % good, err)


class PackEnvironmentTest(VerdictCase):
    """能当证据的环境名由所选 Pack 登记，门禁不认识具体项目。"""

    def setUp(self):
        super().setUp()
        for target in (sys.path, sys.modules):
            saved = target.copy()
            self.addCleanup(lambda t=target, s=saved: (t.clear(), t.extend(s) if isinstance(t, list) else t.update(s)))
        env = patch.dict(
            os.environ, {"PLATFORM_PACKS": "", "PLATFORM_ENV_FILE": "/dev/null", "PLATFORM_PACKS_ROOT": ""}
        )
        env.start()
        self.addCleanup(env.stop)

    def pack(self, name, body=None, **manifest):
        folder = self.root / "packs" / name
        folder.mkdir(parents=True)
        if body:
            (folder / "place.py").write_text(body)
            manifest["trust_kit"] = {"legacy_environment": "packs.%s.place:name" % name}
        (folder / "pack.json").write_text(json.dumps(dict(manifest, id=name)))

    def test_only_the_selected_pack_decides(self):
        self.assertIsNone(gate.legacy_environment())  # 没有 Pack
        self.pack("gate_sample_a", "def name():\n    return 'alpha'\n", default=True)
        self.pack("gate_sample_b")
        self.assertEqual(gate.legacy_environment(), "alpha")
        with patch.dict(os.environ, {"PLATFORM_PACKS": "gate_sample_b"}):
            self.assertIsNone(gate.legacy_environment())  # 没登记
        env_file = self.root / "local.env"
        env_file.write_text("PLATFORM_PACKS=gate_sample_b\n")
        with patch.dict(os.environ, {"PLATFORM_ENV_FILE": str(env_file)}):
            self.assertIsNone(gate.legacy_environment())

    def test_does_not_need_platform_modules(self):
        """别的平台版本没有同名函数：没登记时不报错，登记了照样读得到。"""
        with patch.dict(sys.modules, {"pack_registry": None, "platform_config": None, "timezone_config": None}):
            self.pack("gate_sample_f")
            self.pack("gate_sample_g")
            self.assertIsNone(gate.legacy_environment())  # 有几个 Pack、没有 default，但谁都没登记
            self.pack("gate_sample_h", "def name():\n    return 'alpha'\n")
            with self.assertRaisesRegex(gate.GateError, "说不清用哪个 Pack"):
                gate.legacy_environment()
            with patch.dict(os.environ, {"PLATFORM_PACKS": "gate_sample_h"}):
                self.assertEqual(gate.legacy_environment(), "alpha")

    def test_default_env_file_and_moved_packs(self):
        moved = self.root / "elsewhere"
        self.pack("gate_sample_i", "def name():\n    return 'alpha'\n")
        moved.mkdir()
        (self.root / "packs").rename(moved / "packs")
        with patch.dict(os.environ, {"PLATFORM_ENV_FILE": ""}):
            self.assertIsNone(gate.legacy_environment())
            (self.root / ".env.local").write_text(
                "# 注释\nPLATFORM_PACKS_ROOT='elsewhere/packs'\nPLATFORM_PACKS=gate_sample_i\n"
            )
            self.assertEqual(gate.legacy_environment(), "alpha")

    def test_real_read_errors_are_reported(self):
        self.pack("gate_sample_j")
        with patch.dict(os.environ, {"PLATFORM_PACKS": "gate_missing"}), self.assertRaises(gate.GateError):
            gate.legacy_environment()
        with patch.dict(os.environ, {"PLATFORM_PACKS_ROOT": "nowhere/packs"}), self.assertRaises(gate.GateError):
            gate.legacy_environment()
        (self.root / "packs/gate_sample_j/pack.json").write_text("{坏了")
        with self.assertRaises(gate.GateError):
            gate.legacy_environment()

    def test_named_environment_counts_without_a_declaration(self):
        self.pack("gate_sample_c", default=True)
        self.run_case("passed", self.c3, environment="demo")
        self.begin()
        self.assertIn("✅ 完成", self.ok("finish"))

    def test_other_environment_is_listed_not_dropped(self):
        self.pack("gate_sample_d", "def name():\n    return 'alpha'\n", default=True)
        self.run_case("failed", self.c3, environment="demo")
        self.begin()
        self.assertIn("没有计入 1 条（其中失败 1 条）：K（run 1）", self.ok("status"))
        self.run_case("passed", self.c3, environment="alpha")
        self.assertIn("✅ 完成", self.ok("finish"))

    def test_broken_declaration_blocks_green(self):
        self.pack("gate_sample_e", "def name():\n    raise OSError('坏了')\n", default=True)
        self.run_case("passed", self.c3)
        self.begin()
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertIn("Pack 的环境声明读不了（坏了）", summary)


class ExplainTest(VerdictCase):
    def test_rejects_wrong_input(self):
        base = ("explain-retry", "K", "--note", "查过日志了", "--cause")
        self.assertIn("没有进行中的门禁任务", self.deny(*base, "env"))
        self.run_case("passed", self.c3)
        self.begin()
        self.assertIn("没有算数的失败记录", self.deny(*base, "env"))
        self.run_case("failed", self.c3)
        self.assertIn(
            "不在本次要判定的案例里", self.deny("explain-retry", "X9", "--note", "查过日志了", "--cause", "env")
        )
        self.assertIn("--note", self.deny("explain-retry", "K", "--note", " ", "--cause", "env"))

    def test_source_needs_a_real_reference(self):
        self.run_case("failed", self.c3)
        self.run_case("passed", self.c3)
        self.run_case("passed", self.c3, case="REG-1")
        self.begin()
        base = ("explain-retry", "K", "--note", "两处同时保存会死锁", "--cause", "source")
        self.assertIn("--ref", self.deny(*base))
        self.assertIn("找不到", self.deny(*base, "--ref", "REG-2"))
        self.assertIn("不能是案例自己", self.deny(*base, "--ref", "K"))
        self.assertIn("必须放在这些目录下", self.deny(*base, "--ref", "artifacts/../agent-gate/project.json"))
        self.ok(*base, "--ref", "REG-1")
        (self.root / "artifacts" / "bug.md").write_text("死锁")
        self.ok(*base, "--ref", "artifacts/bug.md")
        self.assertIn("（见 artifacts/bug.md）", self.ok("finish"))

    def test_state_file_from_before_this_change(self):
        self.run_case("failed")
        self.run_case("passed")
        self.begin()
        run = json.loads(self.state().read_text())
        del run["retry_reasons"]
        self.state().write_text(json.dumps(run))
        self.assertIn("还没写原因", self.ok("status"))
        self.explain()
        self.assertIn("✅ 完成", self.ok("finish"))


if __name__ == "__main__":
    unittest.main()
