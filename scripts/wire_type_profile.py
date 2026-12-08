#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查看或建议所选 Pack 的逐字段线型画像（pack.json 的 wire_profile）。

OAS 声明的 type/format 不等于线上 JSON 的实际表示：int64 可能以字符串返回，金额可能是字符串
十进制，时间可能是格式化文本或时间戳，空值可能是 null、省略、空串或 0。本工具只报证据，不按
字段名或语言类型猜线型：

  --show     打印生效画像的规则，以及 OAS 里有多少字段被画像覆盖
  --suggest  统计 OAS 声明与可选的样本响应，给出建议规则与冲突：
             同名字段线型不一致、OAS 声明与样本不符、样本自身混型、画像与样本不符、画像规则落空

样本是已授权取得的响应 JSON（不由本工具发请求）：
  --sample "GET /v1/items=path/to/body.json"     原始响应 body，可重复
  --sample-dir DIR                               目录下每个 *.json 写 {"operation": "GET /x", "body": {...}}

建议是统计结果，evidence 写的是「待核实」：按实现与配置核实后再写入 packs/<id>/pack.json。

用法：
  python3 scripts/wire_type_profile.py --show
  python3 scripts/wire_type_profile.py --suggest --prefix /v1 --sample "GET /v1/items=samples/items.json"
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import _platform_paths
import candidate_rules as rules
from candidate_inputs import iter_openapi_operations, load_openapi_snapshot
from json_wire_types import BUILTIN_WIRE_RULES, lossless_json_loads, JsonDecimal
from openapi_contract import resolve_schema, schema_issues, schema_type
from project_inputs import project_input_path
from wire_profile import WireProfileError, active_wire_profile

PROFILE_FIELD = "wire_profile"
MAX_DEPTH = 12
_INT_TEXT = re.compile(r"-?(?:0|[1-9][0-9]*)", re.ASCII)
_PLAIN_DECIMAL_TEXT = re.compile(r"-?(?:0|[1-9][0-9]*)\.[0-9]+", re.ASCII)
_EXP_DECIMAL_TEXT = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?[eE][+-]?[0-9]+", re.ASCII)
_NUMERIC_STRING_FORMATS = frozenset({"int64", "int32", "decimal", "number", "double", "float", "bigdecimal"})


# ---- OAS 侧 ----


def wire_attention(schema: dict) -> str | None:
    """该字段的线型为什么需要 Pack 确认；只看 OAS 的 type/format，不看字段名。"""
    note = rules.wire_policy(schema)
    if note:
        return note
    kind, fmt = schema_type(schema), schema.get("format")
    if kind == "integer" and not fmt:
        return "整数未声明 format：确认位宽，以及以数字还是字符串返回"
    if kind == "string" and str(fmt or "").lower() in _NUMERIC_STRING_FORMATS:
        return f"字符串声明了数值 format {fmt}：确认文本语法（前导零、指数、小数位）"
    if kind == "union":
        return "联合类型：按分支确认各自线型"
    return None


def _declared(schema: dict) -> str:
    kind = schema_type(schema) or ("object" if schema.get("properties") else "array" if schema.get("items") else "?")
    return f"{kind}/{schema['format']}" if schema.get("format") else str(kind)


def iter_schema_fields(schema, prefix="", depth=0):
    """展开 schema 的全部字段：(规范路径, 键名, 字段 schema, 是否 required)。"""
    if depth > MAX_DEPTH or not isinstance(schema, dict):
        return
    kind = schema_type(schema)
    if kind == "union":
        return
    if kind == "array" or (kind is None and schema.get("items")):
        yield from iter_schema_fields(schema.get("items") or {}, f"{prefix}[]", depth + 1)
        return
    required = set(schema.get("required") or [])
    for key, child in (schema.get("properties") or {}).items():
        child = child if isinstance(child, dict) else {}
        path = f"{prefix}.{key}" if prefix else key
        yield path, key, child, key in required
        yield from iter_schema_fields(child, path, depth + 1)


