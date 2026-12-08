#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 OpenAPI 快照机械派生 F 系列（筛选覆盖）候选用例清单。

规则见 docs/guides/候选案例生成规则.md「F 筛选覆盖」。每个业务筛选参数至少派生一条候选:
  【无筛选基线】不传业务筛选 → 记录 total_all,作为「筛选是否真的收窄」的对照
  【精准匹配】id/编号/状态类 → 命中(exact) + 收窄软信号(count_filtered <= total_all)
  【模糊匹配】keyword/name 等 → ① 正向命中(sample 片段) ② 反向必空(不存在子串)
  【枚举】读 schema.enum(字符串/整型皆可) 或描述回退 → 每个枚举值 1 次(enum_all)
  【布尔】boolean / isXxx → true / false 各一次,结果集应不同(互补或子集)
  【时间区间】成对的起止参数 → ① 样本窗口 ② 仅起 ③ 仅止 ④ 未来空
  【数值区间】成对的 min/max 参数 → ① 样本值落在区间内 ② 区间外必空
  【排序】排序参数 → asc vs desc,断言首条记录相反(排序真的生效)
  【分页】每页条数小于默认值; 翻页去重(相邻两页 id 无交集)
  【未归类】无法判断匹配方式的参数 → 待确认候选(不静默丢弃)
  【组合】高价值维度两两组合(pairwise,上限 4 条)

接口形态(列表/详情/分页参数名/POST 查询接口)由 candidate_rules.classify 统一判定,
项目约定来自所选 Pack 的 candidate_profile。

用法:
  python3 scripts/gen_f_series_candidates.py --prefix /v1/items
  python3 scripts/gen_f_series_candidates.py --covered-only --json
