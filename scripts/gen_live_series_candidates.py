#!/usr/bin/env python3
"""从所选 Pack 的本地 OAS 派生 LIVE 写路径候选。只生成计划，不发送请求或查询数据库。"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, time
from fractions import Fraction
from ipaddress import IPv4Address, IPv6Address
import json
import re
from urllib.parse import urlsplit
from uuid import UUID

import candidate_rules as rules
from candidate_inputs import iter_openapi_operations, load_coverage, load_openapi_snapshot
from gen_r_series_candidates import response_contracts
from openapi_contract import body_location, operation_elements, path_matches_prefix, schema_issues
from project_inputs import pack_data_path, project_input_path

LOCAL_OAS = project_input_path("PLATFORM_OAS_BASELINE", required=False)
COVERAGE_JSON = pack_data_path("coverage.json")
WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MISSING = object()


def _examples(entry):
    if "example" in entry:
        yield entry["example"]
    examples = entry.get("examples")
    if isinstance(examples, list):
        yield from examples
    elif isinstance(examples, dict):
        yield from (item["value"] for item in examples.values() if isinstance(item, dict) and "value" in item)


def _value_type(value):
    return {
        dict: "object",
        list: "array",
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
        type(None): "null",
    }[type(value)]


def _format_ok(value, name):
    try:
        if name == "uuid":
            return str(UUID(value)) == value.lower()
        elif name == "date":
            date.fromisoformat(value)
        elif name == "date-time":
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return "T" in value.upper() and dt.utcoffset() is not None
        elif name == "email":
            return re.fullmatch(r"[^@\s]+@[^@\s]+", value) is not None
        elif name == "time":
            time.fromisoformat(value.replace("Z", "+00:00"))
        elif name in ("uri", "uri-reference"):
            return not re.search(r"\s", value) and (name == "uri-reference" or bool(urlsplit(value).scheme))
        elif name in ("ipv4", "ipv6"):
            (IPv4Address if name == "ipv4" else IPv6Address)(value)
        elif name == "hostname":
            return len(value) <= 253 and all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                for part in value.rstrip(".").split(".")
            )
    except ValueError:
        return False
    return True


def _value_issue(schema, value):
    """Check the raw example before putting it into a template. Never coerce a JSON value."""
    kind = _value_type(value)
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    if (
        types
        and kind not in types
        and not (kind == "integer" and "number" in types)
        and not (value is None and schema.get("nullable"))
    ):
        return f"示例类型 {kind} 与声明 {types} 不符"
    if "enum" in schema and not any(
        value == v and isinstance(value, bool) == isinstance(v, bool) for v in schema["enum"]
    ):
        return "示例不在 enum 中"
    if "const" in schema and (value != schema["const"] or isinstance(value, bool) != isinstance(schema["const"], bool)):
        return "示例违反 const"
    if kind == "string":
        try:
            if (
                len(value) < schema.get("minLength", 0)
                or len(value) > schema.get("maxLength", len(value))
                or not re.search(schema.get("pattern", ""), value)
                or not _format_ok(value, schema.get("format"))
            ):
                return "示例违反长度、模式或格式声明"
        except re.error:
            return "声明的 pattern 需要确认"
    if kind in ("integer", "number"):
        if "multipleOf" in schema:
            multiple = Fraction(str(schema["multipleOf"]))
            if multiple <= 0 or Fraction(str(value)) % multiple:
                return "示例违反 multipleOf"
        for side in ("minimum", "maximum"):
            bound = schema.get(side)
            exclusive = schema.get("exclusive" + side.title())
            if exclusive is not None and not isinstance(exclusive, bool):
                bound, exclusive = exclusive, True
            if bound is not None and (
                (value < bound if side == "minimum" else value > bound) or (exclusive and value == bound)
            ):
                return f"示例违反 {side}"
    if kind == "array":
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            return "示例项数违反数组长度声明"
        if schema.get("uniqueItems") and len({json.dumps(x, sort_keys=True) for x in value}) != len(value):
            return "示例违反 uniqueItems"
    return None


def _build_value(schema, path, offered=MISSING):
    """Return a (possibly partial) template and {field path: reason}; keep false, zero and null distinct."""
    if schema_issues(schema) or any(k in schema for k in ("oneOf", "anyOf")):
        return MISSING, {path: "需确认完整 schema 和示例适用的分支"}
    value = next(_examples(schema), MISSING) if offered is MISSING else offered
    if value is not MISSING:
        issue = _value_issue(schema, value)
        if issue:
            return MISSING, {path: issue}
    kind = rules.schema_kind(schema)
    if isinstance(value, dict) or (value is MISSING and (kind == "object" or "properties" in schema)):
        props = schema.get("properties", {})
        provided = {} if value is MISSING else value
        result, gaps = {}, {}
        for name in dict.fromkeys([*provided, *schema.get("required", [])]):
            child_schema = props.get(name, schema.get("additionalProperties", {}))
            if child_schema is False:
                gaps[f"{path}.{name}"] = "示例含未声明且不允许的字段"
                continue
            if child_schema is True:
                child_schema = {}
            if child_schema.get("readOnly"):
                continue
            child, missing = _build_value(child_schema, f"{path}.{name}", provided.get(name, MISSING))
            gaps.update(missing)
            if child is not MISSING:
                result[name] = child
        if not schema.get("minProperties", 0) <= len(result) <= schema.get("maxProperties", len(result)):
            gaps[path] = "示例字段数违反对象约束"
        return result, gaps
    if isinstance(value, list) or (value is MISSING and kind == "array"):
        items = [MISSING] if value is MISSING else value
        result, gaps = [], {}
        for example in items:
            child, missing = _build_value(schema.get("items", {}), path + "[]", example)
            gaps.update(missing)
            if child is not MISSING:
                result.append(child)
        issue = _value_issue(schema, result)
        if issue:
            gaps[path] = issue
        return result, gaps
    if value is MISSING:
        return MISSING, {path: "缺少示例值"}
    return value, {}


def _from_examples(entry, schema, path):
    # An invalid first example must not hide another explicitly supplied usable example.
    attempts = [*_examples(entry), *_examples(schema)]
    best = None
    for sample in attempts or [MISSING]:
        value, gaps = _build_value(schema, path, sample)
        if not gaps:
            return value, gaps
        if best is None or len(gaps) < len(best[1]):
            best = value, gaps
    return best


def request_template(spec):
    request, gaps = {"parameters": {}}, {}
    for p in spec.get("parameters", []):
        if not p.get("required") and p["in"] != "path":
            continue
        where, name = p["in"], p["name"]
        value, missing = _from_examples(p, p.get("schema") or {}, f"{where}.{name}")
        gaps.update(missing)
        if value is not MISSING:
            request["parameters"].setdefault(where, {})[name] = value
    body = spec.get("requestBody")
    if body is None:
        return request, gaps
    best = None
    for media, entry in sorted(
        (body.get("content") or {}).items(), key=lambda pair: (pair[0] != "application/json", pair[0])
    ):
        location = body_location(media)
        if location == "form" and media.partition(";")[0].lower().strip() not in (
            "multipart/form-data",
            "application/x-www-form-urlencoded",
        ):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("schema"), dict):
            continue
        value, missing = _from_examples(entry, entry["schema"], location)
        if best is None or len(missing) < len(best[2]):
            best = media, value, missing
        if not missing:
            break
    if best is None:
        gaps["body"] = "缺少可用于构造请求的媒体类型或 schema"
    else:
        media, value, missing = best
        request["mediaType"] = media
        if value is not MISSING:
            request["body"] = value
        gaps.update(missing)
    return request, gaps


def _resource_path(path):
    parts = path.rstrip("/").split("/")
    if parts and re.fullmatch(r"\{[^/{}]+\}", parts[-1]):
        parts.pop()
    if parts and parts[-1].lower() in (rules.DETAIL_WORDS | rules.LIST_WORDS | rules.CREATE_WORDS | rules.MUTATE_WORDS):
        parts.pop()
    return "/".join(parts) or "/"


def read_index(operations):
    index = defaultdict(list)
    for method, path, spec in operations:
        if method not in ("GET", "POST"):
            continue
        shape = rules.classify(method, path, spec)
        if not shape.read or shape.excluded or shape.aggregate or shape.export:
            continue
        if shape.response_kind in ("no_content", "file", "raw_scalar", "scalar"):
            continue
        resource = _resource_path(path)
        index[resource].append((method, path, shape.detail or "{" in path.rsplit("/", 1)[-1]))
    return index


def _read_target(path, index):
    resource = _resource_path(path)
    matches = index.get(resource, [])
    # The same detail operation is strongest. Otherwise prefer a unique detail,
    # then the same collection, then a unique collection. Never pick an arbitrary sibling.
    for group in (
        [r for r in matches if r[1] == path and r[2]],
        [r for r in matches if r[2]],
        [r for r in matches if r[1] == path],
        matches,
    ):
        if group:
            if len(group) != 1:
                return None, f"资源路径 {resource} 有多个可选读接口，关联待确认"
            method, target, detail = group[0]
            return {
                "endpoint": f"{method} {target}",
                "kind": "detail" if detail else "list",
            }, f"写路径 {path} 与已声明读路径 {target} 的资源路径同为 {resource}"
    return None, f"资源路径 {resource} 未找到对应的详情或列表读接口"


def derive_for_op(method, path, spec, cov, reads=None):
    profile = rules.active_profile()
    if method not in WRITES or profile.is_excluded(path) or (method == "POST" and profile.is_read_post(path)):
        return None
    ep = f"{method} {path}"
    if reads is None:
        reads = read_index([("GET", path, {})]) if "GET" in spec.get("x-platform-path-methods", []) else {}
    target, inference = _read_target(path, reads)
    request, missing = request_template(spec)
    response = rules.walk_response(spec)
    response_plans = response_contracts(ep, spec, response)
    clauses = [c for c in response_plans if c["kind"] != "nested_field_contract"]
    statuses = sorted(str(code) for code in spec.get("responses", {}) if str(code).startswith("2"))
    success = f"{ep}|operation|success"
    status_ids = {f"{ep}|response.{code}|declared" for code in statuses}
    declared = operation_elements(ep, spec)
    gap_reasons = {
        f"{ep}|{field}|required": [f"{field}：{reason}"]
        for field, reason in missing.items()
        if f"{ep}|{field}|required" in declared
    }
    request_ids = set()
    if "mediaType" in request:
        root = body_location(request["mediaType"])
        request_ids = {f"{ep}|{root}|declared", f"{ep}|{root}|type"} & declared
        if "body" not in request:
            gap_reasons.update({eid: [f"{root}：{missing.get(root, '缺少请求体示例')}"] for eid in request_ids})
    for field, reason in missing.items():
        if field.startswith("path.") and f"{ep}|{field}|declared" in declared:
            gap_reasons[f"{ep}|{field}|declared"] = [f"{field}：{reason}"]
    input_gaps = [f"{field}：{reason}" for field, reason in missing.items()]
    if not target:
        input_gaps.append(inference)
    if not statuses:
        input_gaps.append("缺少已声明的成功响应状态")
        gap_reasons[success] = ["缺少已声明的成功响应状态"]
    candidates = []

    def add(kind, desc, expect, elements=(), **extra):
        candidates.append(
            {
                "kind": kind,
                "key": rules.candidate_key(ep, kind),
                "desc": desc,
                "expect": expect,
                "elements": sorted(elements),
                **extra,
            }
        )

    add(
        "write_success",
        "按必填参数和请求示例构造合法写请求",
        "核对声明的成功状态、Adapter 成功语义与对应响应契约",
        status_ids | {success} | request_ids | gap_reasons.keys(),
        request=request,
        requiredParams=sorted(
            {eid.split("|")[-2] for eid in declared if eid.endswith("|required") and "|response." not in eid}
            | {f"path.{p['name']}" for p in spec.get("parameters", []) if p["in"] == "path"}
        ),
        requestComplete=not missing and not rules.spec_gaps(spec),
        successStatuses=statuses,
        responseKind=response["kind"],
        responseContract=rules.candidate_key(ep, "write_response_contract"),
        inputGaps=input_gaps,
        gapElements=sorted(gap_reasons),
        elementGapReasons=gap_reasons,
    )
    claimed, pending, notes = set(), set(), []
    for clause in clauses:
        ids = set(clause["elements"]) - {success}
        if clause["kind"] in ("wire_profile_gap", "response_schema_unresolved"):
            pending.update(ids)
            notes.extend(clause.get("inputGaps") or [clause["expect"]])
        else:
            claimed.update(ids)
    add(
        "write_response_contract",
        "写接口成功响应结构",
        "按 R 的字段存在性、原始类型、枚举、联合与线型规则核对",
        claimed | pending,
        successStatuses=statuses,
        responseKind=response["kind"],
        contracts=[{k: v for k, v in c.items() if k != "key"} for c in clauses],
        gapElements=sorted(pending - claimed),
        inputGaps=list(dict.fromkeys(notes)),
        confirmFirst=any(c.get("uncertain") for c in clauses) or bool(notes),
    )
    for plan in response_plans:
        if plan["kind"] == "nested_field_contract":
            candidates.append(plan)
            notes.extend(plan["inputGaps"])
    if target:
        expected = "同一资源已不可见" if method == "DELETE" else "按本次写入的资源标识核对字段和值"
        add("write_read_back", "写入后用已声明的读接口查回", expected, readTarget=target, confirmation=inference)
        if method == "DELETE":
            expect = "详情按项目契约返回不存在" if target["kind"] == "detail" else "完整列表中已不存在该标识"
            add("delete_then_not_found", "删除后查询同一资源", expect, readTarget=target, confirmation=inference)
    add(
        "write_persisted_db",
        "写入后只读查库复核",
        "按本次资源标识核对已确认的表、列、写入值或删除状态",
        confirmation="表列映射、软删除口径和一致性窗口由 Pack 确认",
    )
    rules.finalize("LIVE", candidates, write=True, gaps=rules.spec_gaps(spec))
    return {
        "endpoint": ep,
        "summary": spec.get("summary", ""),
        "covered": bool(cov.get("covered")),
        "existingCaseCount": cov.get("caseCount", 0),
        "candidateCount": len(candidates),
        "candidates": candidates,
        "inputGaps": list(dict.fromkeys([*input_gaps, *notes, *rules.spec_gaps(spec)])),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--covered-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    rules.add_output_arguments(parser)
    args = parser.parse_args(argv)
    try:
        rules.active_profile()
        document = load_openapi_snapshot(LOCAL_OAS)
        rules.use_contract_source(document)
        operations = list(iter_openapi_operations(document))
        if args.prefix and not any(path_matches_prefix(path, args.prefix) for _, path, _ in operations):
            parser.error(f"没有接口路径匹配前缀 {args.prefix}")
        cover = load_coverage(COVERAGE_JSON, required=args.covered_only)
        reads = read_index(operations)
        results = []
        for method, path, spec in operations:
            cov = cover.get(f"{method} {path}", {})
            if not path_matches_prefix(path, args.prefix) or (args.covered_only and not cov.get("covered")):
                continue
            result = derive_for_op(method, path, spec, cov, reads)
            if result:
                results.append(result)
        results = rules.filter_tiers(results, args.tier)
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for op in results:
            print(op["endpoint"])
            for c in op["candidates"]:
                print(f"  [{c['kind']}] {c['desc']} · {c['expect']}")
            for gap in op["inputGaps"]:
                print(f"  缺口 {gap}")
        print(rules.tier_summary(results))


if __name__ == "__main__":
    main()