def success_schema(spec: dict) -> dict | None:
    """成功响应唯一的 JSON body schema；多个 2xx 声明同一 body 时取其一。"""
    bodies = []
    for status, response in (spec.get("responses") or {}).items():
        if not str(status).startswith("2") or not isinstance(response, dict):
            continue
        for media_type, media in (response.get("content") or {}).items():
            if "json" in str(media_type).lower() and isinstance(media, dict) and isinstance(media.get("schema"), dict):
                bodies.append(media["schema"])
    distinct = {json.dumps(body, sort_keys=True) for body in bodies}
    if len(distinct) != 1:
        return None
    schema = resolve_schema(bodies[0])
    return None if schema_issues(schema) else schema


def request_schema(spec: dict) -> dict | None:
    schema = rules.body_schema(spec)
    if not schema:
        return None
    schema = resolve_schema(schema)
    return None if schema_issues(schema) else schema


def oas_fields(document: dict, prefix: str = "") -> list[dict]:
    """OAS 中请求 body 与成功响应的全部字段。"""
    out = []
    for method, path, spec in iter_openapi_operations(document, prefix):
        operation = f"{method} {path}"
        for direction, schema in (("response", success_schema(spec)), ("request", request_schema(spec))):
            if not schema:
                continue
            for field_path, key, field_schema, required in iter_schema_fields(schema):
                out.append(
                    {
                        "operation": operation,
                        "direction": direction,
                        "path": field_path,
                        "key": key,
                        "declared": _declared(field_schema),
                        "nullable": bool(
                            field_schema.get("nullable")
                            or (isinstance(field_schema.get("type"), list) and "null" in field_schema["type"])
                        ),
                        "required": required,
                        "attention": wire_attention(field_schema),
                        "container": schema_type(field_schema) in ("object", "array")
                        or bool(field_schema.get("properties") or field_schema.get("items")),
                    }
                )
    return out


# ---- 样本侧 ----


def value_class(value) -> str:
    """样本值的原始线型类别；字符串按文本语法细分，这是证据，不是语义推断。"""
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) in (float, JsonDecimal):
        return "number"
    if type(value) is str:
        if value == "":
            return "string-empty"
        if _INT_TEXT.fullmatch(value):
            return "string-int"
        if _PLAIN_DECIMAL_TEXT.fullmatch(value):
            return "string-decimal"
        if _EXP_DECIMAL_TEXT.fullmatch(value):
            return "string-exp"
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def observe(body, slots, parents, operation):
    """把一份样本 body 记进 slots[(operation, path)]（类别计数、取值）与 parents（对象出现次数、键计数）。"""

    def visit(node, path):
        if isinstance(node, dict):
            parent = parents.setdefault((operation, path or "$"), {"objects": 0, "keys": Counter()})
            parent["objects"] += 1
            for key, child in node.items():
                key = str(key)
                child_path = f"{path}.{key}" if path else key
                parent["keys"][key] += 1
                slot = slots.setdefault((operation, child_path), {"classes": Counter(), "key": key, "values": []})
                slot["classes"][value_class(child)] += 1
                if len(slot["values"]) < 50 and not isinstance(child, (dict, list)):
                    slot["values"].append(child)
                visit(child, child_path)
        elif isinstance(node, list):
            for child in node:
                visit(child, f"{path}[]")

    visit(body, "")