"""

from __future__ import annotations
import argparse
import json
from functools import partial
from itertools import combinations
from pathlib import Path
from candidate_inputs import load_coverage as _load_coverage
from candidate_inputs import load_openapi_snapshot, iter_openapi_operations
import _platform_paths
import candidate_rules as rules
from candidate_rules import candidate_key  # noqa: F401  (re-exported for callers)
from openapi_contract import parameter_elements
from project_inputs import pack_data_path, project_input_path

ROOT = Path(__file__).resolve().parents[1]

LOCAL_OAS = project_input_path("PLATFORM_OAS_BASELINE", required=False)
COVERAGE_JSON = pack_data_path("coverage.json")

NO_MATCH_PROBE = "zzz_no_such_kw_991"


def load_coverage(*, required: bool = False) -> dict[str, dict]:
    return _load_coverage(COVERAGE_JSON, required=required)


def is_list_endpoint(method: str, path: str, spec: dict) -> bool:
    """查询类读接口才做筛选覆盖；单资源详情接口排除。"""
    shape = rules.classify(method, path, spec)
    return _eligible(shape)


def _eligible(shape) -> bool:
    if not shape.read or shape.excluded or shape.detail:
        return False
    return shape.list_like or shape.tree or shape.aggregate or shape.export


def derive_for_op(method: str, path: str, spec: dict, cov: dict) -> dict | None:
    profile = rules.active_profile()
    shape = rules.classify(method, path, spec, profile)
    if not _eligible(shape):
        return None

    params = shape.business_filters
    if not params and not (shape.paginated or shape.size_param):
        return None  # 既没有业务筛选也没有分页 / 条数参数，无可覆盖

    where = shape.filter_location
    ep = f"{method} {path}"
    by_name = {}
    for entry in shape.filters:
        by_name.setdefault(entry["name"], entry)
    candidates, filter_dims = [], []
    used_keys = set()

    def add(kind, desc, rule, param=None, params_=None, bindings=None, **extra):
        names = [param] if param else (params_ or [])
        used = [by_name[name] for name in names] if bindings is None else bindings
        checks = ()
        if kind == "enum_each_value" and extra.get("enumSource") == "schema":
            checks = ("enum",)
        elif kind in ("bool_toggle", "filter_unclassified", "multi_value_match"):
            checks = ("type",)
        ids = set(extra.pop("elements", ()))
        if not extra.get("supersededBy"):
            for entry in used:
                ids.update(parameter_elements(ep, entry, *checks))
        if kind == "baseline_no_filter":
            ids.add(f"{ep}|operation|success")
        key = candidate_key(ep, kind, "+".join(names) or None)
        if key in used_keys:
            key = candidate_key(ep, kind, "+".join(f"{p['in']}.{p['name']}" for p in used))
        used_keys.add(key)
        c = {
            "kind": kind,
            "desc": desc,
            "rules": rule,
            "elements": sorted(ids),
            "in": used[0]["in"] if used else where,
            "key": key,
            "uncertain": True,
            "confirmation": "Pack 筛选字段映射、匹配方式、时间边界及样本",
        }
        if param:
            c["param"] = param
        if params_:
            c["params"] = list(params_)
        c.update(extra)
        candidates.append(c)
        return key

    # ---- 无筛选基线（对照 total_all，供后续收窄断言引用）----
    required = [p["name"] for p in params if p.get("required")]
    add(
        "baseline_no_filter",
        "不传任何可选业务筛选（记录 total_all 作对照）" + (f"；必填参数 {required} 仍须带上" if required else ""),
        "total_all = 同业务口径基线；count_filtered <= total_all；严格收窄仅作软信号",
        **({"requiredParams": required} if required else {}),
    )

    pairs = rules.range_pairs(params)
    paired_names = {name for pair in pairs for name in (pair["from"], pair["to"])}

    for p in params:
        add_filter = partial(add, bindings=[p])
        name = p["name"]
        schema = p.get("schema") or {}
        ptype = rules.schema_kind(schema) or "string"
        desc = p.get("description", "")

        enum_vals = rules.enum_from_schema(schema)
        array_query = ptype == "array" and p.get("in") == "query"
        if array_query:
            array_key = add_filter(
                "multi_value_match",
                f"{name} 传两个不同的样本值",
                "按参数的 style/explode 编码数组；同一稳定数据范围内，两值查询结果等于两个单元素数组查询结果的并集",
                param=name,
                elements=[f"{method} {path}|query.{name}|type"],
                style=p.get("style", "form"),
                explode=p.get("explode", p.get("style", "form") == "form"),
            )

        if name in paired_names:  # 区间参数统一在下方成对处理
            continue

        # 1. 枚举（schema.enum 优先，字符串/整型皆可；否则整型 + 名字像枚举 → 描述回退）
        if enum_vals:
            vals_hint = enum_vals[:8]
            add_filter(
                "enum_each_value",
                f"{name} 每个枚举值各 1 次（共 {len(enum_vals)} 个）",
                f"enum_all={{{name}: each of {vals_hint}}}；每值 success 且命中记录的 {name} 等于该值；"
                f"**某值合法零数据允许（不强制非空）**",
                param=name,
                enum=enum_vals,
                enumSource="schema",
            )
            filter_dims.append(p)
            continue

        desc_vals = rules.enum_from_desc(desc) if rules.is_enum_name(name) else []
        if rules.is_enum_name(name) and (ptype in ("integer", "number") or desc_vals):
            add_filter(
                "enum_each_value",
                f"{name} 每个枚举值（描述提取{('≈' + str(desc_vals)) if desc_vals else '，需查枚举定义全集'}）",
                f"enum_all={{{name}: each_value}}；描述里的取值只是提示，全集以枚举定义为准",
                param=name,
                enum=desc_vals,
                enumSource="description" if desc_vals else "unknown",
            )
            filter_dims.append(p)
            continue

        # 2. 布尔 → true / false 各一次
        if rules.is_bool_param(name, schema):
            add_filter(
                "bool_toggle",
                f"{name}=true / false 各一次",
                "两次结果集应不同（互补或子集），证明该开关生效",
                param=name,
            )
            filter_dims.append(p)
            continue

        # 3. 排序参数 → asc vs desc
        if rules.is_sort_param(name, profile):
            add_filter("sort_order", f"{name} 升序 vs 降序", "两序首条记录相反（或整体逆序），证明排序生效", param=name)
            continue

        # 4. 模糊匹配
        if rules.is_fuzzy_param(name, profile):
            if array_query or schema.get("format"):
                replacement = "multi_value_match" if array_query else "exact_match"
                if array_query:
                    target = array_key
                else:
                    target = add_filter(
                        "exact_match",
                        f"{name} 按完整 {schema['format']} 样本值筛选",
                        "完整值命中样本，按 Pack 确认字段映射与匹配口径",
                        param=name,
                    )
                for old in ("fuzzy_match_positive", "fuzzy_match_negative"):
                    add_filter(
                        old, f"{name} 历史候选键", f"当前契约按 {replacement} 处理", param=name, supersededBy=target
                    )
                filter_dims.append(p)
                continue
            add_filter(
                "fuzzy_match_positive",
                f"{name} 模糊匹配正向（样本字段片段）",
                "sample_id 应在结果中；命中条数 <= total_all",
                param=name,
            )
            add_filter(
                "fuzzy_match_negative",
                f"{name} 反向必空（不存在子串 {NO_MATCH_PROBE}）",
                f"{name}='{NO_MATCH_PROBE}', require_empty=True",
                param=name,
            )
            filter_dims.append(p)
            continue

        # 5. 精准匹配（含收窄证明，防假绿）
        if rules.is_exact_param(name, profile):
            if array_query:
                add_filter(
                    "exact_match",
                    f"{name} 单元素数组命中样本",
                    "按数组编码传 [样本值]，核对样本记录",
                    param=name,
                    elements=[f"{method} {path}|query.{name}|type"],
                )
                filter_dims.append(p)
                continue
            add_filter(
                "exact_match",
                f"{name} 单条件命中（取样本值）+ 收窄软信号",
                f"exact={{{name}: sample_value}}, require_non_empty；"
                f"收窄为**软信号**：count_filtered <= total_all，"
                f"< 则强证明有效、==（可能全表同值/低基数）仅提示不判失败",
                param=name,
            )
            filter_dims.append(p)
            continue

        # 6. 未归类：不静默丢弃，交给接入者确认匹配方式
        add_filter(
            "filter_unclassified",
            f"{name} 匹配方式未知（{ptype}），确认后按精准或模糊落地",
            "先确认该参数是精准、模糊还是范围匹配；确认后在 Pack 的 candidate_profile 声明 "
            "exact_params / fuzzy_params，再按对应规则断言",
            param=name,
        )

    # 7. 区间参数
    for pair in pairs:
        start, end = pair["from"], pair["to"]
        if pair["kind"] == "time":
            epoch = any(
                rules.schema_kind(p.get("schema") or {}) in ("integer", "number")
                for p in params
                if p["name"] in (start, end)
            )
            unit_note = "；参数是数值型时间，先确认单位（秒 / 毫秒）" if epoch else ""
            add(
                "time_window",
                f"{start}+{end} 覆盖样本窗口（由样本时间推导）",
                f"time_field=<记录时间字段>, time_from_param={start}, time_to_param={end}；"
                f"窗口跨度不超过接口允许的最大范围（按接口契约确认）{unit_note}",
                params_=[start, end],
            )
            add(
                "time_from_only",
                f"只传 {start}（取样本时间之前的时刻）",
                f"有数据则均 >= {start}{unit_note}",
                param=start,
            )
            add("time_to_only", f"只传 {end}", f"有数据则均 <= {end}{unit_note}", param=end)
            future_extra = {"confirmFirst": True} if epoch else {}
            add(
                "time_future_empty",
                f"{start}+{end} 未来区间（2099 年" + ("，数值型参数按确认的单位换算成时间戳" if epoch else "") + "）",
                "require_empty=True" + unit_note,
                params_=[start, end],
                **future_extra,
            )
        else:
            add(
                "number_range",
                f"{start}+{end} 覆盖样本值（样本值 ± 邻域）",
                f"命中记录的对应字段均落在 [{start}, {end}]；边界是否包含按接口契约确认",
                params_=[start, end],
            )
            add(
                "number_range_empty",
                f"{start}+{end} 取不可能区间",
                "require_empty=True；区间取值须确认在业务上确实无数据",
                params_=[start, end],
            )
        filter_dims.append(by_name[start])

    # 8. 分页 size + 翻页去重
    if shape.size_param:
        add(
            "page_size_small",
            f"{shape.size_param} 小于默认值（如 5）",
            f"len(records) <= {shape.size_param}",
            param=shape.size_param,
        )
    if shape.page_param:
        add(
            "page_dedup",
            f"{shape.page_param} 相邻两页 id 集合无交集",
            "两页 id 无交集（每页条数取小值保证有第 2 页）；排序不稳定的接口先固定排序",
            params_=[shape.page_param],
        )

    if shape.cursor_param:
        add(
            "cursor_advance",
            f"{shape.cursor_param} 用上一页返回的游标取下一页",
            "相邻两页 id 无交集且顺序连续；取到末页后不再返回数据（或 hasMore=false）；游标型分页不断言 total",
            param=shape.cursor_param,
        )

    # 9. 组合筛选（高价值维度两两 pairwise，上限 4 条）
    combo_pool = filter_dims[:4]
    for a, b in list(combinations(combo_pool, 2))[:4]:
        add(
            "combo_filter",
            f"组合筛选：{a['name']} + {b['name']}",
            "两维度同时生效；count(a+b) <= min(count(a), count(b))",
            params_=[a["name"], b["name"]],
            bindings=[a, b],
        )

    if len(candidates) == 1:  # 只有 baseline 没意义
        return None

    gaps = rules.spec_gaps(spec)
    response = rules.walk_response(spec) if spec.get("responses") else None
    if response and response["kind"] in ("array", "raw_array") and response.get("itemType") not in (None, "object"):
        # 记录是标量（如逗号拼接的行），validate_page 等记录断言用不上，落地前先确定断言方式
        gaps = gaps + [f"响应是 {response.get('itemType')} 数组，没有可按字段断言的记录"]
    if shape.export:
        # 导出接口的结果在文件里：筛选是否生效要先解析文件，不能按 JSON 记录直接断言
        gaps = gaps + ["导出接口，筛选断言须先解析导出文件"]
    rules.finalize("F", candidates, gaps=gaps)

    return {
        "endpoint": f"{method} {path}",
        "summary": spec.get("summary", ""),
        "readPost": shape.read_post,
        "shapeSource": shape.shape_source,
        "shapeConflict": shape.conflict,
        "existingCaseCount": cov.get("caseCount", 0),
        "covered": bool(cov.get("covered")),
        "candidateCount": len(candidates),
        "candidates": candidates,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", default="", help="只处理该路径前缀")
    parser.add_argument("--covered-only", action="store_true", help="只针对已接入用例的路径")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    rules.add_output_arguments(parser)
    args = parser.parse_args()

    try:
        rules.active_profile()  # 画像声明有误时在这里报清楚，不留到逐接口派生时才抛
        oas = load_openapi_snapshot(LOCAL_OAS)
        operations = iter_openapi_operations(oas, args.prefix)
        rules.use_contract_source(oas)
        cover = load_coverage(required=args.covered_only)
    except ValueError as exc:
        parser.error(str(exc))

    results = []
    unrecognized = []  # 带查询参数却没被认成查询接口的 GET：多半是项目约定还没声明
    for method, path, spec in operations:
        key = f"{method.upper()} {path}"
        cov = cover.get(key, {})
        if args.covered_only and not cov.get("covered"):
            continue
        result = derive_for_op(method.upper(), path, spec, cov)
        if result:
            results.append(result)
        else:
            shape = rules.classify(method, path, spec)
            if shape.read and not shape.detail and not shape.excluded and shape.business_filters:
                unrecognized.append(key)

    results = rules.filter_tiers(results, args.tier)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return

    total_cand = sum(r["candidateCount"] for r in results)
    print(
        f"查询接口 {len(results)} 个，派生 F 候选 {total_cand} 条"
        + (f"（前缀 {args.prefix}）" if args.prefix else "")
        + "\n"
    )
    for r in results[:10]:
        flag = f"已覆盖 {r['existingCaseCount']} 条" if r["covered"] else "★ 未覆盖"
        print(f"● {r['endpoint']}  [{r['summary']}]  ({flag})")
        for c in r["candidates"][:6]:
            param_hint = c.get("param") or (",".join(c.get("params", [])) if c.get("params") else "")
            print(f"    - [{c['kind']}] {param_hint}: {c['desc']}")
        if r["candidateCount"] > 6:
            print(f"    ... 还有 {r['candidateCount'] - 6} 条")
        print()
    if len(results) > 10:
        print(f"... 还有 {len(results) - 10} 个接口，用 --json 查看完整列表")
    print(rules.tier_summary(results))
    if unrecognized:
        print(
            f"\n{len(unrecognized)} 个带查询参数的读接口没有被认成查询接口（如 {unrecognized[0]}）。"
            "若它们是列表查询，先运行 python3 scripts/candidate_profile.py --suggest 核对分页与信封约定。"
        )


if __name__ == "__main__":
    main()
