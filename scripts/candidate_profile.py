#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查看或推荐所选 Pack 的候选画像（candidate_profile）。

候选生成器按画像判定「哪个参数是分页」「响应信封长什么样」「哪些 POST 是查询」。
画像不对，候选会成片缺失或成片跑偏，而生成器本身不会报错。本工具把这件事摆到明面：

  --show     打印当前生效画像（平台默认 + Pack 声明），标出哪些字段由 Pack 声明
  --suggest  统计 OAS 里实际出现的约定，与生效画像对比，给出建议声明和证据计数；
             同时列出 OAS 本身限制候选质量的地方（缺成功响应 schema、枚举只写在描述里等）

建议来自统计，不是契约：核对后写入 packs/<id>/pack.json 的 candidate_profile。

用法：
  python3 scripts/candidate_profile.py --show
  python3 scripts/candidate_profile.py --suggest
  python3 scripts/candidate_profile.py --suggest --json --prefix /v1
"""

from __future__ import annotations

import argparse
import json
from collections import Counter

import _platform_paths
import candidate_rules as rules
from candidate_inputs import iter_openapi_operations, load_openapi_snapshot
from openapi_contract import resolve_schema, schema_issues
from project_inputs import project_input_path

# 仅用于「在 OAS 里找找看」的常见写法词表；命中只产生建议，不改变生成器行为。
PAGE_NAME_HINTS = ("current", "page", "pageNum", "pageNo", "pageIndex", "pageNumber", "offset")
SIZE_NAME_HINTS = ("size", "pageSize", "limit", "perPage", "rows")
CURSOR_NAME_HINTS = ("afterId", "lastId", "sinceId", "cursor", "nextCursor", "nextToken", "pageToken")
RECORDS_FIELD_HINTS = ("records", "list", "items", "rows", "content", "results")
TOTAL_FIELD_HINTS = ("total", "totalCount", "count", "totalElements")
MIN_SHARE = 0.6


def _success_schema(spec: dict) -> dict | None:
    """唯一 2xx JSON 响应的顶层 schema；没有或不唯一时返回 None。"""
    successful = [
        response
        for status, response in (spec.get("responses") or {}).items()
        if str(status).startswith("2") and isinstance(response, dict)
    ]
    if len(successful) != 1:
        return None
    media = (successful[0].get("content") or {}).get("application/json")
    schema = media.get("schema") if isinstance(media, dict) else None
    if not isinstance(schema, dict) or not schema:
        return None
    resolved = resolve_schema(schema)
    return None if schema_issues(resolved) else resolved


def _shape_signature(schema: dict) -> str:
    """字段形状的粗粒度签名：类型 + 对象的字段名 / 数组项的签名。"""
    schema = schema if isinstance(schema, dict) else {}
    kind = schema.get("type") or ("object" if schema.get("properties") else "array" if schema.get("items") else "?")
    if schema.get("properties"):
        return "object:" + ",".join(sorted(schema["properties"]))
    if kind == "array":
        return "array[" + _shape_signature(schema.get("items") or {}) + "]"
    return str(kind)


def _top(counter: Counter, limit: int = 8) -> list[dict]:
    return [{"name": name, "count": count} for name, count in counter.most_common(limit)]


def analyse(document: dict, profile: rules.CandidateProfile, prefix: str = "") -> dict:
    operations = list(iter_openapi_operations(document, prefix))
    methods = Counter(method for method, _, _ in operations)

    page_names, size_names, cursor_names = Counter(), Counter(), Counter()
    size_seen = Counter()  # 条数参数名的全部出现（含单独使用的条数上限），只用于判断声明是否落空
    envelope_sets, data_candidates = Counter(), Counter()
    slot_shapes: dict[str, set] = {}  # 顶层字段 → 各响应里出现过的形状；泛型数据槽的形状随接口变化
    records_fields, total_fields = Counter(), Counter()
    read_post_suspects: list[str] = []
    unclassified, one_sided = Counter(), Counter()
    quality = Counter()
    json_responses = 0

    for method, path, spec in operations:
        shape = rules.classify(method, path, spec, profile)
        query = [p for p in (spec.get("parameters") or []) if p.get("in") == "query"]
        body = rules.body_filter_params(spec) if method == "POST" else []
        tokens = {token for segment in rules.path_words(path) for token in segment}

        if method == "POST" and not shape.read_post and body and tokens & rules.LIST_WORDS:
            read_post_suspects.append(path)

        # 分页参数名：GET 看 query；疑似或已声明的 POST 查询再看 body
        lookup = query + (body if (shape.read_post or path in read_post_suspects) else [])
        lookup_names = {param["name"] for param in lookup}
        has_position = bool(lookup_names & (set(PAGE_NAME_HINTS) | set(CURSOR_NAME_HINTS)))
        for name in lookup_names:
            if name in PAGE_NAME_HINTS:
                page_names[name] += 1
            if name in CURSOR_NAME_HINTS:
                cursor_names[name] += 1
            # 条数参数只在同一接口还有页码或游标时才算分页约定；单独的 size / limit 是条数上限
            if name in SIZE_NAME_HINTS and has_position:
                size_names[name] += 1
        for name in {param["name"] for param in query + body}:
            if name in profile.size_params or name in SIZE_NAME_HINTS:
                size_seen[name] += 1

        for param in query:
            if not (param.get("schema") or {}).get("type"):
                quality["query 参数未声明 type"] += 1

        if shape.read and not shape.detail:
            filters = shape.business_filters
            paired = {name for pair in rules.range_pairs(filters) for name in (pair["from"], pair["to"])}
            for param in filters:
                name, schema = param["name"], param.get("schema") or {}
                has_enum = bool(rules.enum_from_schema(schema))
                if not has_enum and rules.is_enum_name(name) and rules.enum_from_desc(param.get("description", "")):
                    quality["枚举取值只写在描述里（schema 无 enum）"] += 1
                if name in paired or name in PAGE_NAME_HINTS or name in SIZE_NAME_HINTS or name in CURSOR_NAME_HINTS:
                    continue
                tokens_of_name = rules.words(name)
                if (
                    len(tokens_of_name) > 1
                    and not rules.is_id_param(name)
                    and (
                        tokens_of_name[0] in rules.FROM_WORDS | rules.TO_WORDS
                        or tokens_of_name[-1] in rules.FROM_WORDS | rules.TO_WORDS
                    )
                ):
                    one_sided[name] += 1
                    continue
                if not (
                    has_enum
                    or rules.is_enum_name(name)
                    or rules.is_bool_param(name, schema)
                    or rules.is_sort_param(name, profile)
                    or rules.is_fuzzy_param(name, profile)
                    or rules.is_exact_param(name, profile)
                ):
                    unclassified[name] += 1

        if "security" not in spec:
            quality["operation 与根节点都未声明 security"] += 1
        if method in ("POST", "PUT", "PATCH"):
            body_schema = resolve_schema(rules.body_schema(spec)) if rules.body_schema(spec) else {}
            if spec.get("requestBody") and (not body_schema or schema_issues(body_schema)):
                quality["requestBody 无法展开为字段"] += 1
            elif body_schema.get("properties") and not body_schema.get("required"):
                quality["requestBody 未声明 required 字段"] += 1

        schema = _success_schema(spec)
        if schema is None:
            declared = rules.walk_response(spec, profile) if spec.get("responses") else None
            if not declared or declared["kind"] not in ("file", "no_content"):
                quality["缺少唯一可解析的 2xx JSON 响应 schema"] += 1
            continue
        props = schema.get("properties") or {}
        if not props:
            continue
        json_responses += 1
        envelope_sets[tuple(sorted(props))] += 1
        for name, child in props.items():
            child = child if isinstance(child, dict) else {}
            # 信封里承载业务数据的字段：对象 / 数组 / 未定型
            if child.get("properties") or child.get("items") or child.get("type") in ("object", "array", None):
                data_candidates[name] += 1
            slot_shapes.setdefault(name, set()).add(_shape_signature(child))
        for child in props.values():
            inner = (child or {}).get("properties") if isinstance(child, dict) else None
            if not isinstance(inner, dict):
                continue
            # 只有同一层还带记录数组时，它才是分页容器；统计对象里的 count 不是分页总数
            records_here = [
                field_name
                for field_name, field_schema in inner.items()
                if field_name in RECORDS_FIELD_HINTS
                and isinstance(field_schema, dict)
                and field_schema.get("type") == "array"
            ]
            for field_name in records_here:
                records_fields[field_name] += 1
            if not records_here:
                continue
            for field_name, field_schema in inner.items():
                field_schema = field_schema if isinstance(field_schema, dict) else {}
                if field_name in TOTAL_FIELD_HINTS and field_schema.get("type") in ("integer", "number", "string"):
                    total_fields[field_name] += 1

    suggested: dict = {}
    notes: list[str] = []

    def suggest_names(key: str, observed: Counter, current: tuple, label: str, seen: Counter | None = None):
        extra = [name for name, _ in observed.most_common() if name not in current]
        missing_declared = [name for name in current if name not in (seen if seen is not None else observed)]
        if extra:
            names = [name for name, _ in observed.most_common()]
            # 生效画像里的名字只要在 OAS 中还用得到（如单独使用的条数参数 size），建议里保留它，
            # 否则照建议写入后这些接口会静默丢掉对应候选
            kept = [name for name in current if seen is not None and name in seen and name not in names]
            suggested[key] = names + kept
            notes.append(f"{label}：OAS 中出现 {dict(observed)}，生效画像只认 {list(current)}")
        elif observed and missing_declared and key in profile.declared:
            notes.append(f"{label}：Pack 声明的 {missing_declared} 在 OAS 中没有出现")

    suggest_names("page_params", page_names, profile.page_params, "页码参数")
    suggest_names("size_params", size_names, profile.size_params, "每页条数参数", size_seen)
    suggest_names("cursor_params", cursor_names, profile.cursor_params, "游标参数")
    suggest_names("page_records_fields", records_fields, profile.page_records_fields, "分页记录数组字段")
    suggest_names("page_total_fields", total_fields, profile.page_total_fields, "分页总数字段")

    if envelope_sets:
        fields, count = envelope_sets.most_common(1)[0]
        share = count / json_responses
        current = tuple(sorted(profile.envelope_fields))
        if fields != current and share >= MIN_SHARE and len(fields) >= 2:
            # 数据槽是泛型位置：各接口在这里放的形状不同；extra 之类的扩展字段形状始终一样
            varying = sorted(
                (name for name in fields if len(slot_shapes.get(name, ())) > 1),
                key=lambda name: (-len(slot_shapes[name]), name),
            )
            data_field = (
                varying[0]
                if varying
                else next((name for name, _ in data_candidates.most_common() if name in fields), None)
            )
            suggested["envelope_fields"] = list(fields)
            if data_field:
                suggested["envelope_data_field"] = data_field
            notes.append(
                f"响应信封：{count}/{json_responses} 个 JSON 响应的顶层字段是 {list(fields)}，"
                f"生效画像是 {list(profile.envelope_fields)}；数据字段推测为 {data_field or '（无法判断）'}"
            )
        elif fields != current and share < MIN_SHARE:
            notes.append(
                f"响应信封：最常见的顶层字段集 {list(fields)} 只占 {count}/{json_responses}，"
                "项目可能没有统一信封，未给出建议"
            )

    if read_post_suspects:
        last_words = Counter()
        for path in read_post_suspects:
            segments = [segment for segment in rules.path_words(path) if segment]
            if segments:
                last_words[path.rstrip("/").rsplit("/", 1)[-1]] += 1
        common = [name for name, _ in last_words.most_common()]
        suggested["read_post_paths"] = list(profile.read_post_paths) + [f"/({'|'.join(common)})$"]
        notes.append(
            f"POST 查询：{len(read_post_suspects)} 个带 JSON body 的 POST 路径含列表类词，"
            "未声明前它们被当作写接口（F/D/R 不生成，E 按写接口生成）"
        )

    source = rules.contract_source(document)
    return {
        **({"contractSource": source} if source else {}),
        "operations": {"total": len(operations), "byMethod": dict(methods)},
        "effective": profile.to_dict(),
        "suggested": suggested,
        "notes": notes,
        "evidence": {
            "pageParams": _top(page_names),
            "sizeParams": _top(size_names),
            "cursorParams": _top(cursor_names),
            "envelopeFieldSets": [
                {"fields": list(fields), "count": count} for fields, count in envelope_sets.most_common(5)
            ],
            "pageRecordsFields": _top(records_fields),
            "pageTotalFields": _top(total_fields),
            "readPostSuspects": sorted(read_post_suspects)[:50],
            "unclassifiedFilterParams": _top(unclassified, 30),
            "oneSidedRangeParams": _top(one_sided, 20),
        },
        "oasQuality": [{"issue": issue, "count": count} for issue, count in quality.most_common()],
    }


def _print_show(profile: rules.CandidateProfile):
    print("当前生效的候选画像（* = Pack 声明，其余为平台默认）\n")
    data = profile.to_dict()
    for key in rules.DEFAULT_PROFILE:
        mark = "*" if key in profile.declared else " "
        print(f"  {mark} {key:26} {json.dumps(data[key], ensure_ascii=False)}")


def _print_suggest(report: dict):
    ops = report["operations"]
    print(f"OAS operation {ops['total']} 个：{ops['byMethod']}\n")
    source = report.get("contractSource") or {}
    if source.get("confidence") == "low":
        print(
            f"快照来源 {source.get('origin') or 'unknown'}（低可信）：必填、枚举只能当提示，"
            "依赖它们的候选会标为 uncertain。\n"
        )
    if report["notes"]:
        print("与生效画像不一致的地方：")
        for note in report["notes"]:
            print(f"  - {note}")
        print("\n核对后可写入 pack.json 的声明（统计结果，不是契约）：")
        print(json.dumps({"candidate_profile": report["suggested"]}, ensure_ascii=False, indent=2))
    else:
        print("OAS 中观察到的约定与生效画像一致，没有建议。")
    evidence = report["evidence"]
    if evidence["unclassifiedFilterParams"]:
        names = ", ".join(f"{item['name']}×{item['count']}" for item in evidence["unclassifiedFilterParams"])
        print(f"\n匹配方式未知的筛选参数（确认后声明 exact_params / fuzzy_params）：\n  {names}")
    if evidence["oneSidedRangeParams"]:
        names = ", ".join(f"{item['name']}×{item['count']}" for item in evidence["oneSidedRangeParams"])
        print(f"\n只有一侧的区间参数（不生成区间候选）：\n  {names}")
    if report["oasQuality"]:
        print("\nOAS 本身限制候选质量的地方：")
        for item in report["oasQuality"]:
            print(f"  - {item['issue']}：{item['count']} 处")


def main():
    parser = argparse.ArgumentParser(description="查看或推荐所选 Pack 的 candidate_profile")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--show", action="store_true", help="打印当前生效画像")
    mode.add_argument("--suggest", action="store_true", help="按 OAS 统计项目约定并给出建议声明")
    parser.add_argument("--prefix", default="", help="只统计该路径前缀")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    try:
        profile = rules.active_profile()
        if args.show:
            if args.json:
                print(json.dumps(profile.to_dict(), ensure_ascii=False, indent=1))
            else:
                _print_show(profile)
            return
        document = load_openapi_snapshot(project_input_path("PLATFORM_OAS_BASELINE", required=False))
        report = analyse(document, profile, args.prefix)
    except ValueError as exc:
        parser.error(str(exc))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        _print_suggest(report)


if __name__ == "__main__":
    main()