def load_samples(pairs, directory) -> list[tuple[str, object, str]]:
    """读取样本：[(operation, body, 来源)]。数值用无损解码，整数与小数 token 保持可区分。"""
    samples = []
    for pair in pairs or []:
        if "=" not in pair:
            raise ValueError(f'--sample 须写成 "METHOD /path=文件"：{pair}')
        operation, file_name = pair.split("=", 1)
        path = Path(file_name).expanduser()
        try:
            body = lossless_json_loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"无法读取样本 {path}: {exc}") from exc
        samples.append((operation.strip(), body, str(path)))
    if directory:
        root = Path(directory).expanduser()
        if not root.is_dir():
            raise ValueError(f"--sample-dir 不是目录: {root}")
        for path in sorted(root.glob("*.json")):
            try:
                wrapper = lossless_json_loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"无法读取样本 {path}: {exc}") from exc
            if not isinstance(wrapper, dict) or not isinstance(wrapper.get("operation"), str) or "body" not in wrapper:
                raise ValueError(f'样本 {path} 须写成 {{"operation": "GET /x", "body": ...}}')
            samples.append((wrapper["operation"].strip(), wrapper["body"], str(path)))
    for operation, _, source in samples:
        if not re.fullmatch(r"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /\S*", operation):
            raise ValueError(f"样本 {source} 的接口须写成「METHOD /path」：{operation!r}")
    return samples


# 样本类别 → 与之相容的 OAS 声明类型
_COMPATIBLE = {
    "integer": {"integer", "number"},
    "number": {"number"},
    "boolean": {"boolean"},
    "string": {"string"},
    "string-int": {"string"},
    "string-decimal": {"string"},
    "string-exp": {"string"},
    "string-empty": {"string"},
    "object": {"object"},
    "array": {"array"},
}


def suggest_wire(classes: set, declared: str) -> tuple[str | None, str | None]:
    """按样本类别（不含空值）与 OAS 声明给出最窄的内置规则；不能统一时返回 (None, 原因)。"""
    kind = declared.split("/", 1)[0]
    fmt = declared.split("/", 1)[1] if "/" in declared else ""
    if not classes:
        return None, "样本只有空值或缺失，无法判断线型"
    if classes <= {"integer"}:
        return ("json_number" if kind == "number" else "json_integer"), None
    if classes <= {"integer", "number"}:
        return "json_number", None
    if classes == {"boolean"}:
        return "json_boolean", None
    if classes <= {"string-int"}:
        if kind == "integer" or (kind == "string" and fmt.lower() in ("int64", "int32")):
            return "int64_string", None
        if kind == "string":
            return "json_string", None
        return None, f"样本是整数文本，OAS 声明 {declared}"
    if classes <= {"string-int", "string-decimal"}:
        if kind in ("number", "string"):
            return "decimal_string", None
        return None, f"样本是十进制文本，OAS 声明 {declared}"
    if classes <= {"string-int", "string-decimal", "string-exp"}:
        if kind in ("number", "string"):
            return "decimal_text", None
        return None, f"样本含指数文本，OAS 声明 {declared}"
    if classes <= {"string", "string-int", "string-decimal", "string-exp"} and kind == "string":
        if fmt in ("date", "date-time", "time"):
            return None, f"OAS 声明 {declared}：时间文本格式由 Pack 注册规则，平台不内置"
        return "json_string", None
    numeric_text = {"string-int", "string-decimal", "string-exp"}
    if classes & {"integer", "number"} and classes & numeric_text:
        return None, "同一字段样本里数字与数字文本并存（可能随值域切换），须按联合约束确认"
    return None, f"样本类别 {sorted(classes)} 无法统一为一条规则"


def _empty_forms(classes: Counter, absent: int, wire: str | None) -> list[str]:
    forms = []
    if classes.get("null"):
        forms.append("null")
    if absent:
        forms.append("absent")
    if classes.get("string-empty") and wire != "json_string":
        forms.append("empty_string")
    return forms


# ---- 汇总 ----


def coverage(profile, fields) -> dict:
    """OAS 字段被画像覆盖的情况：每个字段命中的规则或冲突。"""
    out = {}
    for item in fields:
        if profile is None:
            out[(item["operation"], item["direction"], item["path"])] = (None, None)
            continue
        out[(item["operation"], item["direction"], item["path"])] = profile.resolve(
            item["direction"], item["path"], item["key"], operation=item["operation"]
        )
    return out


