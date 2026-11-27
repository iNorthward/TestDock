#!/usr/bin/env python3
"""Write the pack.json field reference from resources/pack.schema.json; --check reports drift."""

from __future__ import annotations

import argparse
from pathlib import Path

import _platform_paths
from atomic_file import atomic_write_text
from manifest_schema import field_reference, load_schema

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "docs/guides/Pack清单字段参考.md"


def _nested(schema):
    """Second-level fields of the object-valued properties that declare a fixed shape."""
    for name, child in schema["properties"].items():
        if child.get("type") == "object" and "properties" in child:
            yield name, [(key, value.get("description", "")) for key, value in child["properties"].items()]


def _cell(text):
    """Keep angle-bracket placeholders and pipes literal inside a Markdown table."""
    return text.replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|")


def render(schema=None):
    schema = load_schema() if schema is None else schema
    lines = [
        "# Pack 清单字段参考",
        "",
        "> 本页由 `python3 scripts/gen_pack_manifest_reference.py` 从 `resources/pack.schema.json` 生成，请勿手改。",
        "",
        "`pack.json` 的全部顶层字段。装载时以 `pack_registry` 的校验为准；schema 描述同一份约定，"
        "用于编辑器补全、`project_doctor.py` 的字段检查和本页。未列出的顶层字段会被平台忽略，"
        "体检会把它们列为可能的拼写错误。路径类字段写逻辑路径，`packs/<id>/...` 始终指向当前生效的 packs 目录。",
        "",
        '在 manifest 顶部加入 `"$schema": "../../resources/pack.schema.json"`（位于平台仓库内的 Pack），'
        "多数编辑器即可提供补全与即时校验。",
        "",
        "## 顶层字段",
        "",
        "| 字段 | 类型 | 说明 |",
        "| --- | --- | --- |",
    ]
    lines += [f"| `{name}` | {kind} | {_cell(description)} |" for name, kind, description in field_reference(schema)]
    for name, fields in _nested(schema):
        lines += ["", f"## `{name}` 的字段", "", "| 字段 | 说明 |", "| --- | --- |"]
        lines += [f"| `{key}` | {_cell(description)} |" for key, description in fields]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只比较，不写文件；有差异时退出码为 1")
    args = parser.parse_args()
    expected = render()
    if args.check:
        current = REFERENCE.read_text(encoding="utf-8") if REFERENCE.is_file() else ""
        if current != expected:
            print("字段参考与 schema 不一致；请运行 python3 scripts/gen_pack_manifest_reference.py")
            return 1
        return 0
    atomic_write_text(REFERENCE, expected)
    print(REFERENCE.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
