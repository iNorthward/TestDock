"""示例扩展：登记通用流程，声明运行环境，按步骤读回留存的报文。"""

import json
from contextlib import contextmanager
from pathlib import Path

from .flow_registry import FLOW_OPTIONS, REGISTRY


class Panel:
    def dispatch(self, method, handler, path, query, body=None):
        return False

    def flow_registry(self):
        return REGISTRY

    def step_evidence(self, root, step):
        """root 是这次运行的报文目录；只打开固定文件名，损坏的行计数后跳过。"""
        items, skipped = [], 0
        for line in (Path(root) / "http.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                matched = row["step"] == step
            except (ValueError, KeyError, TypeError):
                skipped += 1
                continue
            if matched:
                items.append(row)
        return {"items": items, "skippedLines": skipped}


class Catalog:
    def run_environment(self):
        """真实项目从自己的配置读名称和地址。"""
        return {"name": "demo", "target": "https://demo.invalid"}

    @contextmanager
    def case_context(self, case, module, options):
        token = FLOW_OPTIONS.set(options.get("flow_demo", {}).get("flow"))
        try:
            yield
        finally:
            FLOW_OPTIONS.reset(token)


def panel(context):
    return Panel()


def catalog(context):
    return Catalog()