def analyse(document: dict, profile, samples=(), prefix: str = "") -> dict:
    import json_wire_types

    fields = oas_fields(document, prefix)
    by_key = {(item["operation"], item["path"]): item for item in fields if item["direction"] == "response"}
    resolved = coverage(profile, fields)
    conflicts: list[dict] = []
    suggestions: dict = {}
    sample_ops = set()

    slots: dict = {}
    parents: dict = {}
    for operation, body, _ in samples:
        sample_ops.add(operation)
        observe(body, slots, parents, operation)
    parsers = json_wire_types.wire_parsers()

    # 样本里出现过的字段：OAS 有声明就对照，没有声明也照样统计
    for (operation, path), slot in sorted(slots.items(), key=lambda item: item[0]):
        parent_path = path.rsplit(".", 1)[0] if "." in path else "$"
        parent = parents.get((operation, parent_path)) or {}
        absent = parent.get("objects", 0) - parent.get("keys", Counter()).get(slot["key"], 0)
        classes = slot["classes"]
        non_empty = {name for name in classes if name not in ("null", "string-empty")}
        oas = by_key.get((operation, path))
        declared = oas["declared"] if oas else "?"
        if non_empty & {"object", "array"}:
            continue
        # 空串不参与类型判断：对 json_string 它是合法值，对其他规则它是一种空值表示
        wire, reason = suggest_wire(non_empty, declared)
        mixed = bool(non_empty & {"integer", "number"}) and bool(
            non_empty & {"string", "string-int", "string-decimal", "string-exp"}
        )
        if mixed:
            conflicts.append(
                {
                    "type": "sample_mixed",
                    "operation": operation,
                    "path": path,
                    "observed": dict(classes),
                    "note": "同一字段样本混有数字与字符串",
                }
            )
        if oas:
            kind = declared.split("/", 1)[0]
            incompatible = [name for name in non_empty if kind not in _COMPATIBLE.get(name, {kind})]
            if incompatible:
                conflicts.append(
                    {
                        "type": "oas_sample_mismatch",
                        "operation": operation,
                        "path": path,
                        "declared": declared,
                        "observed": dict(classes),
                        "note": f"OAS 声明 {declared}，样本出现 {sorted(incompatible)}",
                    }
                )
            if classes.get("null") and not oas["nullable"]:
                conflicts.append(
                    {
                        "type": "oas_sample_mismatch",
                        "operation": operation,
                        "path": path,
                        "declared": declared,
                        "observed": dict(classes),
                        "note": "OAS 未声明 nullable，样本出现 null",
                    }
                )
            if absent and oas["required"]:
                conflicts.append(
                    {
                        "type": "oas_sample_mismatch",
                        "operation": operation,
                        "path": path,
                        "declared": declared,
                        "observed": {"absent": absent},
                        "note": "OAS 声明 required，样本里有缺失",
                    }
                )
        # 画像已有规则时，用样本反证它
        rule = conflict = None
        if profile is not None:
            rule, conflict = profile.resolve("response", path, slot["key"], operation=operation)
        if rule is not None:
            parser = parsers.get(rule.wire)
            rejected = [
                value
                for value in slot.get("values", [])
                if value is not None and value != "" and parser and parser(value) is None
            ]
            notes = []
            if parser is None:
                notes.append(f"规则 {rule.wire} 在本进程未注册，无法对照")
            if rejected:
                notes.append(f"样本值 {rejected[:3]!r} 不符合 {rule.wire}")
            if classes.get("null") and "null" not in rule.empty:
                notes.append("样本出现 null，规则 empty 未包含 null")
            if absent and "absent" not in rule.empty and rule.field is not None:
                notes.append("样本里有缺失，规则 empty 未包含 absent")
            if classes.get("string-empty") and "empty_string" not in rule.empty and rule.wire != "json_string":
                notes.append("样本出现空串，规则 empty 未包含 empty_string")
            if notes:
                conflicts.append(
                    {
                        "type": "profile_sample_mismatch",
                        "operation": operation,
                        "path": path,
                        "ruleId": rule.id,
                        "observed": dict(classes),
                        "note": "；".join(notes),
                    }
                )
            continue
        if conflict:
            continue
        suggestions[(operation, path)] = {
            "key": slot["key"],
            "wire": wire,
            "reason": reason,
            "empty": _empty_forms(classes, absent, wire),
            "observed": dict(classes) | ({"absent": absent} if absent else {}),
            "declared": declared,
        }

    # 同名字段：OAS 声明或样本建议不一致
    declared_by_name: dict = defaultdict(set)
    for item in fields:
        if item["direction"] == "response" and not item["container"]:
            declared_by_name[item["key"]].add(item["declared"])
    for name, kinds in sorted(declared_by_name.items()):
        if len(kinds) > 1:
            conflicts.append(
                {
                    "type": "same_name_mismatch",
                    "key": name,
                    "declared": sorted(kinds),
                    "note": f"同名字段 {name} 在不同接口的 OAS 声明不同：{sorted(kinds)}",
                }
            )
    suggested_by_name: dict = defaultdict(set)
    for item in suggestions.values():
        if item["wire"]:
            suggested_by_name[item["key"]].add(item["wire"])
    for name, wires in sorted(suggested_by_name.items()):
        if len(wires) > 1:
            conflicts.append(
                {
                    "type": "same_name_mismatch",
                    "key": name,
                    "observed": sorted(wires),
                    "note": f"同名字段 {name} 在不同接口的样本线型不同：{sorted(wires)}",
                }
            )

    # 画像冲突与落空
    seen_conflicts = set()
    for (operation, direction, path), (_rule, conflict) in resolved.items():
        if conflict and conflict not in seen_conflicts:
            seen_conflicts.add(conflict)
            conflicts.append(
                {
                    "type": "profile_conflict",
                    "operation": operation,
                    "direction": direction,
                    "path": path,
                    "note": conflict,
                }
            )
    if profile is not None:
        used = {rule.id for rule, _ in resolved.values() if rule is not None}
        for rule in profile.rules:
            if rule.direction == "db" or rule.id in used:
                continue
            sampled = any(rule.in_scope(op) for op in sample_ops)
            conflicts.append(
                {
                    "type": "profile_unmatched",
                    "ruleId": rule.id,
                    "direction": rule.direction,
                    "note": "规则没有匹配到 OAS 中的任何字段" + ("（样本里可能有）" if sampled else ""),
                }
            )
        unknown = sorted({rule.wire for rule in profile.rules if rule.wire and rule.wire not in BUILTIN_WIRE_RULES})
    else:
        unknown = []

    needs = [
        item
        for item in fields
        if item["attention"]
        and resolved[(item["operation"], item["direction"], item["path"])] == (None, None)
        and (item["operation"], item["path"]) not in suggestions
    ]
    return {
        **({"contractSource": rules.contract_source(document)} if rules.contract_source(document) else {}),
        "profileDeclared": profile is not None,
        "fieldCount": len(fields),
        "covered": sum(1 for rule, _ in resolved.values() if rule is not None),
        "sampleCount": len(samples),
        "projectRules": unknown,
        "suggestedRules": _suggested_rules(suggestions),
        "unsuggested": [
            {
                "operation": op,
                "path": path,
                "reason": item["reason"],
                "observed": item["observed"],
                "declared": item["declared"],
            }
            for (op, path), item in sorted(suggestions.items())
            if not item["wire"]
        ],
        "conflicts": conflicts,
        "needsConfirmation": [
            {k: item[k] for k in ("operation", "direction", "path", "declared", "attention")} for item in needs
        ],
    }


