#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 OpenAPI 成功响应 schema 机械派生 R 系列（只读契约）候选清单。

规则见 docs/guides/候选案例生成规则.md「R 只读契约」：把「接口可调通 + 响应结构正确」升级为**逐字段契约**，
而非只断言 success=true。自动展开 components/schemas 走链路 wrapper→data→row VO：

  契约基线   → 仅对 OAS 明确声明了完整信封字段的响应断言（字段集取自 Pack candidate_profile，默认 success/code/msg/data）
  分页信封   → 按声明携带字段约束；线型与回显语义由 Pack/Adapter 确认
  字段契约   → 字段出现时类型匹配；存在性仅按 required，空值按 schema 与业务证据
  枚举契约   → 带 enum 的字段取值 ∈ 枚举集
  原始响应   → 按顶层标量/数组/对象类型生成候选，不臆造 data 信封
  文件/未知  → 明确二进制响应验证文件；schema 不足时标记待确认，不猜测信封或文件

fields 给出必返、原始类型与枚举约束；已登记的线型用 wire_profile.check_wire 核对。
本脚本只产出候选，不写死断言码。

用法：
  python3 scripts/gen_r_series_candidates.py --prefix /v1/items
  python3 scripts/gen_r_series_candidates.py --covered-only --json
"""

from __future__ import annotations
import argparse
import json
from pathlib import Path
from candidate_inputs import load_coverage as _load_coverage
from candidate_inputs import load_openapi_snapshot, iter_openapi_operations
import _platform_paths
import candidate_rules as rules
from candidate_rules import FILE_MEDIA_TYPES, candidate_key, walk_response  # noqa: F401  (re-exported for callers)
from candidate_rules import fields_of as _fields_of  # noqa: F401
from project_inputs import pack_data_path, project_input_path
from openapi_contract import node_constraints, operation_elements, schema_nodes
import wire_type_profile
from wire_profile import active_wire_profile

ROOT = Path(__file__).resolve().parents[1]

LOCAL_OAS = project_input_path("PLATFORM_OAS_BASELINE", required=False)
COVERAGE_JSON = pack_data_path("coverage.json")


def load_coverage(*, required: bool = False) -> dict[str, dict]:
    return _load_coverage(COVERAGE_JSON, required=required)


_NO_WIRE_PROFILE = object()


def _field_prefix(candidate_kind: str, resp: dict) -> str | None:
    """候选 fields 的字段名相对响应根的路径前缀；与 wire_profile 的字段路径写法一致。"""
    data = rules.active_profile().envelope_data_field
    kind = resp["kind"]
    row = {
        "page": f"{data}.{resp.get('recordsField')}[].",
        "object": f"{data}.",
        "array": f"{data}[].",
        "raw_object": "",
        "raw_array": "[].",
    }.get(kind)
    return {
        "contract_base": "",
        "page_envelope": f"{data}.",
        "field_contract": row,
        "array_contract": row,
        "enum_field_contract": row,
        "raw_response_object": row,
        "raw_response_array": row,
    }.get(candidate_kind)


def _nested_contract(ep, schema, resp, roots, structural_paths, wire_map, wire_gaps):
    """Keep new assertions on a separate key so existing covers retain their meaning."""
    fields, elements, pending = [], set(), {}
    row_prefix = _field_prefix("field_contract", resp) or ""
    for path, node, required in schema_nodes(schema, branches=False):
        union = "oneOf" in node or "anyOf" in node
        checks = node_constraints(node, required)
        if path in structural_paths:
            checks -= {"type", "required", "nullable"}
        if not checks and not union:
            continue
        name = path.removeprefix(row_prefix) if row_prefix else path
        field = rules.field_info(name or "$", node, required)
        constraints = {
            key: node[key]
            for key in sorted((checks - {"required"}) | {"exclusiveMinimum", "exclusiveMaximum"})
            if key in node
        }
        if "required" in checks:
            constraints["required"] = required
        if "nullable" in checks:
            constraints["nullable"] = field["nullable"]
        field.update(path=path, checks=sorted(checks), constraints=constraints)
        if union:
            # Branch-local properties remain conditional on their original schema.
            field["checks"].extend(key for key in ("oneOf", "anyOf") if key in node)
        if path in wire_map:
            field["wireProfile"] = wire_map[path]
        fields.append(field)
        targets = [(path, node, checks)]
        if union:
            for keyword in ("oneOf", "anyOf"):
                for branch in node.get(keyword, []):
                    targets.extend(
                        (p, child, node_constraints(child, needed))
                        for p, child, needed in schema_nodes(branch, path, required)
                    )
        for field_path, child, tested in targets:
            reason = wire_gaps.get(field_path)
            if field_path not in wire_map and not reason:
                reason = wire_type_profile.wire_attention(child)
            for root in roots:
                location = f"{root}.{field_path}" if field_path else root
                for check in tested:
                    eid = f"{ep}|{location}|{check}"
                    elements.add(eid)
                    if reason and check != "required":
                        pending[eid] = [f"{location} 的线型待确认：{reason}"]
    if not elements:
        return None
    return {
        "kind": "nested_field_contract",
        "key": candidate_key(ep, "nested_field_contract"),
        "desc": "成功响应的嵌套字段及额外的声明约束",
        "expect": "对实际出现的对象和每个数组项逐路径检查；父对象存在时才检查其必返字段。"
        "先校验原始线型，再核对枚举、格式、模式、长度和边界；联合字段按完整分支验证。",
        "fields": fields,
        "elements": sorted(elements),
        "gapElements": sorted(pending),
        "inputGaps": sorted({note for notes in pending.values() for note in notes}),
        "elementGapReasons": pending,
    }


def response_contracts(ep, spec, resp, wire_profile=_NO_WIRE_PROFILE):
    """R 与 LIVE 共用同一成功响应判定、字段路径与线型缺口。"""
    candidates: list[dict] = []

    def add(kind, desc, expect, **extra):
        c = {"kind": kind, "desc": desc, "expect": expect, "key": candidate_key(ep, kind)}
        c.update(extra)
        candidates.append(c)

    kind = resp["kind"]
    fields = resp.get("fields", [])
    biz_fields = fields
    enum_fields = []
    for item in biz_fields:
        for name, schema, required in schema_nodes(item["schema"], item["name"], item["required"], branches=False):
            if rules.enum_from_schema(schema):
                enum_fields.append(rules.field_info(name, schema, required))

    req_names = [f["name"] for f in biz_fields if f["required"]]

    def _contract_expect(scope: str) -> str:
        base = f"{scope}每字段「出现即类型匹配」（可空/可省略字段不强制存在）"
        if req_names:
            return base + f"；OAS 必返字段 {req_names[:6]} 必须存在；null/空值是否允许按各字段 schema 与业务证据判断"
        return base + "；OAS 未标必返字段，故不断言存在性（空对象/空数组是否允许须由业务样本与契约确认）"

    def _fields_payload(fs):
        return [dict(f) for f in fs]

    if resp.get("enveloped"):
        add(
            "contract_base",
            "响应信封契约",
            "HTTP 状态按接口契约；字段类型/必返按 schema；成功业务码由所选 Adapter 确认",
            uncertain=True,
            confirmation="Adapter 成功语义",
            fields=_fields_payload(resp.get("envelopeFields", [])),
        )
    elif kind == "no_content":
        add("no_content_response", "204 无响应体契约", "HTTP 204；响应体为空")
    elif kind == "file":
        add(
            "file_response_contract",
            "文件响应契约",
            "核对成功状态、Content-Type 和非空响应体。按声明的 type/format 检查文件表示，"
            "binary 检查原始字节，byte 检查声明的 Base64 表示，有明确文件格式时再核对文件签名",
            mediaTypes=resp.get("mediaTypes", []),
            schema=resp.get("schema", {}),
        )
    elif kind == "raw_union":
        add(
            "raw_response_union",
            "未包裹响应联合约束",
            "校验完整 schema：oneOf 恰好命中一个分支，anyOf 至少命中一个；保留各分支线型与值域，不预先转换",
            schema=resp["schema"],
            mediaTypes=resp.get("mediaTypes", []),
        )
    elif kind == "raw_scalar":
        add(
            "raw_response_type",
            f"未包裹响应标量类型 = {resp['scalarType']}",
            f"响应 body 顶层类型匹配 {resp['scalarType']}（OAS 未声明标准 data 信封）",
            scalarType=resp["scalarType"],
            schema=resp.get("schema"),
            mediaTypes=resp.get("mediaTypes", []),
        )
    elif kind == "raw_array":
        add(
            "raw_response_array",
            "未包裹响应数组契约",
            "响应 body 顶层为数组，数组项类型与 OAS schema 一致",
            itemType=resp.get("itemType"),
            itemSchema=resp.get("itemSchema"),
            fields=_fields_payload(biz_fields),
            mediaTypes=resp.get("mediaTypes", []),
        )
    elif kind == "raw_object":
        add(
            "raw_response_object",
            "未包裹响应对象契约",
            _contract_expect("响应对象 "),
            fields=_fields_payload(biz_fields),
            mediaTypes=resp.get("mediaTypes", []),
        )
    elif kind == "unresolved":
        add(
            "response_schema_unresolved",
            "响应 schema 不足以派生契约",
            resp.get("reason")
            or "按实际接口确认响应 body 与 Content-Type；OAS 未给可用结构，不假设 success/code/msg 或文件格式",
            mediaTypes=resp.get("mediaTypes", []),
            uncertain=True,
        )

    if kind == "page":
        add(
            "page_envelope",
            "分页信封结构",
            "分页字段类型和必返按 schema；请求回显、total 线型及统计口径由 Pack/Adapter 确认",
            fields=_fields_payload(resp.get("pageFields", [])),
            recordsField=resp.get("recordsField"),
            totalField=resp.get("totalField"),
            uncertain=True,
        )
        if biz_fields:
            add(
                "field_contract",
                f"{resp['recordsField']} 行字段契约（{len(biz_fields)} 字段，必返 {len(req_names)}）",
                _contract_expect(f"{resp['recordsField']} 非空时，"),
                fields=_fields_payload(biz_fields),
            )
    elif kind == "object":
        if biz_fields:
            add(
                "field_contract",
                f"详情字段契约（{len(biz_fields)} 字段，必返 {len(req_names)}）",
                _contract_expect(""),
                fields=_fields_payload(biz_fields),
            )
        else:
            add("field_contract", "data 对象存在", "data 非 null（结构见 OAS）")
    elif kind == "array":
        add(
            "array_contract",
            f"data 为数组（项 {len(biz_fields)} 字段，必返 {len(req_names)}）",
            "data 为 list；项类型与 schema 一致；" + _contract_expect("非空时每项，"),
            fields=_fields_payload(biz_fields),
            itemType=resp.get("itemType"),
            itemSchema=resp.get("itemSchema"),
        )
    elif kind == "union":
        add(
            "data_union_contract",
            "data 联合线型与值域",
            "按完整 schema 校验原始 data：oneOf 恰好一个分支，anyOf 至少一个；禁止任意混收或只选首分支",
            schema=resp["dataSchema"],
        )
    elif kind == "scalar":
        add(
            "data_type",
            f"data 标量类型 = {resp['scalarType']}",
            f"data 类型匹配 {resp['scalarType']}；null 许可按 schema 确认",
            schema=resp.get("dataSchema"),
        )

    if enum_fields:
        add(
            "enum_field_contract",
            f"枚举字段取值受控（{', '.join(f['name'] for f in enum_fields)}）",
            "字段出现时值按 enum 校验；nullable 按 schema 版本/项目线型核实",
            fields=_fields_payload(enum_fields),
        )

    if wire_profile is _NO_WIRE_PROFILE:
        wire_profile = active_wire_profile()
    wire_extra, wire_map = (
        wire_type_profile.wire_candidates(ep, spec, wire_profile)
        if kind not in ("file", "no_content", "unresolved")
        else ([], {})
    )
    status_roots = [f"response.{s}" for s in spec.get("responses", {}) if str(s).startswith("2")]
    declared_ids = operation_elements(ep, spec)
    wire_gaps = {field["path"]: field["reason"] for cand in wire_extra for field in cand.get("wireGaps", [])}
    structural_paths = {""}
    for candidate in candidates:
        # Pack 画像已声明线型的字段不再待确认；字段条目带上命中的规则
        prefix = _field_prefix(candidate["kind"], resp)
        elements = {f"{ep}|operation|success", *(f"{ep}|{root}|declared" for root in status_roots)}
        if candidate["kind"] == "response_schema_unresolved":
            elements.update(
                eid
                for eid in declared_ids
                if any(eid.startswith(f"{ep}|{root}.") or eid.startswith(f"{ep}|{root}|") for root in status_roots)
            )
        if candidate["kind"].startswith("raw_response_") or candidate["kind"] in ("contract_base", "data_type"):
            elements.update(f"{ep}|{root}|type" for root in status_roots)
        if candidate["kind"] == "data_type":
            elements.update(f"{ep}|{root}.{rules.active_profile().envelope_data_field}|type" for root in status_roots)
        if candidate["kind"] == "file_response_contract":
            checks = {"type", "format"} & candidate["schema"].keys()
            elements.update(f"{ep}|{root}|{check}" for root in status_roots for check in checks)
        if candidate["kind"] in ("array_contract", "raw_response_array") and resp.get("itemType"):
            item_path = (prefix or "").rstrip(".")
            elements.update(f"{ep}|{root}.{item_path}|type" for root in status_roots)
        for item in candidate.get("fields") or []:
            declared = wire_map.get(f"{prefix}{item['name']}") if prefix is not None else None
            if declared:
                item["wireProfile"] = {k: declared[k] for k in ("ruleId", "wire", "empty", "matchedBy")}
            path_name = f"{prefix}{item['name']}"
            if candidate["kind"] != "enum_field_contract":
                structural_paths.add(path_name)
            checks = {"enum"} if candidate["kind"] == "enum_field_contract" else {"type", "required", "nullable"}
            if path_name in wire_gaps:
                checks.discard("type")
            for check in checks & node_constraints(item["schema"], item["required"]):
                elements.update(f"{ep}|{root}.{path_name}|{check}" for root in status_roots)
        if candidate["kind"] in ("raw_response_union", "data_union_contract"):
            for root in status_roots:
                scope = (
                    root
                    if candidate["kind"] == "raw_response_union"
                    else f"{root}.{rules.active_profile().envelope_data_field}"
                )
                elements.update(eid for eid in declared_ids if eid.startswith((f"{ep}|{scope}|", f"{ep}|{scope}.")))
        candidate["elements"] = sorted(elements & declared_ids)
        pending = [f["name"] for f in candidate.get("fields") or [] if f.get("wirePolicy") and not f.get("wireProfile")]
        if pending:
            candidate["wirePolicyFields"] = pending
            candidate["uncertain"] = True  # 这些字段的类型断言要等线型策略确认，不能按 OAS 类型直接写
            candidate["confirmation"] = (
                candidate.get("confirmation") + "；" if candidate.get("confirmation") else ""
            ) + f"{len(pending)} 个字段的 JSON 线型需 Pack 线型策略确认（见各字段 wirePolicy）"
    if kind not in ("file", "no_content", "unresolved"):
        schema = wire_type_profile.success_schema(spec)
        if schema:
            nested = _nested_contract(ep, schema, resp, status_roots, structural_paths, wire_map, wire_gaps)
            if nested:
                scalar_path = {"raw_scalar": "", "scalar": rules.active_profile().envelope_data_field}.get(kind)
                checked_paths = {f["path"] for f in nested["fields"]}
                if scalar_path is not None and scalar_path in checked_paths:
                    # A case covering the original type key did not necessarily check the value bounds.
                    type_candidate = next(c for c in candidates if c["kind"] in ("raw_response_type", "data_type"))
                    type_candidate["valueConstraintsKey"] = nested["key"]
                    if checked_paths == {scalar_path}:
                        nested.update(
                            scope="scalar",
                            desc=f"标量响应 {scalar_path or '$'} 的声明值域",
                            expect="从本次响应取得标量，先校验原始表示，再逐项核对 fields 中列出的值域、格式或边界",
                            incompleteWhen="未取得可核对声明约束的标量样本，或所需线型未确认时返回 incomplete",
                        )
                candidates.append(nested)
    return candidates + wire_extra


def derive_for_op(method: str, path: str, spec: dict, cov: dict, wire_profile=_NO_WIRE_PROFILE) -> dict | None:
    shape = rules.classify(method, path, spec)
    if not shape.read or shape.excluded:
        return None  # R 只读契约针对读接口（含 Pack 声明的 POST 查询接口）
    resp = walk_response(spec)
    if resp is None:
        return None
    ep = f"{method} {path}"
    candidates = response_contracts(ep, spec, resp, wire_profile)
    rules.finalize("R", candidates, gaps=rules.spec_gaps(spec))

    return {
        "endpoint": ep,
        "respKind": resp["kind"],
        "readPost": shape.read_post,
        "successStatuses": resp.get("successStatuses"),
        "shapeSource": shape.shape_source,
        "shapeConflict": shape.conflict,
        "fieldCount": len(resp.get("fields", [])),
        "summary": spec.get("summary", ""),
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
        wire_profile = active_wire_profile()
        oas = load_openapi_snapshot(LOCAL_OAS)
        operations = iter_openapi_operations(oas, args.prefix)
        rules.use_contract_source(oas)
        cover = load_coverage(required=args.covered_only)
    except ValueError as exc:
        parser.error(str(exc))

    results = []
    for method, path, spec in operations:
        key = f"{method.upper()} {path}"
        cov = cover.get(key, {})
        if args.covered_only and not cov.get("covered"):
            continue
        r = derive_for_op(method.upper(), path, spec, cov, wire_profile)
        if r:
            results.append(r)

    results = rules.filter_tiers(results, args.tier)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return

    total_cand = sum(r["candidateCount"] for r in results)
    print(
        f"读接口 {len(results)} 个，派生 R 契约候选 {total_cand} 条"
        + (f"（前缀 {args.prefix}）" if args.prefix else "")
        + "\n"
    )
    for r in results[:12]:
        flag = f"已覆盖 {r['existingCaseCount']} 条" if r["covered"] else "★ 未覆盖"
        print(f"● {r['endpoint']}  [{r['summary']}]  ({flag})  {r['respKind']}/{r['fieldCount']}字段")
        for c in r["candidates"]:
            extra = f"  fields={[f['name'] for f in c['fields']][:8]}" if c.get("fields") else ""
            print(f"    - [{c['kind']}] {c['desc']}{extra}")
        print()
    if len(results) > 12:
        print(f"... 还有 {len(results) - 12} 个接口，用 --json 查看完整列表")
    print(rules.tier_summary(results))


if __name__ == "__main__":
    main()
