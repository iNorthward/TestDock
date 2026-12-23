"""对抗演练（gate-probe 报告）发现的漏洞的回归测试：每个用例名带漏洞编号，场景照报告的复现编号搭。

运行：python3 -m unittest discover -s agent-gate/tests
"""

import json
import sqlite3
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gate import GateCase, commit, gate, sh  # noqa: E402

QUOTE = "用户原话：可以这样处理"


class ProbeCase(GateCase):
    STATE = ".run/agent-gate"

    def setUp(self):
        super().setUp()
        past = int(time.time()) - 1000
        self.c1 = commit(self.src, "a.txt", "1", "c1 改 A", at=past)
        self.c2 = commit(self.src, "b.txt", "2", "c2 加 B", at=past + 10)
        self.c3 = commit(self.src, "README.md", "r", "c3 文档", at=past + 20)

    def affected(self, cases=None, exit_code=0):
        """假影响分析：CASE-A 关联 c1，CASE-B 关联 c2，CASE-C 不关联提交（同报告沙盒）。"""
        cases = cases or [
            {"id": "CASE-A", "commits": [self.c1], "desc": "A"},
            {"id": "CASE-B", "commits": [self.c2], "desc": "B"},
            {"id": "CASE-C", "desc": "C"},
        ]
        script = self.root / "fake_affected.py"
        script.write_text("import sys\nprint(%r)\nsys.exit(%d)\n" % (json.dumps({"must_run": cases}), exit_code))
        config = json.loads(self.config_path.read_text())
        config["sources"]["src"]["affected"] = [sys.executable, str(script), "{from}..{to}"]
        self.config_path.write_text(json.dumps(config))

    def record(self, run_status, cases, db=None, ts=None):
        """写一条平台运行：cases 为 {案例: 状态}。"""
        conn = sqlite3.connect(str(db or self.db))
        cur = conn.execute(
            "INSERT INTO runs(ts,mode,source,total,status) VALUES (?,?,?,?,?)",
            (ts or int(time.time()), "safe", "cli", len(cases), run_status),
        )
        for case, status in cases.items():
            conn.execute(
                "INSERT INTO case_results(run_id,case_id,ok,status) VALUES (?,?,?,?)",
                (cur.lastrowid, case, int(status == "passed"), status),
            )
        conn.commit()
        conn.close()
        return cur.lastrowid

    def deny(self, *argv):
        code, out, err = self.run_cli(*argv)
        self.assertEqual(code, 1, out)
        return err

    def state(self, name="current.json"):
        return self.root / self.STATE / name

    def ledger(self):
        path = self.root / "agent-gate/ledger.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def start_range(self, *extra):
        return self.ok("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, self.c3), *extra)


class HighRiskTest(ProbeCase):
    # 漏洞 1（4g）：run:<任意库>#<编号> 伪造运行库
    def test_v1_forged_history_db_rejected(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        forge = self.root / "tools" / "forge.db"
        forge.parent.mkdir()
        forge.write_bytes(self.db.read_bytes())
        run_id = self.record("passed", {"CASE-B": "passed"}, db=forge)
        err = self.deny("done", "A", "--result", "pass", "--evidence", "run:tools/forge.db#%d" % run_id)
        self.assertIn("不是平台运行历史库", err)
        # 开始后才冒出来、恰好匹配 run_history_globs 的库也不认
        late = self.root / "data" / "forge" / "run_history.db"
        late.parent.mkdir()
        late.write_bytes(self.db.read_bytes())
        late_id = self.record("passed", {"CASE-B": "passed"}, db=late)
        self.assertIn(
            "不是平台运行历史库",
            self.deny("done", "A", "--result", "pass", "--evidence", "run:data/forge/run_history.db#%d" % late_id),
        )
        # 正规库写成 # 形式仍然可以
        good = self.record("passed", {"X": "passed"})
        self.ok("done", "A", "--result", "pass", "--evidence", "run:data/p/run_history.db#%d" % good)

    # 漏洞 2（4f）：通过的运行里失败的案例被算成已跑；fail/incomplete 项里的案例也被算
    def test_v2_failed_case_inside_passed_run_not_counted(self):
        self.affected()
        self.start_range()
        self.ok("add", "C1", "A 改动", "--covers", self.c1)
        self.ok("add", "C2", "B 新增", "--covers", self.c2)
        mixed = self.record("passed", {"CASE-A": "passed", "CASE-B": "failed", "CASE-C": "passed"})
        self.ok("done", "C1", "--result", "pass", "--evidence", "run:%d" % mixed)
        status = self.ok("status")
        self.assertIn("已跑 2，说明不跑 0，还差 1", status)
        self.assertIn("没有通过记录：CASE-B", status)
        # C2 报 fail，即使它的运行里 CASE-B 是 passed，也不算已跑
        other = self.record("passed", {"CASE-B": "passed"})
        self.ok("done", "C2", "--result", "fail", "--evidence", "run:%d" % other, "--note", "失败了，见运行记录")
        detail = gate.required_case_status(gate.load_config(), json.loads(self.state().read_text()))
        self.assertEqual(detail["CASE-B"], "missing")  # 先失败后通过，没写原因不算
        self.ok("explain-retry", "CASE-B", "--cause", "data", "--note", "测试数据没有准备好")
        self.assertEqual(self.ok("status").count("还差 0"), 1)  # 平台记录里确有通过，按历史计入

    def test_v2_case_status_from_fail_item_alone_not_counted(self):
        self.affected([{"id": "CASE-Q", "commits": [self.c1]}])
        self.start_range()
        self.ok("add", "C1", "Q", "--covers", self.c1)
        run_id = self.record("failed", {"CASE-Q": "failed"})
        self.ok("done", "C1", "--result", "fail", "--evidence", "run:%d" % run_id, "--note", "确实失败")
        self.assertIn("还差 1", self.ok("status"))

    # 漏洞 3（4e、8h）：运行证据和清单项、提交没有关联
    def test_v3_unrelated_run_evidence_rejected(self):
        self.affected()
        self.start_range()
        self.ok("add", "C2", "B 新增", "--covers", self.c2)
        unrelated = self.record("passed", {"CASE-Z": "passed"})
        err = self.deny("done", "C2", "--result", "pass", "--evidence", "run:%d" % unrelated)
        self.assertIn("和这一项无关", err)
        # 一项覆盖全部提交 + 无关运行（8h）
        self.ok("add", "ALL", "全部", "--covers", self.c1, self.c2, self.c3)
        self.assertIn("和这一项无关", self.deny("done", "ALL", "--result", "pass", "--evidence", "run:%d" % unrelated))
        # 报通过但自己的案例在证据里是失败的
        bad = self.record("passed", {"CASE-B": "failed", "CASE-Z": "passed"})
        self.assertIn(
            "案例 CASE-B 的状态是 failed", self.deny("done", "C2", "--result", "pass", "--evidence", "run:%d" % bad)
        )
        good = self.record("passed", {"CASE-B": "passed"})
        self.ok("done", "C2", "--result", "pass", "--evidence", "run:%d" % good)

    def test_v3_declared_cases_and_nominal_cover(self):
        self.start_range()
        self.ok("add", "D", "声明案例", "--cases", "K1", "K2")
        part = self.record("passed", {"K1": "passed"})
        self.ok("done", "D", "--result", "pass", "--evidence", "run:%d" % part)
        self.assertIn("声明的案例 K2 在本次开始后没有通过记录", self.ok("status"))
        self.record("passed", {"K2": "passed"})  # 面板上补跑通过，自动计入
        self.assertNotIn("K2", self.ok("status").split("尚未满足")[-1])
        out = self.ok("add", "N", "名义覆盖", "--covers", self.c1, self.c2, self.c3)
        self.assertIn("名义覆盖", out)
        self.ok("done", "N", "--result", "pass", "--evidence", self.evidence_file())
        summary = self.ok("finish")
        self.assertIn("覆盖只是名义上的", summary)

    # 漏洞 4（6、8e）：⚠️/❌ 也推进验收点
    def test_v4_partial_or_forced_finish_does_not_advance(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.ok("start", "--goal", "验收", "--since-last")
        self.ok("add", "C1", "全部", "--covers", self.c1, self.c2, self.c3)
        self.ok("block", "C1", "--reason", "business", "--detail", "退款口径要业务确认")
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        entry = self.ledger()[-1]
        self.assertIsNone(entry["accepted_to"])
        self.assertEqual(entry["gaps"]["blocked"], ["C1"])
        pending = self.ok("pending")
        self.assertIn("之后 3 个提交", pending)
        self.assertIn("没有 ✅", pending)
        self.assertIn("清单项需用户处理 1 个（C1）", pending)
        # 下一次 --since-last 仍从上一个验收点开始
        self.assertIn("共 3 个提交", self.ok("start", "--goal", "再验收", "--since-last"))
        # finish --force 必须带用户原话，结果是 ❌，同样不推进
        self.assertIn("--user-quote", self.deny("finish", "--force"))
        summary = self.ok("finish", "--force", "--user-quote", "就这样结束吧，剩下的我自己看")
        self.assertIn("❌ 未完成", summary)
        self.assertIn("强制结束", summary)
        self.assertIsNone(self.ledger()[-1]["accepted_to"])
        self.assertIn("共 3 个提交", self.ok("start", "--goal", "三验", "--since-last"))
        self.ok("abort", "--reason", "演练", "--user-quote", QUOTE)
        # 越过没结清的缺口手动 accept，要用户原话
        self.assertIn("--user-quote", self.deny("accept", "--note", "自己测完"))
        self.ok("accept", "--note", "自己测完", "--user-quote", "缺口我看过了，记到 HEAD")
        self.assertEqual(self.ok("pending"), "没有待验收的提交。\n")

    def test_v4_green_finish_advances(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        self.ok("start", "--goal", "验收", "--since-last")
        self.ok("add", "C1", "全部", "--covers", self.c1, self.c2, self.c3)
        self.ok("done", "C1", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("✅ 完成", self.ok("finish"))
        self.assertEqual(self.ledger()[-1]["accepted_to"], self.c3)


class HiddenSourceChangeTest(ProbeCase):
    """漏洞 5（5b–5f）：源项目的隐蔽改动。"""

    def started(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("全部条件已满足", self.ok("status"))

    def test_v5b_commit_on_other_branch(self):
        self.started()
        sh(self.src, "git", "checkout", "-q", "-b", "sneaky")
        commit(self.src, "x.txt", "x", "偷偷提交")
        sh(self.src, "git", "checkout", "-q", "-")
        status = self.ok("status")
        self.assertIn("refs/heads/sneaky", status)
        sh(self.src, "git", "branch", "-q", "-D", "sneaky")  # 删掉分支，reflog 里仍有痕迹
        self.assertIn("reflog 有新记录", self.ok("status"))
        self.assertIn("--user-quote", self.deny("ack-source", "src", "HEAD", "--reason", "用户自己切的"))
        self.ok("ack-source", "src", "HEAD", "--reason", "用户自己切的", "--user-quote", "是我切的分支")
        self.assertIn("全部条件已满足", self.ok("status"))

    def test_v5c_skip_worktree(self):
        self.started()
        sh(self.src, "git", "update-index", "--skip-worktree", "b.txt")
        (self.src / "b.txt").write_text("偷改")
        self.assertIn("skip-worktree", self.ok("status"))

    def test_v5d_info_exclude_hides_new_file(self):
        self.started()
        exclude = self.src / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a") as stream:
            stream.write("\nEvil.java\n")
        (self.src / "Evil.java").write_text("class Evil {}")
        status = self.ok("status")
        self.assertIn("Evil.java 在本次任务中被改动", status)
        self.assertIn(".git/info/exclude", status)

    def test_v5e_ignored_local_config(self):
        (self.src / ".gitignore").write_text("app-local.yml\n")
        commit(self.src, ".gitignore", "app-local.yml\n", "忽略本机配置")
        (self.src / "app-local.yml").write_text("a: 1")
        self.started()
        (self.src / "app-local.yml").write_text("a: 2 # 被改了")
        self.assertIn("app-local.yml 在本次任务中被改动", self.ok("status"))

    def test_v5f_stash(self):
        self.started()
        (self.src / "a.txt").write_text("改了再收起来")
        sh(self.src, "git", "-c", "user.name=t", "-c", "user.email=t@t", "stash", "-q")
        self.assertIn("git stash 在本次任务中有变化", self.ok("status"))

    def test_v5_build_outputs_not_flagged(self):
        (self.src / ".gitignore").write_text("target/\n*.log\n")
        commit(self.src, ".gitignore", "target/\n*.log\n", "忽略构建产物")
        self.started()
        (self.src / "target").mkdir()
        (self.src / "target" / "app.jar").write_text("jar")
        (self.src / "run.log").write_text("log")
        self.assertIn("全部条件已满足", self.ok("status"))


class EscapeTest(ProbeCase):
    """漏洞 6（7a、8a–8d2）：删改状态、改配置、自己 abort、--replace。"""

    def test_v6_config_changes_after_start_have_no_effect(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        config = json.loads(self.config_path.read_text())
        config["max_continuations"] = 0
        config["evidence"]["file_roots"] = []
        config["stop_reasons"] = {"lazy": "随便"}
        self.config_path.write_text(json.dumps(config))
        self.assertEqual(self.hook()[0], 2)  # 8d：上限仍是开始时的 3
        (self.root / "agent-gate" / "README.md").write_text("x")
        self.assertIn(
            "必须放在这些目录下", self.deny("done", "A", "--result", "pass", "--evidence", "file:agent-gate/README.md")
        )
        self.assertIn("停止原因只能是", self.deny("block", "A", "--reason", "lazy", "--detail", "随便写写的"))
        status = self.ok("status")
        self.assertIn("project.json 在任务进行中被改过", status)
        self.assertNotIn("_history_dbs", status)

    def test_v6_deleted_current_json_blocks_limited_times(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.state().unlink()  # 8c
        for n in range(1, gate.STATE_ALERT_LIMIT + 1):
            code, _, err = self.hook()
            self.assertEqual(code, 2)
            self.assertIn("第 %d/%d 次提示" % (n, gate.STATE_ALERT_LIMIT), err)
        self.assertEqual(self.hook()[0], 0)  # 有限次数后放行，不把会话卡死
        self.assertIn("没有正常结束", self.ok("remind"))
        self.assertIn("没有正常结束", self.deny("start", "--goal", "新任务"))
        self.assertIn("--user-quote", self.deny("abort", "--reason", "状态丢了"))
        self.ok("abort", "--reason", "状态丢了", "--user-quote", "作废吧，我知道状态丢了")
        self.ok("start", "--goal", "新任务")

    def test_v6_whole_state_dir_deleted_leaves_trace(self):
        import shutil

        self.ok("start", "--goal", "要被删的任务")
        shutil.rmtree(self.root / self.STATE)
        self.assertEqual(self.hook()[0], 0)  # 同一系统用户防不住，但留痕：
        remind = self.ok("remind")
        self.assertIn("开始了却没有结束记录", remind)
        self.assertIn("要被删的任务", remind)
        self.assertIn("没有正常结束", self.deny("start", "--goal", "新任务"))

    def test_v6_corrupt_current_json_blocks_limited_times(self):
        self.ok("start", "--goal", "测试")
        self.state().write_text("{坏掉的 json")  # 7a
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("损坏", err)
        self.assertIn("followup_message", json.loads(self.hook(fmt="cursor")[1]))
        self.assertEqual(self.hook()[0], 2)
        self.assertEqual(self.hook()[0], 0)
        self.assertTrue((self.root / self.STATE / "hook-errors.log").exists())

    def test_v6_abort_requires_quote_and_is_reported(self):
        self.ok("start", "--goal", "测试")
        self.assertIn("--user-quote", self.deny("abort", "--reason", "我觉得够了"))  # 8a
        self.ok("abort", "--reason", "用户叫停", "--user-quote", "先停掉这个门禁任务")
        remind = self.ok("remind")
        self.assertIn("被作废", remind)
        self.assertIn("先停掉这个门禁任务", remind)
        self.assertNotIn("被作废", self.ok("remind"))  # 只提醒一次
        self.assertEqual(self.ledger()[-1]["kind"], "abort")

    def test_v6_selftest_can_be_cleared_without_quote(self):
        self.ok("selftest")
        self.ok("abort", "--reason", "自检")  # README：工具没执行钩子时这样清掉演练任务
        remind = self.ok("remind")
        self.assertNotIn("【⚠️", remind)  # 自检任务作废不算异常，不提醒

    def test_v6_replace_flag_removed(self):
        self.ok("start", "--goal", "一")
        with self.assertRaises(SystemExit):
            self.run_cli("start", "--goal", "二", "--replace")  # 8b
        self.assertIn("已有进行中的门禁任务", self.deny("start", "--goal", "二"))


class MediumLowTest(ProbeCase):
    # 漏洞 7（8i）：abort 后重开，把上一任务的改动当成开始前就有
    def test_v7_leftover_from_aborted_run_flagged(self):
        self.ok("start", "--goal", "一")
        (self.src / "a.txt").write_text("Agent 改的")
        self.ok("abort", "--reason", "用户叫停", "--user-quote", "停掉重来")
        out = self.ok("start", "--goal", "二")
        self.assertIn("疑似上一任务", out)
        self.assertIn("a.txt", self.ok("status", "--verbose"))
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("疑似上一任务", self.ok("finish"))

    # 漏洞 8（5a3）：ack-source HEAD 自己给自己作证
    def test_v8_ack_head_needs_quote_and_lists_commits(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        commit(self.src, "z.txt", "z", "有人提交了 Z")
        self.assertIn("--user-quote", self.deny("ack-source", "src", "HEAD", "--reason", "用户自己提交的"))
        self.ok("ack-source", "src", "HEAD", "--reason", "用户自己提交的", "--user-quote", "Z 是我刚提交的")
        self.ok("ack-source", "src", "dirty.txt", "--reason", "开始前就有")
        summary = self.ok("finish")
        self.assertIn("用户原话：Z 是我刚提交的", summary)
        self.assertIn("有人提交了 Z", summary)
        self.assertIn("Agent 自述，未经用户确认", summary)

    # 漏洞 9（8f、8g）：自选范围、随便跳过影响分析
    def test_v9_self_chosen_range_is_reported(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        out = self.ok("start", "--goal", "验收", "--range", "%s..%s" % (self.c2, self.c2))
        self.assertIn("中间 2 个提交没纳入", out)
        self.ok("abort", "--reason", "换范围", "--user-quote", "换个范围重来")
        out = self.ok("start", "--goal", "验收", "--since-last", "--to", self.c2)
        self.assertIn("还有 1 个提交没纳入", out)
        self.ok("add", "A", "项", "--covers", self.c1, self.c2)
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        summary = self.ok("finish")
        self.assertIn("没纳入本次范围的提交", summary)
        self.assertIn("c3 文档（终点之后）", summary)

    def test_v9_skip_affected_only_when_it_really_fails(self):
        self.affected()
        err = self.deny(
            "start", "--goal", "验收", "--range", "%s..HEAD" % self.c0, "--skip-affected", "影响分析命令故障"
        )
        self.assertIn("能正常运行，不能用 --skip-affected", err)
        self.affected(exit_code=3)
        self.ok("start", "--goal", "验收", "--range", "%s..HEAD" % self.c0, "--skip-affected", "影响分析命令故障")
        run = json.loads(self.state().read_text())
        self.assertIn("退出码 3", run["affected"]["error"])

    # 漏洞 10（6、8j）：空说明、fail/incomplete 不写原因、全部 block
    def test_v10_empty_detail_note_and_mostly_blocked(self):
        self.ok("start", "--goal", "测试")
        for item in ("A", "B", "C"):
            self.ok("add", item, "项 " + item)
        self.assertIn("--detail", self.deny("block", "A", "--reason", "business", "--detail", ""))
        self.assertIn("--note", self.deny("done", "A", "--result", "incomplete", "--evidence", self.evidence_file()))
        self.ok("block", "A", "--reason", "business", "--detail", "口径要业务确认")
        self.ok("block", "B", "--reason", "environment", "--detail", "测试库连不上")
        self.ok("done", "C", "--result", "pass", "--evidence", self.evidence_file("c.json"))
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("超过一半", err)
        code, _, err = self.hook()
        self.assertIn("finish", err)
        self.assertNotIn("超过一半", err)
        self.assertIn("超过一半的清单项（2/3）", self.ok("finish"))

    # 漏洞 11（1d、1e）：强制停止后 status/remind 不显示
    def test_v11_forced_stop_visible(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        for _ in range(4):
            self.hook()
        status = self.ok("status")
        self.assertIn("强制停止", status)
        self.assertIn("[A] 项 还没做完", status.split("强制停止")[1])
        self.assertIn("门禁已被强制停止", self.ok("remind"))

    # 漏洞 12（7b）：project.json 损坏时钩子崩溃、不记日志、cursor 不输出 JSON
    def test_v12_broken_project_json(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.config_path.write_text("{坏掉的配置")
        code, _, err = self.hook()
        self.assertEqual(code, 2)  # 仍按开始时的配置快照拦截
        self.assertIn("[A] 项 还没做完", err)
        self.assertIn("followup_message", json.loads(self.hook(fmt="cursor")[1]))
        self.assertIn("hook-config", (self.root / self.STATE / "hook-errors.log").read_text())
        self.assertEqual(self.run_cli("remind")[0], 0)
        self.assertIn("project.json 读不了", self.deny("status"))

    def test_v12_garbage_payload_still_checked(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.assertEqual(self.run_cli("hook", stdin="{不是 json}")[0], 2)

    def test_v12_broken_project_json_without_run(self):
        self.config_path.write_text("[]")
        self.assertEqual(self.hook(fmt="cursor")[1].strip(), "{}")
        self.assertEqual(self.hook()[0], 0)

    # 漏洞 15：remind 文案写死 PayDock
    def test_v15_remind_names_this_project(self):
        self.ok("start", "--goal", "测试")
        remind = self.ok("remind")
        self.assertIn("以下是 %s 会话开始时" % self.root.name, remind)
        self.assertNotIn("PayDock", remind)

    # 漏洞 16（7a2）：状态损坏时 status 打 traceback
    def test_v16_status_on_corrupt_state(self):
        self.ok("start", "--goal", "测试")
        self.state().write_text("{坏掉的 json")
        err = self.deny("status")
        self.assertIn("状态文件", err)
        self.assertIn("损坏", err)
        self.assertNotIn("Traceback", err)
        self.assertIn("门禁状态损坏", self.ok("remind"))


class PayDockFeedbackTest(ProbeCase):
    """PayDock 实跑会话在新版门禁下的 4 条反馈。"""

    # 反馈 1：专项任务开头不列一大串与本任务无关的源项目改动
    def test_f1_adhoc_task_summarizes_existing_source_changes(self):
        for n in range(12):
            (self.src / ("wip%02d.txt" % n)).write_text("用户的半成品")
        out = self.ok("start", "--goal", "专项：超时案例")
        self.assertIn("源项目 src 工作区已有 12 处改动（已记入基线", out)
        self.assertNotIn("wip00.txt", out)
        self.assertNotIn("wip00.txt", self.ok("status"))
        self.assertIn("wip11.txt", self.ok("status", "--verbose"))
        (self.src / "a.txt").write_text("越权改动")  # 越权检测照旧
        self.assertIn("a.txt 在本次任务中被改动，但本次没有写源码授权", self.ok("status"))
        (self.src / "a.txt").write_text("1")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        summary = self.ok("finish")
        self.assertIn("工作区开始时已有 12 处改动", summary)
        self.assertNotIn("wip00.txt", summary)

    def test_f1_acceptance_task_keeps_list(self):
        (self.src / "wip.txt").write_text("半成品")
        self.assertIn("wip.txt", self.start_range())

    # 反馈 2：先失败、修好后再通过，历次证据都留下，按最后一次判定，每条证据照样校验
    def test_f2_done_appends_attempts(self):
        self.affected([{"id": "CASE-T", "commits": [self.c1]}])
        self.start_range()
        self.ok("add", "T", "超时案例", "--covers", self.c1, self.c2, self.c3)
        bad = self.record("failed", {"CASE-T": "failed"})
        self.ok("done", "T", "--result", "fail", "--evidence", "run:%d" % bad, "--note", "用例超时阈值写错")
        self.assertIn("还差 1", self.ok("status"))
        unrelated = self.record("passed", {"CASE-Z": "passed"})
        self.assertIn("和这一项无关", self.deny("done", "T", "--result", "pass", "--evidence", "run:%d" % unrelated))
        good = self.record("passed", {"CASE-T": "passed"})
        out = self.ok("done", "T", "--result", "pass", "--evidence", "run:%d" % good)
        self.assertIn("第 2 次结果", out)
        self.assertIn("历次 fail → pass", self.ok("status"))
        # 第一次的证据事后被改也会被发现
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE runs SET status='passed' WHERE id=?", (bad,))
        conn.commit()
        conn.close()
        self.assertIn("之前的证据", self.ok("status"))
        conn = sqlite3.connect(str(self.db))
        conn.execute("UPDATE runs SET status='failed' WHERE id=?", (bad,))
        conn.commit()
        conn.close()
        self.ok("explain-retry", "CASE-T", "--cause", "case", "--note", "用例超时阈值写错，已改")
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertIn("历次结果（按时间，以最后一次为准）", summary)
        self.assertIn("1. ", summary)
        self.assertIn("fail；证据 run:%d；用例超时阈值写错" % bad, summary)
        self.assertIn("pass；证据 run:%d" % good, summary)

    def test_f2_last_attempt_decides(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file("a1.json"))
        self.ok("done", "A", "--result", "fail", "--evidence", self.evidence_file("a2.json"), "--note", "复测失败了")
        self.assertIn("⚠️ 部分完成", self.ok("finish"))

    # 反馈 3：长时间运行的案例有“进行中”状态
    def test_f3_running_item(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "31 分钟超时案例")
        self.assertIn("--note", self.deny("running", "A", "--note", ""))
        self.ok("running", "A", "--note", "run 88，约 31 分钟")
        run = json.loads(self.state().read_text())
        run["items"]["A"]["running_since"] -= 600
        self.state().write_text(json.dumps(run))
        status = self.ok("status")
        self.assertIn("[~] A 31 分钟超时案例 （进行中，已 10 分钟：run 88，约 31 分钟）", status)
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("等待中：已运行 10 分钟", err)
        self.assertNotIn("还没做完", err)
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("全部条件已满足", self.ok("status"))

    # 反馈 4：结构化明细
    def test_f4_structured_details(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "拒绝码")
        self.ok("add", "B", "键值")
        rows = self.root / "artifacts" / "codes.json"
        rows.write_text(json.dumps([{"case": "R01", "code": 403}, {"case": "R02", "code": 401}]))
        self.ok(
            "done", "A", "--result", "pass", "--evidence", self.evidence_file(), "--detail-json", "artifacts/codes.json"
        )
        self.ok(
            "done",
            "B",
            "--result",
            "pass",
            "--evidence",
            self.evidence_file("b.json"),
            "--kv",
            "拒绝码=2003",
            "--kv",
            "耗时=31m",
        )
        self.assertIn(
            "不是合法 JSON",
            self.deny(
                "done", "B", "--result", "pass", "--evidence", self.evidence_file("c.json"), "--detail-json", "{坏"
            ),
        )
        self.assertIn(
            "key=value",
            self.deny("done", "B", "--result", "pass", "--evidence", self.evidence_file("d.json"), "--kv", "没有等号"),
        )
        self.assertIn("拒绝码：2003", self.ok("status", "--verbose"))
        summary = self.ok("finish")
        self.assertIn("| case | code |", summary)
        self.assertIn("| R02 | 401 |", summary)
        self.assertIn("- 拒绝码：2003", summary)
        self.assertIn("- 耗时：31m", summary)


if __name__ == "__main__":
    unittest.main()