def _suggested_rules(suggestions: dict) -> list[dict]:
    """同名字段在多个接口建议一致时合成一条 name 规则，否则逐接口写精确路径。"""
    by_name: dict = defaultdict(list)
    for (operation, path), item in suggestions.items():
        if item["wire"]:
            by_name[item["key"]].append((operation, path, item))
    out = []
    for name, entries in sorted(by_name.items()):
        policies = {(item["wire"], tuple(item["empty"])) for _, _, item in entries}
        operations = {operation for operation, _, _ in entries}
        observed = Counter()
        for _, _, item in entries:
            observed.update(item["observed"])
        if len(policies) == 1 and len(operations) > 1:
            wire, empty = next(iter(policies))
            out.append(
                {
                    "direction": "response",
                    "name": f"^{re.escape(name)}$",
                    "wire": wire,
                    "empty": list(empty),
                    "evidence": f"待核实（统计建议）：{len(operations)} 个接口样本 {dict(observed)}",
                }
            )
            continue
        for operation, path, item in sorted(entries, key=lambda entry: (entry[0], entry[1])):
            out.append(
                {
                    "direction": "response",
                    "operations": [operation],
                    "field": path,
                    "wire": item["wire"],
                    "empty": item["empty"],
                    "evidence": f"待核实（统计建议）：样本 {item['observed']}；OAS {item['declared']}",
                }
            )
    return out


