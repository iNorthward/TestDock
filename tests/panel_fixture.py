"""在临时库、临时目录和虚构案例上，从面板接口走完整执行流程的测试底座。"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import _platform_paths
import execution_guard
import execution_jobs as jobs
import execution_provenance as provenance
import run_history as history
import server

READ, WRITE = "DEMO-R01", "DEMO-W01"
DEV = {"name": "dev", "target": "http://127.0.0.1:1"}


class Extension:
    """与真实 Pack 的面板扩展同形：校验参数并原样返回请求字段。"""

    def __init__(self):
        self.payload = {"items": [], "skippedLines": 0}
        self.calls = []

    def dispatch(self, *_args):
        return False

    def execution_options(self, data):
        options = data.get("demo", {})
        if not isinstance(options, dict) or set(options) - {"tenant", "password", "note"}:
            raise ValueError("demo 参数无效")
        return {"demo": dict(options)}

    def step_evidence(self, root, step):
        self.calls.append((root, step))
        return self.payload


class Handler:
    do_GET = server.H._dispatch_GET
    do_POST = server.H._dispatch_POST

    def __init__(self, path, body=None):
        self.path, self.body, self.responses = path, body, []
        self.headers = {"Host": "localhost:8801"}
        self.server = SimpleNamespace(server_port=8801)

    def _diagnostic_allowed(self, _path):
        return True

    def _body(self):
        return self.body

    def _json(self, status, payload):
        self.responses.append((status, json.loads(server.jdump(payload))))


class PanelCase(unittest.TestCase):
    def directory(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def setUp(self):
        self.tmp = self.directory()
        self.artifacts = self.tmp / "artifacts"
        self.artifacts.mkdir(exist_ok=True)
        self.store = jobs.JobStore(self.tmp / "jobs.db")
        self.extension = Extension()
        self.environment = dict(DEV)
        self.fingerprint = "code-1"
        self.runner = Mock(side_effect=self.passed)
        self.catalog = {
            READ: {"id": READ, "suite": "demo", "mode": "safe"},
            WRITE: {"id": WRITE, "suite": "demo", "mode": "live"},
        }
        module = Mock(spec=["exec_case"], exec_case=self.runner)
        for mock in (
            patch.object(history, "DB_PATH", self.tmp / "history.db"),
            patch.object(jobs, "get_store", return_value=self.store),
            patch.object(execution_guard, "lock_directory", return_value=self.tmp / "locks"),
            patch.object(provenance, "_ENVIRONMENT_PROVIDER", lambda: self.environment),
            patch.object(server, "PANEL_EXTENSIONS", [("demo", self.extension)]),
            patch.object(server, "execution_metadata", side_effect=self.metadata),
            patch.object(server.cat, "_CAT", self.catalog),
            patch.object(server.cat, "_ALL", list(self.catalog.values())),
            patch.object(server.cat, "SUITES", [{"id": "demo"}]),
            patch.object(server.cat, "_EXEC", {READ: module, WRITE: module}),
            patch.object(server.cat, "CATALOG_EXTENSIONS", []),
            patch.object(server.cat, "_case_write_guard", return_value=None),
            patch.dict(os.environ, {"PLATFORM_ALLOW_LIVE": "1"}),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    @staticmethod
    def passed(case_id):
        return {"id": case_id, "ok": True, "subs": [{"label": "x", "ok": True, "status": "passed"}]}

    def metadata(self, options=None):
        return {
            "codeFingerprint": self.fingerprint,
            "executionOptions": history.redact_secrets(options or {}),
            **provenance.environment_fields(),
        }

    def record(self, case_id=READ, ok=True, status="passed", options=None, metadata=None, **extra):
        """写入一条历史并返回 caseResultId。"""
        if metadata is None:
            metadata = self.metadata({"demo": {"demo": {"tenant": "T1"} if options is None else options}})
        case = {"id": case_id, "ok": ok, "status": status, "subs": [{"label": "a", "ok": ok, "status": status}]}
        run_id = history.record_case({**case, **extra}, metadata=metadata)
        return history.run_detail(run_id)["cases"][0]["caseResultId"]

    def get(self, path):
        handler = Handler(path)
        handler.do_GET()
        return handler.responses[0]

    def start(self, request_id="run-1", **body):
        base = {"id": WRITE, "requestId": request_id, "background": True, "confirmLive": WRITE}
        handler = Handler("/api/run-case", {**base, "demo": {"tenant": "T1"}, **body})
        handler.do_POST()
        return handler.responses[0]

    def batch(self, runner, request_id="batch"):
        for name in ("DEMO-W02", "DEMO-W03"):
            if name not in self.catalog:
                self.catalog[name] = {"id": name, "suite": "demo", "mode": "live"}
                server.cat._ALL.append(self.catalog[name])
                server.cat._EXEC[name] = server.cat._EXEC[WRITE]
        self.runner.side_effect = runner
        body = {"suite": "demo", "mode": "live", "confirmLive": "demo", "background": True, "requestId": request_id}
        handler = Handler("/api/run", {**body, "demo": {"tenant": "T1"}})
        handler.do_POST()
        return handler.responses[0]

    def finish(self, response):
        status, payload = response
        self.assertEqual(status, 200, payload)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.store.get(payload["data"]["executionId"])
            if job["status"] in jobs.TERMINAL:
                return job
            time.sleep(0.005)
        self.fail("离线任务未结束")

    def newest(self, case_id=WRITE):
        """最近一条历史，按 caseResultId 倒序。"""
        rows = history.case_history(case_id)
        return rows[0] if rows else None
