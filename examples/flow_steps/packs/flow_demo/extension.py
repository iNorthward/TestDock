"""示例扩展：声明运行环境，按步骤读回留存的报文。"""

import json
from pathlib import Path


class Panel:
    def dispatch(self, method, handler, path, query, body=None):
        return False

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


def panel(context):
    return Panel()


def catalog(context):
    return Catalog()