# ---- R 候选 ----


def wire_candidates(operation: str, spec: dict, profile) -> tuple[list[dict], dict]:
    """R 系列的线型候选与「字段路径 → 规则」映射。

    已声明字段 → wire_field_contract（机械）；需要确认却未声明（或规则冲突）的字段 →
    wire_profile_gap（待确认，列入 inputGaps）。
    """
    schema = success_schema(spec)
    if not schema:
        return [], {}
    declared, gaps = [], []
    mapping = {}
    for path, key, field_schema, required in iter_schema_fields(schema):
        rule = conflict = None
        if profile is not None:
            rule, conflict = profile.resolve("response", path, key, operation=operation)
        if rule is not None:
            entry = {"path": path, **rule.describe(), "oasDeclared": _declared(field_schema), "required": required}
            declared.append(entry)
            mapping[path] = entry
            continue
        attention = wire_attention(field_schema)
        if conflict or attention:
            gaps.append({"path": path, "oasDeclared": _declared(field_schema), "reason": conflict or attention})
    out = []
    if declared:
        out.append(
            {
                "kind": "wire_field_contract",
                "desc": f"原始线型与空值表示（Pack 画像覆盖 {len(declared)} 个字段）",
                "expect": "用 wire_profile.check_wire 按画像先校验原始 JSON 类型与空值表示，通过后再转换比较；"
                "精确路径规则对缺失也断言；画像缺失或数组为空时 incomplete",
                "key": rules.candidate_key(operation, "wire_field_contract"),
                "wireFields": declared,
            }
        )
    if gaps:
        note = "所选 Pack 未声明 wire_profile" if profile is None else "画像未覆盖或规则冲突"
        out.append(
            {
                "kind": "wire_profile_gap",
                "desc": f"{len(gaps)} 个字段的线型待 Pack 画像确认",
                "expect": "按实现与配置核实线型和空值表示后写入 wire_profile；确认前这些字段只断言出现即类型匹配，不断言线型",
                "key": rules.candidate_key(operation, "wire_profile_gap"),
                "wireGaps": gaps,
                "inputGaps": [f"线型未确认：{item['path']}（{item['reason']}）" for item in gaps],
                "uncertain": True,
                "confirmation": f"{note}；运行 python3 scripts/wire_type_profile.py --suggest 核对",
            }
        )
    for candidate in out:
        ids = set()
        for entry in candidate.get("wireFields", []) + candidate.get("wireGaps", []):
            for status in spec.get("responses", {}):
                if str(status).startswith("2"):
                    base = f"{operation}|response.{status}.{entry['path']}|"
                    ids.add(base + "type")
                    if candidate["kind"] == "wire_profile_gap" and "/" in entry["oasDeclared"]:
                        ids.add(base + "format")
        candidate["elements"] = sorted(ids)
    return out, mapping


# ---- 输出 ----


