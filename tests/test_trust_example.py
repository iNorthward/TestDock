"""示例 Pack 的结果可信登记真跑一遍。被测源码放在临时 Git 仓库里，门禁用临时目录里的副本。"""

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import _platform_paths

ROOT = Path(__file__).resolve().parents[1]
LOOPBACK = unittest.skipIf(
    os.environ.get("PLATFORM_OFFLINE_CONTEXT") and os.environ.get("PLATFORM_OFFLINE_LOOPBACK") != "1",
    "real loopback HTTP runs in the regression's loopback phase",
)
RIGHT, WRONG = "return price * count", "return price - count"


class ExampleCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.source, self.dock = self.base / "source", self.base / "dock"
        shutil.copytree(ROOT / "examples/flow_steps/sample_source", self.source)
        self.git("init", "-q")
        self.first = self.commit("报价服务初版")
        self.environment = {
            **os.environ,
            "PLATFORM_ENV_FILE": "/dev/null",
            "PLATFORM_PACKS_ROOT": str(ROOT / "examples/flow_steps/packs"),
            "PLATFORM_PACKS": "flow_demo",
            "PLATFORM_DEMO_SOURCE": str(self.source),
            "PLATFORM_PACK_DATA_DIR": str(self.dock / "data/flow_demo"),
            "PLATFORM_ARTIFACT_ROOT": str(self.dock / "artifacts"),
        }

    def git(self, *args):
        command = ["git", "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", *args]
        return subprocess.run(command, cwd=self.source, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def rewrite(self, old, new):
        path = self.source / "quote.py"
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1)
        path.write_text(text.replace(old, new), encoding="utf-8")


