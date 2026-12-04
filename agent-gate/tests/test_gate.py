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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_gate as gate  # noqa: E402


def sh(cwd, *args):
    subprocess.run(list(args), cwd=str(cwd), check=True, capture_output=True)


def commit(repo, name, text, message):
    (repo / name).write_text(text)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True).stdout.strip()


class GateTest(unittest.TestCase):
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
        self.ok("abort", "--reason", "用户要求")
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

    def test_hook_errors_fail_open(self):
        self.ok("start", "--goal", "测试")
        (self.root / ".run/agent-gate/current.json").write_text("{坏掉的 json")
        self.assertEqual(self.hook()[0], 0)
        self.assertTrue((self.root / ".run/agent-gate/hook-errors.log").exists())


if __name__ == "__main__":
    unittest.main()