def _print_show(profile, report):
    if profile is None:
        print("所选 Pack 未声明 wire_profile：check_wire 一律返回 incomplete，R 线型字段全部待确认。")
    else:
        print(f"wire_profile 规则 {len(profile.rules)} 条（越靠上越具体）：\n")
        for rule in sorted(profile.rules, key=lambda item: (item.direction, item.rank), reverse=True):
            scope = (
                ",".join(rule.operations)
                if rule.operations
                else f"path~{rule.path}"
                if rule.path
                else f"table={rule.table}"
                if rule.table
                else "全局"
            )
            selector = rule.field if rule.field is not None else f"name~{rule.name}"
            policy = rule.wire or rule.db_type
            print(f"  [{rule.direction}] {rule.id}: {scope} {selector} → {policy} empty={list(rule.empty)}")
    if report:
        print(
            f"\nOAS 字段 {report['fieldCount']} 个，画像覆盖 {report['covered']} 个；"
            f"需确认未覆盖 {len(report['needsConfirmation'])} 个。"
        )
        if report["projectRules"]:
            print(f"引用的 Pack 注册规则（须在 install() 里 register_wire_rule）：{report['projectRules']}")


def _print_suggest(report):
    source = report.get("contractSource") or {}
    if source.get("confidence") == "low":
        print(f"快照来源 {source.get('origin') or 'unknown'}（低可信）：OAS 声明只能当提示。\n")
    print(
        f"OAS 字段 {report['fieldCount']} 个，画像覆盖 {report['covered']} 个，样本 {report['sampleCount']} 份"
        + ("" if report["profileDeclared"] else "；所选 Pack 尚未声明 wire_profile")
    )
    if report["conflicts"]:
        print("\n冲突（先定位有误的一侧，再决定改画像、OAS 还是报缺陷）：")
        for item in report["conflicts"]:
            where = " ".join(str(item[k]) for k in ("operation", "path", "ruleId", "key") if item.get(k))
            print(f"  - [{item['type']}] {where}：{item['note']}")
    if report["suggestedRules"]:
        print("\n建议规则（统计结果，evidence 待核实后改写）：")
        print(json.dumps({PROFILE_FIELD: {"rules": report["suggestedRules"]}}, ensure_ascii=False, indent=2))
    if report["unsuggested"]:
        print("\n有样本但给不出规则的字段：")
        for item in report["unsuggested"][:40]:
            print(f"  - {item['operation']} {item['path']}：{item['reason']}")
    if report["needsConfirmation"]:
        print(f"\n需要确认线型、但画像与样本都没覆盖的字段 {len(report['needsConfirmation'])} 个：")
        for item in report["needsConfirmation"][:40]:
            print(
                f"  - [{item['direction']}] {item['operation']} {item['path']}（{item['declared']}）：{item['attention']}"
            )
        if len(report["needsConfirmation"]) > 40:
            print("  ... 用 --json 查看完整列表")


def main():
    parser = argparse.ArgumentParser(description="查看或建议所选 Pack 的 wire_profile")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--show", action="store_true", help="打印生效画像与 OAS 覆盖情况")
    mode.add_argument("--suggest", action="store_true", help="按 OAS 与样本统计线型，给出建议与冲突")
    parser.add_argument("--prefix", default="", help="只统计该路径前缀")
    parser.add_argument("--sample", action="append", default=[], help='样本响应："METHOD /path=文件"，可重复')
    parser.add_argument("--sample-dir", help='样本目录：每个 *.json 写 {"operation": ..., "body": ...}')
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    try:
        rules.active_profile()
        profile = active_wire_profile()
        document = load_openapi_snapshot(project_input_path("PLATFORM_OAS_BASELINE", required=False))
        rules.use_contract_source(document)
        samples = load_samples(args.sample, args.sample_dir) if args.suggest else []
        report = analyse(document, profile, samples, args.prefix)
    except (ValueError, WireProfileError) as exc:
        parser.error(str(exc))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    elif args.show:
        _print_show(profile, report)
    else:
        _print_suggest(report)


if __name__ == "__main__":
    main()