class CommandTests(ExampleCase):
    def demo(self, *args):
        """返回 (退出码, 报告)。"""
        command = [sys.executable, str(ROOT / "examples/flow_steps/trust_demo.py"), *args]
        done = subprocess.run(command, env=self.environment, capture_output=True, text=True, timeout=60)
        self.output = done.stdout + done.stderr
        name = {"preflight": "preflight/latest.json", "proof": "proof/report.json"}[args[0]]
        path = self.dock / "artifacts" / name
        return done.returncode, json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def test_smoke_runs_when_the_service_is_ready(self):
        code, report = self.demo("preflight", "--smoke")
        self.assertEqual(code, 0, self.output)
        self.assertEqual(
            [(row["id"], row["status"]) for row in report["smoke"]], [("FLOW-R02", "passed"), ("FLOW-R03", "passed")]
        )
        self.assertEqual(report["checks"][1]["detail"], self.first[:10])

    def test_nothing_runs_or_fails_when_the_service_is_missing(self):
        self.environment["PLATFORM_DEMO_SOURCE"] = str(self.base / "none")
        code, report = self.demo("preflight", "--smoke")
        self.assertEqual((code, report["status"]), (3, "not_ready"), self.output)
        self.assertEqual((report["smoke"], report["notRun"]), ([], ["FLOW-R02", "FLOW-R03"]))

    def test_smoke_stops_at_the_first_failure(self):
        self.rewrite(RIGHT, WRONG)
        code, report = self.demo("preflight", "--smoke")
        self.assertEqual((code, report["notRun"]), (4, ["FLOW-R03"]), self.output)
        self.assertEqual(report["smoke"][0]["reason"], "总价等于单价乘数量：AssertionError: 实际 16，预期 36")

    def test_wrong_status_and_wrong_price_are_found(self):
        for old, new, case_id, text in (
            (
                'return 200, {"code": 200, "msg": "", "data": data}',
                'return 500, {"code": 500, "msg": "", "data": data}',
                "FLOW-R02",
                "实际 HTTP 500、业务码 500",
            ),
            ('"price": 3}', '"price": 30}', "FLOW-R03", "price 不是预期值"),
        ):
            with self.subTest(case_id=case_id):
                self.rewrite(old, new)
                code, report = self.demo("preflight", "--smoke")
                self.assertEqual((code, report["smoke"][-1]["id"]), (4, case_id), self.output)
                self.assertIn(text, report["smoke"][-1]["reason"])
                self.rewrite(new, old)

    def test_source_index_is_not_rewritten(self):
        index = self.source / ".git/index"
        before = index.read_bytes()
        os.utime(self.source / "quote.py", (1, 1))
        for command in (("preflight",), ("proof",)):
            code, _ = self.demo(*command)
            self.assertEqual(code, 0, self.output)
        self.assertEqual(index.read_bytes(), before)

    def test_broken_copy_is_detected_and_the_original_passes(self):
        before = (self.source / "quote.py").read_bytes()
        code, report = self.demo("proof")
        self.assertEqual((code, report["status"]), (0, "detected"), self.output)
        self.assertEqual(report["baseline"]["cases"]["FLOW-R02"]["status"], "passed")
        self.assertEqual(report["trials"][0]["cases"][0]["result"]["status"], "failed")
        self.assertEqual((self.source / "quote.py").read_bytes(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_mutation_that_no_longer_fits_the_source_is_an_error(self):
        self.rewrite(RIGHT, "return count * price")
        self.commit("换个写法")
        code, report = self.demo("proof")
        self.assertEqual((code, report), (2, None), self.output)
        self.assertIn("出现了 0 次", self.output)


@LOOPBACK
class GateTests(ExampleCase):
    """真实启动示例面板跑案例，再用门禁副本核对它写下的运行记录。"""

    def setUp(self):
        super().setUp()
        self.rewrite("铅笔", "自动铅笔")
        self.change = self.commit("改了商品名")
        self.start_panel()
        self.request("GET", "/api/history")  # 建好历史库：门禁只认任务开始时已有的库
        self.copy_gate()

    def start_panel(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "test-platform/server.py")],
            cwd=ROOT,
            env={**self.environment, "PLATFORM_PANEL_PORT": str(self.port)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait, 15)
        self.addCleanup(process.terminate)
        self.token, deadline = "", time.monotonic() + 20
        while not self.token:
            try:
                self.token = self.request("GET", "/api/session")["token"]
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def request(self, method, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"X-TestDock-Token": self.token, "Content-Type": "application/json"}
        try:
            connection.request(method, path, body=body and json.dumps(body).encode(), headers=headers)
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()

    def run_case(self, status, case_id="FLOW-R02"):
        """在面板上跑一个案例，返回运行编号和写进历史的被测版本。"""
        result = self.request("POST", "/api/run-case", {"id": case_id})["data"]
        self.assertEqual(result["status"], status, result)
        run = self.request("GET", "/api/history/run?id=%d" % result["runId"])["data"]
        return result["runId"], run["executionMetadata"]["sourceCommit"]

    def copy_gate(self):
        shutil.copytree(ROOT / "test-platform/trust_kit", self.dock / "test-platform/trust_kit")
        (self.dock / "agent-gate").mkdir()
        shutil.copyfile(ROOT / "agent-gate/agent_gate.py", self.dock / "agent-gate/agent_gate.py")
        report = {"must_run": [{"id": "FLOW-R02", "commits": [self.change]}]}
        (self.dock / "affected.py").write_text("print(%r)\n" % json.dumps(report), encoding="utf-8")
        config = {
            "state_dir": ".run/agent-gate",
            "sources": {"demo": {"path": str(self.source), "affected": [sys.executable, "affected.py"]}},
            "evidence": {"file_roots": ["artifacts"], "run_history_globs": ["data/*/run_history.db"]},
        }
        (self.dock / "agent-gate/project.json").write_text(json.dumps(config), encoding="utf-8")

    def gate(self, *args, code=0):
        command = [sys.executable, "agent-gate/agent_gate.py", *args]
        done = subprocess.run(command, cwd=self.dock, env=self.environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def open_task(self):
        self.gate("start", "--goal", "验收示例", "--range", "%s..%s" % (self.first, self.change))
        self.gate("add", "A", "报价总价", "--covers", self.change)

    def fail_once(self):
        """改坏还没提交时跑一次：版本说不清，但失败仍然算数。"""
        self.rewrite(RIGHT, WRONG)
        self.assertIsNone(self.run_case("failed")[1])
        self.rewrite(WRONG, RIGHT)

    def test_plain_pass_is_accepted_with_its_commit(self):
        self.open_task()
        run_id, commit = self.run_case("passed")
        self.assertEqual(commit, self.change)
        self.gate("done", "A", "--result", "pass", "--evidence", "run:%d" % run_id)
        self.assertIn("✅ 完成", self.gate("finish"))

    def explain(self, *cause):
        """先失败后通过：不写原因结束不了，写了以后返回总结。"""
        self.open_task()
        self.fail_once()
        run_id, _ = self.run_case("passed")
        self.gate("done", "A", "--result", "pass", "--evidence", "run:%d" % run_id)
        self.assertIn("先失败后通过、还没写原因：FLOW-R02", self.gate("finish", code=1))
        self.gate("explain-retry", "FLOW-R02", "--note", "没提交的改动把乘写成了减", "--cause", *cause)
        return self.gate("finish")

    def test_failure_then_pass_is_accepted_with_a_reason(self):
        (self.dock / "artifacts").mkdir(exist_ok=True)
        (self.dock / "artifacts/cause.json").write_text("{}", encoding="utf-8")
        self.assertIn("✅ 完成", self.explain("source", "--ref", "artifacts/cause.json"))

    def test_unknown_reason_is_not_enough(self):
        summary = self.explain("unknown")
        self.assertIn("⚠️ 部分完成", summary)
        self.assertNotIn("✅ 完成", summary)

    def test_pass_then_failure_is_refused(self):
        self.open_task()
        run_id, _ = self.run_case("passed")
        self.gate("done", "A", "--result", "pass", "--evidence", "run:%d" % run_id)
        self.fail_once()
        self.assertIn("FLOW-R02（run %d 失败）" % (run_id + 1), self.gate("finish", code=1))

    def test_missing_service_is_recorded_as_incomplete(self):
        (self.source / "quote.py").rename(self.base / "quote.py")
        for case_id in ("FLOW-R02", "FLOW-R03"):
            self.run_case("incomplete", case_id)


if __name__ == "__main__":
    unittest.main()
