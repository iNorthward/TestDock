"""agent-gate 自测：在临时目录里搭假项目、假源项目和假运行历史库，不碰真实资源。

运行：python3 -m unittest discover -s agent-gate/tests（项目有定向回归时，另用 tests/test_agent_gate.py 挂进去）
"""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_gate as gate  # noqa: E402


def sh(cwd, *args):
    subprocess.run(list(args), cwd=str(cwd), check=True, capture_output=True)


def commit(repo, name, text, message, at=None):
    (repo / name).write_text(text)
    sh(repo, "git", "add", "-A")
    env = dict(os.environ)
    if at:
        env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = "@%d +0800" % at
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message],
        cwd=str(repo),
        check=True,
        capture_output=True,
        env=env,
    )
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True).stdout.strip()


class GateCase(unittest.TestCase):
    """搭好假项目、假源项目、假运行库和命令行调用的基类；具体用例在子类里。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "dock"
        self.src = base / "src"
        for repo in (self.root, self.src):
            repo.mkdir()
            sh(repo, "git", "init", "-q")
        (self.root / ".gitignore").write_text(".run/\n")
        self.c0 = commit(self.src, "a.txt", "0", "初始")
        (self.root / "agent-gate").mkdir()
        (self.root / "artifacts").mkdir()
        (self.root / "data" / "p").mkdir(parents=True)
        self.config_path = self.root / "agent-gate" / "project.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "state_dir": ".run/agent-gate",
                    "ledger": "agent-gate/ledger.jsonl",
                    "sources": {"src": {"path": str(self.src)}},
                    "evidence": {"file_roots": ["artifacts"], "run_history_globs": ["data/*/run_history.db"]},
                    "max_continuations": 3,
                }
            )
        )
        self.db = self.root / "data" / "p" / "run_history.db"
        conn = sqlite3.connect(str(self.db))
        conn.executescript("""CREATE TABLE runs(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, mode TEXT,
            suite TEXT, source TEXT, passed INTEGER, failed INTEGER, skipped INTEGER, incomplete INTEGER,
            total INTEGER, status TEXT, duration_ms INTEGER, metadata_json TEXT);
            CREATE TABLE case_results(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, case_id TEXT,
            ok INTEGER, status TEXT, subs_json TEXT, ts INTEGER, duration_ms INTEGER);""")
        conn.commit()
        conn.close()
        self.saved = (gate.ROOT, gate.CONFIG_PATH)
        gate.ROOT, gate.CONFIG_PATH = self.root, self.config_path

    def tearDown(self):
        gate.ROOT, gate.CONFIG_PATH = self.saved
        self.tmp.cleanup()

    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = gate.main(list(argv))
        finally:
            sys.stdin = old_stdin
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv):
        code, out, err = self.run_cli(*argv)
        self.assertEqual(code, 0, err)
        return out

    def hook(self, payload=None, fmt="stderr"):
        return self.run_cli("hook", "--format", fmt, stdin=json.dumps(payload or {"session_id": "s1"}))

    def record_run(self, status, cases=("C1",), ts=None):
        conn = sqlite3.connect(str(self.db))
        cur = conn.execute(
            "INSERT INTO runs(ts,mode,source,passed,total,status) VALUES (?,?,?,?,?,?)",
            (ts or int(time.time()), "safe", "cli", 1, len(cases), status),
        )
        for case in cases:
            conn.execute(
                "INSERT INTO case_results(run_id,case_id,ok,status) VALUES (?,?,?,?)", (cur.lastrowid, case, 1, status)
            )
        conn.commit()
        conn.close()
        return cur.lastrowid

    def evidence_file(self, name="r.json"):
        path = self.root / "artifacts" / name
        path.write_text("{}")
        return "file:artifacts/" + name


class GateTest(GateCase):
    # ------------------------------------------------------------ 钩子

    def test_hook_passes_without_run(self):
        self.assertEqual(self.hook(), (0, "", ""))
        self.assertEqual(self.hook(fmt="cursor")[1].strip(), "{}")

    def test_hook_blocks_until_items_done_then_asks_finish(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "跑用例 A")
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("[A] 跑用例 A 还没做完", err)
        out = self.hook(fmt="cursor")[1]
        self.assertIn("followup_message", json.loads(out))
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("finish", err)
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertEqual(self.hook(), (0, "", ""))

    def test_hook_ignores_other_session_and_non_completion(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.assertEqual(self.hook({"session_id": "s1"})[0], 2)
        self.assertEqual(self.hook({"session_id": "other"}), (0, "", ""))
        self.assertEqual(self.hook({"conversation_id": "s1", "status": "aborted"}, "cursor")[1].strip(), "{}")
        self.assertEqual(self.hook({"session_id": "s1", "reason": "shutdown"})[0], 0)

    def test_cursor_runs_claude_hook_only_once(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        payload = {"conversation_id": "c1", "status": "completed", "cursor_version": "3.32.24"}
        self.assertEqual(self.hook(payload, "stderr"), (0, "", ""))
        self.assertIn("followup_message", json.loads(self.hook(payload, "cursor")[1]))
        self.assertIn("钩子拦截 1 次", self.ok("status"))

    def test_continuation_limit_forces_stop(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        for _ in range(3):
            self.assertEqual(self.hook()[0], 2)
        self.assertEqual(self.hook()[0], 0)
        status = self.ok("status")
        self.assertIn("钩子拦截 3 次", status)
        run = json.loads((self.root / ".run/agent-gate/current.json").read_text())
        self.assertTrue(run["forced_stop"])

    def test_empty_plan_is_not_done(self):
        self.ok("start", "--goal", "测试")
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("清单是空的", err)

    # ------------------------------------------------------------ 证据

    def test_file_evidence_must_be_fresh_inside_roots_and_unchanged(self):
        old = self.root / "artifacts" / "old.json"
        old.write_text("{}")
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        code, _, err = self.run_cli("done", "A", "--result", "pass", "--evidence", "file:artifacts/old.json")
        self.assertEqual(code, 1)
        self.assertIn("早于本次开始", err)
        (self.root / "elsewhere.json").write_text("{}")
        code, _, err = self.run_cli("done", "A", "--result", "pass", "--evidence", "file:elsewhere.json")
        self.assertIn("必须放在这些目录下", err)
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        (self.root / "artifacts" / "r.json").write_text('{"changed": 1}')
        self.assertIn("登记后又被改过", self.ok("status"))

    def test_run_evidence_reads_platform_history(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.ok("add", "B", "项")
        stale = self.record_run("passed", ts=int(time.time()) - 3600)
        code, _, err = self.run_cli("done", "A", "--result", "pass", "--evidence", "run:%d" % stale)
        self.assertIn("早于本次开始", err)
        code, _, err = self.run_cli("done", "A", "--result", "pass", "--evidence", "run:999")
        self.assertIn("找不到运行", err)
        good = self.record_run("passed", cases=("C1", "C2"))
        self.ok("done", "A", "--result", "pass", "--evidence", "run:%d" % good)
        failed = self.record_run("failed")
        self.ok("done", "B", "--result", "pass", "--evidence", "run:%d" % failed)
        status = self.ok("status")
        self.assertIn("[B] 项 报为通过，但运行 %d 的平台记录是 failed" % failed, status)
        self.assertNotIn("[A] 项 报为通过", status)

    # ------------------------------------------------------------ 源项目

    def test_commit_range_must_be_covered_or_skipped(self):
        c1 = commit(self.src, "b.txt", "1", "新增 B")
        c2 = commit(self.src, "README.md", "x", "改文档")
        self.ok("start", "--goal", "验收", "--range", "%s..HEAD" % self.c0)
        self.ok("add", "A", "测 B", "--covers", c1[:8])
        status = self.ok("status")
        self.assertIn("%s 改文档 既没有被任何清单项覆盖" % c2[:10], status)
        self.assertNotIn("新增 B 既没有", status)
        self.ok("skip-commit", c2[:8], "--reason", "只改文档")
        self.assertNotIn("既没有被任何清单项覆盖", self.ok("status"))
        code, _, err = self.run_cli("add", "X", "项", "--covers", "deadbeef")
        self.assertIn("不在本次提交范围内", err)

    def test_since_last_uses_ledger(self):
        c1 = commit(self.src, "b.txt", "1", "第一批")
        self.ok("start", "--goal", "验收", "--range", "%s..HEAD" % self.c0)
        self.ok("add", "A", "测", "--covers", c1[:8])
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.ok("finish")
        ledger = (self.root / "agent-gate/ledger.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(ledger[-1])["range"]["to"], c1)
        c2 = commit(self.src, "c.txt", "2", "第二批")
        out = self.ok("start", "--goal", "再验收", "--since-last")
        self.assertIn("共 1 个提交", out)
        run = json.loads((self.root / ".run/agent-gate/current.json").read_text())
        self.assertEqual([c["sha"] for c in run["commits"]], [c2])

    def test_unauthorized_source_change_blocks_until_reverted_or_acked(self):
        (self.src / "dirty.txt").write_text("用户自己的半成品")
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("全部条件已满足", self.ok("status"))
        (self.src / "a.txt").write_text("被 Agent 改了")
        (self.src / "dirty.txt").write_text("用户的文件也被改了")
        status = self.ok("status")
        self.assertIn("a.txt 在本次任务中被改动，但本次没有写源码授权", status)
        self.assertIn("dirty.txt 在本次任务中被改动", status)
        (self.src / "a.txt").write_text("0")
        self.ok("ack-source", "src", "dirty.txt", "--reason", "用户在 Claude 里同时改的")
        self.assertIn("全部条件已满足", self.ok("status"))
        commit(self.src, "z.txt", "z", "有人提交")
        self.assertIn("HEAD 从", self.ok("status"))

    def test_authorized_source_write_limited_to_globs(self):
        code, _, err = self.run_cli("start", "--goal", "测试", "--allow-source-write", "fix/*")
        self.assertIn("--auth-quote", err)
        self.ok("start", "--goal", "测试", "--allow-source-write", "fix/*", "--auth-quote", "可改源码 fix 目录")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        (self.src / "fix").mkdir()
        (self.src / "fix" / "f.txt").write_text("修复")
        self.assertIn("全部条件已满足", self.ok("status"))
        (self.src / "other.txt").write_text("越界")
        self.assertIn("other.txt 超出了授权范围", self.ok("status"))
        (self.src / "other.txt").unlink()
        summary = self.ok("finish")
        self.assertIn("fix/f.txt", summary)

    # ------------------------------------------------------------ 其他

    def test_block_requires_known_reason_and_marks_partial(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        code, _, err = self.run_cli("block", "A", "--reason", "懒得做", "--detail", "x")
        self.assertIn("停止原因只能是", err)
        self.ok("block", "A", "--reason", "business", "--detail", "手续费口径不明")
        self.assertEqual(self.hook()[0], 2)  # 仍要 finish 出总结
        summary = self.ok("finish")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertIn("手续费口径不明", summary)

    def test_start_refuses_second_run_and_abort_clears(self):
        self.ok("start", "--goal", "一")
        code, _, err = self.run_cli("start", "--goal", "二")
        self.assertIn("已有进行中的门禁任务", err)
        self.assertIn("--user-quote", self.run_cli("abort", "--reason", "用户要求")[2])
        self.ok("abort", "--reason", "用户要求", "--user-quote", "把这个门禁任务作废")
        self.ok("start", "--goal", "二")

    def test_selftest_flow(self):
        out = self.ok("selftest")
        self.assertIn("直接结束本轮", out)
        code, _, err = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("写入自检凭据", err)
        proof = self.root / ".run/agent-gate/selftest/proof.txt"
        proof.write_text("ok")
        self.ok("done", "S1", "--result", "pass", "--evidence", "file:.run/agent-gate/selftest/proof.txt")
        self.assertIn("✅ 完成", self.ok("finish"))

    def test_install_merges_and_is_idempotent(self):
        claude = self.root / ".claude" / "settings.json"
        claude.parent.mkdir()
        claude.write_text(
            json.dumps(
                {
                    "permissions": {"allow": ["Bash(ls)"]},
                    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]},
                }
            )
        )
        self.ok("install")
        self.ok("install")
        data = json.loads(claude.read_text())
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})
        commands = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(len(commands), 2)
        self.assertIn("echo mine", commands)
        codex = json.loads((self.root / ".codex" / "hooks.json").read_text())
        self.assertEqual(len(codex["hooks"]["Stop"]), 1)
        for settings in (data, codex):
            starts = settings["hooks"]["SessionStart"]
            self.assertEqual(len(starts), 1)
            self.assertEqual(starts[0]["matcher"], "startup|resume|clear")
            self.assertTrue(starts[0]["hooks"][0]["command"].endswith('agent_gate.py" remind'))
        cursor = json.loads((self.root / ".cursor" / "hooks.json").read_text())
        self.assertEqual(cursor["version"], 1)
        self.assertEqual(len(cursor["hooks"]["stop"]), 1)
        self.assertIn("--format cursor", cursor["hooks"]["stop"][0]["command"])

    def test_doctor_requires_source_hooks_and_ignored_state(self):
        self.config_path.write_text(json.dumps({"state_dir": ".run/agent-gate", "sources": {}}))
        code, _, err = self.run_cli("doctor")
        self.assertEqual(code, 1)
        report = json.loads(err)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual({c["name"] for c in report["checks"] if c["status"] != "passed"}, {"sources", "hooks"})
        self.assertIn("不能是本项目", self.run_cli("source", "add", "self", str(self.root))[2])
        self.assertIn("不存在", self.run_cli("source", "add", "gone", str(self.src) + "-x")[2])
        self.ok("source", "add", "src", str(self.src), "--note", "只读")
        self.assertEqual(json.loads(self.config_path.read_text())["state_dir"], ".run/agent-gate")
        self.ok("install")
        out = self.root / "artifacts" / "gate-doctor.json"
        report = json.loads(self.ok("doctor", "--report", str(out)))
        self.assertEqual((report["status"], report["sources"][0]["head"]), ("ready", self.c0))
        self.assertEqual(json.loads(out.read_text())["ok"], True)
        (self.root / ".gitignore").write_text("")
        self.assertEqual(json.loads(self.run_cli("doctor")[2])["status"], "failed")

    # ------------------------------------------------------------ 影响分析

    def use_affected(self, report=None, exit_code=0):
        """把一个假的影响分析命令登记到源项目上：打印给定 JSON，或以非零码退出。"""
        script = self.root / "fake_affected.py"
        payload = json.dumps(
            report
            or {
                "must_run": [{"id": "C1", "desc": "一", "mode": "safe"}, {"id": "C2", "desc": "二", "mode": "live"}],
                "uncovered": [{"path": "src/Gap.java", "reason": "没有案例在管"}],
                "broad": [{"path": "pom.xml", "reason": "构建文件"}],
                "summary": {"mustRun": 2},
            },
            ensure_ascii=False,
        )
        script.write_text(
            "import sys\nsys.stderr.write(' '.join(sys.argv[1:]))\nprint(%r)\nsys.exit(%d)\n" % (payload, exit_code)
        )
        config = json.loads(self.config_path.read_text())
        config["sources"]["src"]["affected"] = [sys.executable, str(script), "--source", "{source}", "{from}..{to}"]
        self.config_path.write_text(json.dumps(config))

    def test_affected_cases_must_be_run_or_skipped(self):
        c1 = commit(self.src, "a.txt", "1", "改动")
        self.use_affected()
        self.ok("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1))
        self.assertIn("必测案例（影响分析）：共 2 个，已跑 0，说明不跑 0，还差 2", self.ok("status"))
        self.ok("add", "A", "跑受影响案例", "--covers", c1)
        run_id = self.record_run("passed", cases=("C1",))
        self.ok("done", "A", "--result", "pass", "--evidence", "run:%d" % run_id)
        code, _, err = self.run_cli("finish")
        self.assertEqual(code, 1)
        self.assertIn("还有 1 个没有通过记录：C2", err)
        self.assertIn("不在本次必测案例里", self.run_cli("skip-case", "C9", "--reason", "x")[2])
        self.ok("skip-case", "C2", "--reason", "LIVE 案例需要用户批准写数据")
        summary = self.ok("finish")
        self.assertIn("✅ 完成", summary)
        self.assertIn("必测案例未跑（1 个）：C2。理由：LIVE 案例需要用户批准写数据", summary)
        self.assertIn("必测案例 2 个：已跑 1，说明不跑 1，缺 0", summary)
        self.assertIn("- 没有案例在管的改动 1 处、大范围改动 1 处，明细见“测试缺口”", summary.split("**已完成**")[0])
        self.assertIn("src/Gap.java：没有案例在管", summary)
        self.assertIn("pom.xml：构建文件", summary)
        ledger = json.loads((self.root / "agent-gate/ledger.jsonl").read_text().splitlines()[-1])
        self.assertEqual(ledger["required_cases"], {"ran": 1, "skipped": 1})

    def gap_outputs(self, **extra):
        """用给定的影响分析输出走完一次任务，返回 (pending, status, 总结, 存档, 存档路径)。"""
        self.use_affected()
        self.ok("accept", "--to", self.c0, "--note", "起点")
        c1 = commit(self.src, "a.txt", "1", "改动", at=int(time.time()) - 1000)
        self.use_affected(report=dict({"must_run": [{"id": "C1", "commits": [c1]}]}, **extra))
        pending = self.ok("pending")
        self.gaps_json = json.loads(self.ok("pending", "--json"))[0]["gaps"]
        self.ok("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1))
        run_id = self.record_run("passed", cases=("C1",))
        conn = sqlite3.connect(str(self.db))  # 绑定版本，让总结里没有别的提醒
        if "metadata_json" not in [r[1] for r in conn.execute("PRAGMA table_info(runs)")]:
            conn.execute("ALTER TABLE runs ADD COLUMN metadata_json TEXT")
        conn.execute("UPDATE runs SET metadata_json=? WHERE id=?", (json.dumps({"sourceCommit": c1}), run_id))
        conn.commit()
        conn.close()
        self.ok("add", "A", "跑案例", "--covers", c1)
        self.ok("done", "A", "--result", "pass", "--evidence", "run:%d" % run_id)
        status = self.ok("status")
        summary = self.ok("finish")
        path = next((self.root / ".run/agent-gate/history").glob("*.json"))
        return pending, status, summary, json.loads(path.read_text()), path

    @staticmethod
    def attention(summary):
        return summary.split("**需关注**")[1].split("**已完成**")[0]

    def test_gap_counts_from_plain_fields(self):
        limited = [{"path": "POST /a%d" % n, "reason": "x"} for n in range(3)]
        exempted = [{"path": "POST /b", "reason": "y"}]
        pending, status, summary, archive, path = self.gap_outputs(limited=limited, exempted=exempted)
        line = "没验全：只验了一部分 3 个；其他：批准不测 1 个；明细见 "
        for text in (pending, status, self.attention(summary)):
            self.assertEqual(text.count(line), 1, text)
        self.assertIn("✅ 完成", summary)
        self.assertEqual(self.attention(summary).strip().count("\n"), 0)  # 只有这一行，没有“无”
        self.assertIn(path.name, self.attention(summary))
        self.assertEqual([g["items"] for g in archive["affected"]["gaps"]], [limited, exempted])
        self.assertEqual(self.gaps_json, archive["affected"]["gaps"])

    def test_gap_counts_follow_declared_kinds(self):
        row = {"path": "GET /a", "reason": "x"}
        pending, status, summary, archive, _ = self.gap_outputs(
            gap_kinds=[
                {"key": "limited", "name": "只验了被拒", "incomplete": True},
                {"key": "not_found_only", "name": "只验了查不到", "incomplete": True},
                {"key": "empty_kind", "name": "空类别", "incomplete": True},
                {"key": "uncovered", "name": "没人管", "incomplete": False},
            ],
            limited=[row],
            not_found_only=[row, row],
            empty_kind=[],
            uncovered=[row],
            exempted=[row],
        )
        line = "没验全：只验了被拒 1 个、只验了查不到 2 个；其他：批准不测 1 个；"
        for text in (pending, status, self.attention(summary)):
            self.assertIn(line, text)
            self.assertNotIn("空类别", text)
            self.assertNotIn("没人管", text)
        self.assertIn("✅ 完成", summary)
        self.assertEqual([g["key"] for g in archive["affected"]["gaps"]], ["limited", "not_found_only", "exempted"])

    def test_no_gap_line_without_gap_fields(self):
        pending, status, summary, archive, _ = self.gap_outputs()
        for text in (pending, status, summary):
            self.assertNotIn("影响分析列出的缺口", text)
        self.assertEqual(self.attention(summary).strip(), "- 无")
        self.assertEqual(archive["affected"]["gaps"], [])

    def test_bad_gap_kinds_are_reported(self):
        c1 = commit(self.src, "a.txt", "1", "改动")
        good = {"key": "k", "name": "名", "incomplete": True}
        for extra, message in (
            ({"gap_kinds": [good]}, "却没有这个字段"),
            ({"emptyOnly": [{"path": "GET /a", "reason": "x"}]}, "emptyOnly 像是一类缺口"),
            ({"gap_kinds": [dict(good, incomplete="yes")], "k": []}, "incomplete"),
            ({"gap_kinds": [{"key": "k", "incomplete": True}], "k": []}, "key 和 name"),
            ({"gap_kinds": [good, good], "k": []}, "重复"),
            ({"gap_kinds": {"k": "名"}}, "gap_kinds 必须是列表"),
            ({"limited": 3}, "limited 必须是列表"),
        ):
            self.use_affected(report=dict({"must_run": []}, **extra))
            code, _, err = self.run_cli("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1))
            self.assertEqual(code, 1)
            self.assertIn(message, err)

    def test_affected_failure_blocks_start_unless_skipped(self):
        c1 = commit(self.src, "a.txt", "1", "改动")
        self.use_affected(exit_code=3)
        code, _, err = self.run_cli("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1))
        self.assertEqual(code, 1)
        self.assertIn("影响分析命令退出码 3", err)
        self.assertFalse((self.root / ".run/agent-gate/current.json").exists())
        self.ok("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1), "--skip-affected", "路由解析故障")
        self.assertIn("影响分析已跳过：路由解析故障", self.ok("status"))
        self.ok("skip-commit", c1, "--reason", "只改文档")
        self.ok("add", "A", "项")
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("影响分析被跳过：路由解析故障", self.ok("finish"))

    def test_affected_bad_output_and_no_range(self):
        self.use_affected(report={"nothing": 1})
        c1 = commit(self.src, "a.txt", "1", "改动")
        code, _, err = self.run_cli("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1))
        self.assertEqual(code, 1)
        self.assertIn("需要 must_run 字段", err)
        self.ok("start", "--goal", "不涉及源项目的长任务")
        self.assertNotIn("必测案例", self.ok("status"))

    # ------------------------------------------------------------ 平台运行记录自动计入、待验收

    def record_case_run(self, status, case, ts):
        return self.record_run(status, cases=(case,), ts=ts)

    def test_platform_passes_after_commit_count_without_evidence(self):
        past = int(time.time()) - 1000
        c1 = commit(self.src, "a.txt", "1", "改动", at=past)
        self.use_affected()
        self.record_case_run("passed", "C1", past - 50)  # 提交之前跑的，不算
        self.record_case_run("passed", "C2", past + 10)  # 提交之后、门禁开始之前跑的，算，但要提醒
        self.ok("start", "--goal", "验收", "--range", "%s..%s" % (self.c0, c1))
        self.assertIn("已跑 1，说明不跑 0，还差 1", self.ok("status"))
        self.record_case_run("failed", "C1", int(time.time()))  # 失败不算
        self.assertIn("还有 1 个没有通过记录：C1", self.run_cli("check")[2])
        manual = self.record_case_run("passed", "C1", int(time.time()))  # 门禁外在面板上跑的，不用登记也算
        self.ok("skip-commit", c1, "--reason", "案例已覆盖")
        self.ok("add", "A", "说明", "--covers", c1)
        self.ok("done", "A", "--result", "pass", "--evidence", self.evidence_file())
        self.assertIn("先失败后通过、还没写原因：C1", self.run_cli("finish")[2])
        self.ok("explain-retry", "C1", "--cause", "env", "--note", "服务当时在重启")
        summary = self.ok("finish")
        self.assertIn("必测案例 2 个：已跑 2，说明不跑 0，缺 0", summary)
        self.assertIn("其中 2 个按平台运行记录自动计入", summary)
        self.assertIn("C1：run %d" % manual, summary)
        self.assertIn("没绑定提交 2 个：C1、C2；确认当时服务已经是新代码，否则重跑", summary)
        ledger = json.loads((self.root / "agent-gate/ledger.jsonl").read_text().splitlines()[-1])
        self.assertEqual((ledger["kind"], ledger["required_cases"]), ("gate", {"ran": 2}))

    def test_pending_accept_and_session_reminder(self):
        self.use_affected()
        self.assertIn("还没有验收记录", self.ok("pending"))
        self.assertIn("还没有验收记录", self.ok("remind"))
        self.assertIn("已设定 src 的验收起点", self.ok("accept", "--to", self.c0, "--note", "起点"))
        self.assertEqual(self.ok("pending"), "没有待验收的提交。\n")
        self.assertEqual(self.run_cli("remind"), (0, "", ""))
        past = int(time.time()) - 1000
        c1 = commit(self.src, "a.txt", "1", "改动", at=past)
        out = self.ok("pending")
        self.assertIn("之后 1 个提交", out)
        self.assertIn("必测案例 2 个：已有通过记录 0 个，待跑 2 个；没有案例在管的改动 1 处，大范围改动 1 处", out)
        run_id = self.record_case_run("passed", "C1", past + 5)  # 自己在面板上测的
        out = self.ok("pending")
        self.assertIn("已有通过记录 1 个，待跑 1 个", out)
        self.assertIn("C1 run %d" % run_id, out)
        remind = self.ok("remind")
        self.assertIn("请在第一条回复里简要转告用户", remind)
        self.assertIn("- C2 [live] 二", remind)
        self.assertNotIn("已有通过记录：", remind)
        data = json.loads(self.ok("pending", "src", "--json"))
        self.assertEqual(data[0]["cases"]["C1"]["run"]["id"], run_id)
        self.assertIn("还有 1 个没有通过记录，已照实写进验收记录：C2", self.ok("accept", "--note", "面板手测"))
        entry = json.loads((self.root / "agent-gate/ledger.jsonl").read_text().splitlines()[-1])
        self.assertEqual((entry["kind"], entry["range"]["to"], entry["missing_cases"]), ("manual", c1, ["C2"]))
        self.assertEqual(self.ok("pending"), "没有待验收的提交。\n")
        self.assertIn("已经验收到", self.run_cli("accept", "--note", "x")[2])
        self.assertIn("不能往回记", self.run_cli("accept", "--to", self.c0, "--note", "x")[2])
        c2 = commit(self.src, "b.txt", "2", "再改")
        self.ok("start", "--goal", "验收", "--since-last")
        run = json.loads((self.root / ".run/agent-gate/current.json").read_text())
        self.assertEqual([c["sha"] for c in run["commits"]], [c2])
        self.assertIn("有进行中的门禁任务", self.run_cli("accept", "--note", "x")[2])
        self.assertIn("【门禁任务进行中】", self.ok("remind"))

    def test_remind_fails_silently(self):
        self.ok("accept", "--to", self.c0, "--note", "起点")
        commit(self.src, "a.txt", "1", "改动")
        self.use_affected(exit_code=3)
        self.assertEqual(self.run_cli("remind"), (0, "", ""))
        self.assertIn("remind", (self.root / ".run/agent-gate/hook-errors.log").read_text())

    def test_history_passes_ignore_records_that_cannot_accept_the_source(self):
        now = int(time.time())
        conn = sqlite3.connect(str(self.db))

        def add(metadata, case_id, ts):
            cur = conn.execute(
                "INSERT INTO runs(ts,mode,source,passed,total,status,metadata_json) VALUES (?,?,?,?,?,?,?)",
                (ts, "safe", "panel", 1, 1, "passed", metadata),
            )
            conn.execute(
                "INSERT INTO case_results(run_id,case_id,ok,status,ts) VALUES (?,?,?,?,?)",
                (cur.lastrowid, case_id, 1, "passed", ts),
            )
            return cur.lastrowid

        legacy = add(None, "OLD", now)
        dev = add(json.dumps({"environment": "dev", "environmentSourceAcceptance": True}), "DEV", now)
        add(json.dumps({"environment": "test", "environmentSourceAcceptance": False}), "TEST", now)
        add(json.dumps({"environment": "test", "environmentSourceAcceptance": False}), "OLD", now + 10)
        conn.commit()
        conn.close()
        scope = {"after": 1, "commits": []}
        found, _ = gate.judge_cases(gate.load_config(), None, {"OLD": scope, "DEV": scope, "TEST": scope})
        self.assertEqual(found["OLD"]["run"]["id"], legacy)
        self.assertEqual(found["DEV"]["run"]["id"], dev)
        self.assertEqual(found["TEST"]["state"], "missing")

    def test_run_evidence_rejects_a_non_acceptance_environment(self):
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        now = int(time.time())
        conn = sqlite3.connect(str(self.db))
        rejected = conn.execute(
            "INSERT INTO runs(ts,mode,source,passed,total,status,metadata_json) VALUES (?,?,?,?,?,?,?)",
            (
                now,
                "safe",
                "panel",
                1,
                1,
                "passed",
                json.dumps({"environment": "test", "environmentSourceAcceptance": False}),
            ),
        )
        rejected_id = rejected.lastrowid
        conn.execute(
            "INSERT INTO case_results(run_id,case_id,ok,status,ts) VALUES (?,?,?,?,?)",
            (rejected_id, "C1", 1, "passed", now),
        )
        accepted = conn.execute(
            "INSERT INTO runs(ts,mode,source,passed,total,status,metadata_json) VALUES (?,?,?,?,?,?,?)",
            (now, "safe", "panel", 1, 1, "passed", None),
        )
        accepted_id = accepted.lastrowid
        conn.execute(
            "INSERT INTO case_results(run_id,case_id,ok,status,ts) VALUES (?,?,?,?,?)",
            (accepted_id, "C1", 1, "passed", now),
        )
        conn.commit()
        conn.close()
        code, _, err = self.run_cli("done", "A", "--result", "pass", "--evidence", "run:%d" % rejected_id)
        self.assertEqual(code, 1)
        self.assertIn("运行 %d 来自环境 test，不能作为源项目验收证据" % rejected_id, err)
        self.assertIn("已登记", self.ok("done", "A", "--result", "pass", "--evidence", "run:%d" % accepted_id))

    def test_run_evidence_rejects_test_environment_without_an_acceptance_flag(self):
        self.assertFalse(gate.history_source_acceptable(json.dumps({"environment": "test"}), "dev"))
        self.assertFalse(
            gate.history_source_acceptable(
                json.dumps(
                    {
                        "environment": "test",
                        "environmentSourceAcceptance": True,
                    }
                ),
                "dev",
            )
        )
        self.assertTrue(gate.history_source_acceptable(json.dumps({"environment": "dev"}), "dev"))
        self.assertTrue(gate.history_source_acceptable(json.dumps({"environment": "demo"})))  # 没登记就不看环境名
        self.assertFalse(gate.history_source_acceptable(json.dumps({"environmentSourceAcceptance": False})))
        patcher = unittest.mock.patch.object(gate, "legacy_environment", return_value="dev")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertTrue(gate.history_source_acceptable(""))
        self.assertTrue(gate.history_source_acceptable(None))
        self.ok("start", "--goal", "测试")
        self.ok("add", "A", "项")
        now = int(time.time())
        conn = sqlite3.connect(str(self.db))
        rejected = conn.execute(
            "INSERT INTO runs(ts,mode,source,passed,total,status,metadata_json) VALUES (?,?,?,?,?,?,?)",
            (now, "safe", "panel", 1, 1, "passed", json.dumps({"environment": "test"})),
        )
        rejected_id = rejected.lastrowid
        conn.execute(
            "INSERT INTO case_results(run_id,case_id,ok,status,ts) VALUES (?,?,?,?,?)",
            (rejected_id, "C1", 1, "passed", now),
        )
        conn.commit()
        conn.close()
        code, _, err = self.run_cli("done", "A", "--result", "pass", "--evidence", "run:%d" % rejected_id)
        self.assertEqual(code, 1)
        self.assertIn("运行 %d 来自环境 test，不能作为源项目验收证据" % rejected_id, err)

    def test_hook_unexpected_errors_fail_open(self):
        self.ok("start", "--goal", "测试")
        saved = gate.hook_decision
        gate.hook_decision = lambda *a: 1 / 0
        try:
            self.assertEqual(self.hook()[0], 0)
            self.assertEqual(self.hook(fmt="cursor")[1].strip(), "{}")
        finally:
            gate.hook_decision = saved
        self.assertIn("ZeroDivisionError", (self.root / ".run/agent-gate/hook-errors.log").read_text())


if __name__ == "__main__":
    unittest.main()
