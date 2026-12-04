#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查看或推荐所选 Pack 的分层错误契约（pack.json 的 error_contract）。

E 候选按「被拒绝的类别」判定：未认证、无权限、参数校验、资源不存在……而同一项目里网关、框架、
业务三层的失败响应形状不同。本工具把 OAS 快照（和可选的样本响应）里实际出现的错误形态摆出来：

  --show     打印当前生效的错误契约：各层识别方式、规则、已声明的类别；以及仍用
             register_auth_reject_codes 登记的旧认证码
  --suggest  统计 OAS 错误响应的 schema 与示例（加 --samples 时含样本响应），按形状分层，
             给出建议声明、待定类别的业务码，以及 E 候选需要但契约还没声明的类别

建议来自统计，不是契约：HTTP 状态到类别按 HTTP 语义对应，业务码的类别只在示例的 HTTP
状态能说明时给出，其余列为待定。核对后写入 packs/<id>/pack.json 的 error_contract。

样本文件（--samples，可给文件或目录）是 JSON：一个对象或对象数组，每项
{"status": 401, "body": {...}, "endpoint": "GET /x"}；body 为 null 表示空响应，
{"_parse_error": true} 表示非 JSON 响应。只读取，不发请求。

用法：
  python3 scripts/error_contract_profile.py --show
  python3 scripts/error_contract_profile.py --suggest
  python3 scripts/error_contract_profile.py --suggest --samples packs/<id>/contracts/error-samples --json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

import _platform_paths
import candidate_rules as rules
from candidate_inputs import iter_openapi_operations, load_openapi_snapshot
from error_contract import (
    CATEGORIES,
    LAYERS,
    ErrorContractError,
    body_kind,
    classify_response,
    get_error_contract,
    parse_error_contract,
)
from openapi_contract import resolve_schema, schema_issues
from project_inputs import init_project_pack, project_input_path

# 仅用于「在 OAS 里找找看」的常见写法词表；命中只产生建议，不改变判定。
CODE_FIELD_HINTS = ("code", "errorCode", "error_code", "errCode", "status", "statusCode")
MESSAGE_FIELD_HINTS = ("msg", "message", "errorMsg", "errorMessage", "error_message", "error", "detail")
SUCCESS_FIELD_HINTS = ("success", "ok")
# HTTP 状态的标准语义（RFC 9110 / 6585）；不含任何项目业务码
HTTP_CATEGORY = {
    400: "validation",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    415: "unsupported_media_type",
    422: "validation",
    429: "rate_limited",
}
NON_JSON = "<non-json>"
NO_BODY = "<no-body>"


def _status_int(key):
    text = str(key)
    return int(text) if text.isdigit() and 100 <= int(text) <= 599 else None


def _category_for_status(status):
    if status is None:
        return None
    if status >= 500:
        return "server_error"
    return HTTP_CATEGORY.get(status)


def _examples(media: dict, schema: dict) -> list:
    found = []
    if "example" in media:
        found.append(media["example"])
    for item in (media.get("examples") or {}).values():
        if isinstance(item, dict) and "value" in item:
            found.append(item["value"])
    if isinstance(schema, dict) and "example" in schema:
        found.append(schema["example"])
    return found


def _first(fields, hints):
    return next((hint for hint in hints if hint in fields), None)


class Evidence:
    """错误形态的统计：形状 → 状态，以及示例 / 样本里的码与消息。"""

    def __init__(self):
        self.shapes: dict[str, Counter] = {}  # 形状键 -> Counter(status)
        self.shape_fields: dict[str, tuple] = {}
        self.observations: list[dict] = []  # 示例或样本：status / fields / body / source / endpoint
        self.statuses = Counter()

    def shape(self, key, fields, status):
        self.shapes.setdefault(key, Counter())[status] += 1
        self.shape_fields[key] = fields
        self.statuses[status] += 1

    def observe(self, status, body, source, endpoint):
        kind = body_kind(body)
        fields = tuple(sorted(body)) if kind == "json" and isinstance(body, dict) else ()
        self.observations.append(
            {"status": status, "body": body, "fields": fields, "kind": kind, "source": source, "endpoint": endpoint}
        )


def collect_oas(document: dict, prefix: str, evidence: Evidence, quality: Counter) -> int:
    operations = list(iter_openapi_operations(document, prefix))
    for method, path, spec in operations:
        endpoint = f"{method.upper()} {path}"
        responses = spec.get("responses") or {}
        if not any(_status_int(key) and _status_int(key) >= 400 for key in responses):
            quality["接口未声明任何 4xx/5xx 响应"] += 1
        for key, response in responses.items():
            status = _status_int(key)
            if not isinstance(response, dict):
                continue
            content = response.get("content") or {}
            if status is None or status < 400:
                # 2xx 只看示例：HTTP 200 + 业务失败码风格的失败只会出现在示例里
                for media in content.values():
                    if not isinstance(media, dict):
                        continue
                    schema = resolve_schema(media.get("schema") or {}) if media.get("schema") else {}
                    for example in _examples(media, schema):
                        evidence.observe(status, example, "oas-example", endpoint)
                continue
            if not content:
                evidence.shape(NO_BODY, (), status)
                continue
            json_media = next(
                (media for name, media in content.items() if name.split(";")[0].strip().endswith(("/json", "+json"))),
                None,
            )
            if not isinstance(json_media, dict):
                evidence.shape(NON_JSON, (), status)
                continue
            raw = json_media.get("schema") or {}
            schema = resolve_schema(raw) if raw else {}
            props = schema.get("properties") if isinstance(schema, dict) and not schema_issues(schema) else None
            if props:
                fields = tuple(sorted(props))
                evidence.shape(",".join(fields), fields, status)
            else:
                quality["错误响应声明了 JSON 但 schema 无法展开为字段"] += 1
            for example in _examples(json_media, schema):
                evidence.observe(status, example, "oas-example", endpoint)
    return len(operations)


def load_samples(path: Path) -> list[dict]:
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    if not files:
        raise ValueError(f"样本目录里没有 .json 文件：{path}")
    samples = []
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"样本文件无法读取：{file}：{exc}") from exc
        for index, item in enumerate(data if isinstance(data, list) else [data]):
            status = item.get("status") if isinstance(item, dict) else None
            if not isinstance(status, int) or isinstance(status, bool) or "body" not in item:
                raise ValueError(f"样本 {file.name}[{index}] 须是 {{status: 整数, body: ...}}")
            samples.append(
                {"status": status, "body": item["body"], "endpoint": item.get("endpoint"), "file": file.name}
            )
    return samples


def needed_categories(document: dict, prefix: str) -> tuple[Counter, Counter]:
    """E 候选按当前 Pack 声明会期望哪些类别；返回 (全部期望, 契约未覆盖的期望)。"""
    import gen_e_series_candidates as gen

    wanted, missing = Counter(), Counter()
    for method, path, spec in iter_openapi_operations(document, prefix):
        for candidate in gen.derive_for_op(method.upper(), path, spec, {})["candidates"]:
            expect = candidate.get("errorExpect")
            if not expect:
                continue
            for category in expect["categories"]:
                wanted[category] += 1
            if expect.get("contract") != "declared":
                missing["/".join(expect["categories"])] += 1
    return wanted, missing


def _legacy_auth_codes():
    try:
        import security_helpers
    except ImportError:  # pragma: no cover
        return []
    return sorted(security_helpers._PROJECT_AUTH_CODES, key=lambda code: (isinstance(code, str), str(code)))


def _status_rules(statuses: Counter) -> list[dict]:
    """按 HTTP 语义把状态归到类别，一个类别一条规则。"""
    ordered = sorted(status for status in statuses if status is not None)
    return [
        {
            "category": category,
            "http_status": [status for status in ordered if _category_for_status(status) == category],
        }
        for category in dict.fromkeys(_category_for_status(status) for status in ordered)
        if category
    ]


def _layer_fields(fields) -> dict:
    layer = {"body_fields": list(fields)}
    code_field, message_field = _first(fields, CODE_FIELD_HINTS), _first(fields, MESSAGE_FIELD_HINTS)
    if code_field:
        layer["code_field"] = code_field
    if message_field:
        layer["message_field"] = message_field
    return layer


def suggest(evidence: Evidence, profile: rules.CandidateProfile, legacy_codes) -> tuple[dict, list[dict], list[str]]:
    """按形状分层给出建议声明；返回 (建议, 待定类别的业务码, 说明)。

    分层只看 body 形状：非 JSON 与无 body → 网关；与 candidate_profile 信封字段吻合的 → 业务；
    其余 JSON 形状里最常见的 → 框架。没有信封证据而另有一种 JSON 错误形状时，把它当作业务层候选。
    """
    notes: list[str] = []
    data_field = profile.envelope_data_field
    envelope = tuple(sorted(field for field in profile.envelope_fields if field != data_field))

    gateway_status = Counter()
    json_shapes: dict[tuple, Counter] = {}
    for key, statuses in evidence.shapes.items():
        if key in (NON_JSON, NO_BODY):
            gateway_status.update(statuses)
        else:
            json_shapes.setdefault(evidence.shape_fields[key], Counter()).update(statuses)

    def contains(fields, required):
        return bool(required) and set(required) <= set(fields)

    envelope_seen = any(contains(fields, envelope) for fields in json_shapes) or any(
        contains(item["fields"], envelope) for item in evidence.observations
    )
    others = sorted(
        ((fields, statuses) for fields, statuses in json_shapes.items() if not contains(fields, envelope)),
        key=lambda item: -sum(item[1].values()),
    )
    business_fields = envelope if envelope_seen else (others[1][0] if len(others) > 1 else None)
    framework = [item for item in others if item[0] != business_fields]
    if not envelope_seen and business_fields:
        notes.append(
            f"没有统一信封证据：把第二种错误 body 形状 {list(business_fields)} 当作业务层候选，"
            f"最常见的 {list(framework[0][0]) if framework else []} 当作框架层，按源码核对谁抛出哪种"
        )
    code_field = _first(business_fields or (), CODE_FIELD_HINTS)
    message_field = _first(business_fields or (), MESSAGE_FIELD_HINTS)
    success_field = _first(business_fields or (), SUCCESS_FIELD_HINTS)

    pending: list[dict] = []
    code_status: dict = {}
    business_statuses = Counter()
    for fields, statuses in json_shapes.items():
        if business_fields and contains(fields, business_fields):
            business_statuses.update(statuses)
    for item in evidence.observations:
        body, status = item["body"], item["status"]
        if not isinstance(body, dict) or not business_fields or not contains(item["fields"], business_fields):
            continue
        if not code_field or (success_field and body.get(success_field) is True):
            continue
        code = body.get(code_field)
        if code is None or isinstance(code, bool) or not isinstance(code, (int, str)):
            continue
        if (status is None or status < 400) and not (success_field and body.get(success_field) is False):
            continue  # 2xx 示例看不出是否失败时不纳入
        entry = code_status.setdefault((type(code).__name__, code), {"statuses": Counter(), "messages": Counter()})
        entry["statuses"][status] += 1
        message = body.get(message_field) if message_field else None
        if isinstance(message, str) and message:
            entry["messages"][message[:40]] += 1

    business_rules = []
    for (_, code), entry in code_status.items():
        statuses = sorted(status for status in entry["statuses"] if status is not None)
        category = next((_category_for_status(status) for status in statuses if _category_for_status(status)), None)
        record = {"code": code, "httpStatus": statuses, "messages": [m for m, _ in entry["messages"].most_common(3)]}
        if category and category != "server_error":
            rule = {"category": category, "codes": [code]}
            error_statuses = [status for status in statuses if status >= 400]
            if error_statuses:
                rule["http_status"] = error_statuses
            business_rules.append(rule)
        else:
            pending.append(record)
    if legacy_codes:
        known = {code for rule in business_rules for code in rule["codes"]}
        extra = [code for code in legacy_codes if code not in known]
        if extra:
            business_rules.append({"category": "unauthenticated", "codes": extra})
            notes.append(
                f"Pack 仍用 register_auth_reject_codes 登记认证码 {extra}：已写进建议的业务层规则；"
                "其中表示「无权限」的码请改为 forbidden"
            )

    suggested: dict = {}
    gateway_rules = _status_rules(gateway_status)
    if gateway_rules:
        suggested["gateway"] = {"rules": gateway_rules}
        if NO_BODY not in evidence.shapes:
            # 网关只见过非 JSON body（如 HTML 页）时限定形态，避免它认领业务或框架的 JSON 失败
            suggested["gateway"] = {"body": "non_json", **suggested["gateway"]}
    if framework:
        fields, statuses = framework[0]
        rules_out = _status_rules(statuses)
        if rules_out:
            suggested["framework"] = {**_layer_fields(fields), "rules": rules_out}
        if len(framework) > 1:
            notes.append(f"还有其他错误 body 形状未纳入建议：{[list(item[0]) for item in framework[1:4]]}")
    if business_fields:
        layer = _layer_fields(business_fields)
        if not business_rules and code_field is None:
            business_rules = [rule for rule in _status_rules(business_statuses) if rule["category"] != "server_error"]
        layer["rules"] = business_rules
        suggested["business"] = layer
        if success_field:
            suggested["success"] = {"field": success_field, "equals": True}
        if not business_rules:
            notes.append("business.rules 为空：按「待定类别的业务码」确认类别后补齐，空规则的声明不能装载")
    if pending:
        notes.append(
            f"{len(pending)} 个业务码只出现在 HTTP 2xx 或无标准语义的状态下，类别须人工确认（见待定类别的业务码）"
        )
    if suggested:
        try:
            parse_error_contract(suggested)
        except ErrorContractError as exc:
            notes.append(f"建议声明还不完整，补齐后才能写入：{exc}")
    return suggested, pending, notes


def analyse(document: dict, profile: rules.CandidateProfile, contract, prefix: str = "", samples=None) -> dict:
    evidence, quality = Evidence(), Counter()
    total = collect_oas(document, prefix, evidence, quality)
    sample_report = None
    if samples is not None:
        outcomes, unclassified = Counter(), []
        for sample in samples:
            status, body = sample["status"], sample["body"]
            kind = body_kind(body)
            if status >= 400:
                if kind == "json" and isinstance(body, dict):
                    fields = tuple(sorted(body))
                    evidence.shape(",".join(fields), fields, status)
                else:
                    evidence.shape(NON_JSON if kind == "non_json" else NO_BODY, (), status)
            evidence.observe(status, body, "sample", sample.get("endpoint"))
            result = classify_response(status, body, contract)
            label = result.outcome if result.outcome != "error" else f"{result.layer}:{result.category}"
            outcomes[label] += 1
            if result.leak:
                outcomes["leak"] += 1
            if result.outcome in ("unclassified", "no_contract"):
                unclassified.append(
                    {
                        "file": sample["file"],
                        "endpoint": sample.get("endpoint"),
                        "status": status,
                        "layer": result.layer,
                        "fields": sorted(body) if isinstance(body, dict) else kind,
                        "code": result.code,
                        "message": result.message[:60],
                    }
                )
        sample_report = {"total": len(samples), "byOutcome": dict(outcomes), "unclassified": unclassified[:50]}

    legacy = _legacy_auth_codes()
    suggested, pending, notes = suggest(evidence, profile, legacy)
    wanted, missing = needed_categories(document, prefix)
    declared = contract.declared_categories() if contract else {}
    known_kinds = set(rules.E_ERROR_EXPECTATIONS)
    stray = sorted(set(contract.expectations) - known_kinds) if contract else []
    if stray:
        notes.append(f"error_contract.expectations 里的 {stray} 不是会写出期望类别的 E 候选 kind，不会生效")
    unseen = sorted(category for category in declared if category not in wanted)
    return {
        **({"contractSource": rules.contract_source(document)} if rules.contract_source(document) else {}),
        "operations": total,
        "declared": {category: list(layers) for category, layers in declared.items()},
        "legacyAuthCodes": legacy,
        "suggested": suggested,
        "pendingBusinessCodes": pending,
        "notes": notes,
        "gaps": {
            "neededByCandidates": dict(wanted.most_common()),
            "candidatesMissingContract": dict(missing.most_common()),
            "declaredButNotNeeded": unseen,
        },
        "evidence": {
            "errorShapes": [
                {
                    "fields": list(evidence.shape_fields[key]) if key not in (NON_JSON, NO_BODY) else key,
                    "statuses": dict(counter),
                }
                for key, counter in sorted(evidence.shapes.items(), key=lambda item: -sum(item[1].values()))
            ][:20],
            "errorStatuses": dict(sorted(evidence.statuses.items())),
            "examples": sum(1 for item in evidence.observations if item["source"] == "oas-example"),
        },
        **({"samples": sample_report} if sample_report is not None else {}),
        "oasQuality": [{"issue": issue, "count": count} for issue, count in quality.most_common()],
    }


def _print_show(contract, legacy):
    if contract is None:
        print("所选 Pack 未声明 error_contract：拒绝类 E 候选只能待确认，断言返回 incomplete。")
    else:
        data = contract.to_dict()
        for name in LAYERS:
            layer = data.get(name)
            if not layer:
                print(f"  {name:9} 未声明")
                continue
            shape = f"body={layer['body']}" + (f" 字段={layer['body_fields']}" if layer["body_fields"] else "")
            print(f"  {name:9} {shape} code={layer['code_field']} msg={layer['message_field']}")
            for rule in layer["rules"]:
                match = {key: value for key, value in rule.items() if key != "category"}
                print(f"      → {rule['category']:22} {json.dumps(match, ensure_ascii=False)}")
        if data.get("success"):
            print(f"  success   {json.dumps(data['success'], ensure_ascii=False)}")
        if data.get("expectations"):
            print(f"  expectations {json.dumps(data['expectations'], ensure_ascii=False)}")
        declared = contract.declared_categories()
        missing = [category for category in CATEGORIES if category not in declared]
        listed = ", ".join(f"{name}({'/'.join(layers)})" for name, layers in declared.items())
        print(f"\n已声明类别：{listed}")
        print(f"未声明类别：{', '.join(missing) or '无'}")
    if legacy:
        print(f"\nregister_auth_reject_codes 登记的旧认证码：{legacy}（契约覆盖不到响应时仍按旧规则判定未认证）")


def _print_suggest(report: dict):
    print(
        f"OAS operation {report['operations']} 个；错误状态 {report['evidence']['errorStatuses']}；"
        f"示例 {report['evidence']['examples']} 个\n"
    )
    if report["evidence"]["errorShapes"]:
        print("错误响应形态（body 字段 → HTTP 状态）：")
        for item in report["evidence"]["errorShapes"]:
            print(f"  {item['fields']} → {item['statuses']}")
    if report.get("samples"):
        samples = report["samples"]
        print(f"\n样本 {samples['total']} 个，按当前契约分类：{samples['byOutcome']}")
        for item in samples["unclassified"][:10]:
            print(
                f"  未分类 {item['file']} {item.get('endpoint') or ''} http={item['status']} 层={item['layer']} "
                f"字段={item['fields']} code={item['code']!r} msg={item['message']}"
            )
    if report["notes"]:
        print("\n说明：")
        for note in report["notes"]:
            print(f"  - {note}")
    if report["suggested"]:
        print("\n核对后可写入 pack.json 的声明（统计结果，不是契约）：")
        print(json.dumps({"error_contract": report["suggested"]}, ensure_ascii=False, indent=2))
    else:
        print("\nOAS 与样本里没有可归层的错误形态；按真实错误响应补样本（--samples）或手工声明。")
    if report["pendingBusinessCodes"]:
        print("\n待定类别的业务码（确认类别后写进 business.rules）：")
        for item in report["pendingBusinessCodes"][:20]:
            print(f"  code={item['code']!r} http={item['httpStatus']} msg={item['messages']}")
    gaps = report["gaps"]
    if gaps["candidatesMissingContract"]:
        detail = "、".join(f"{name}×{count}" for name, count in gaps["candidatesMissingContract"].items())
        print(f"\nE 候选需要但契约未声明的类别：{detail}")
    if report["declared"]:
        print(f"已声明类别：{', '.join(report['declared'])}")
    if gaps["declaredButNotNeeded"]:
        print(f"已声明但当前候选用不到的类别：{', '.join(gaps['declaredButNotNeeded'])}")
    if report["oasQuality"]:
        print("\nOAS 本身限制错误契约推断的地方：")
        for item in report["oasQuality"]:
            print(f"  - {item['issue']}：{item['count']} 处")


def main():
    parser = argparse.ArgumentParser(description="查看或推荐所选 Pack 的 error_contract")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--show", action="store_true", help="打印当前生效的错误契约")
    mode.add_argument("--suggest", action="store_true", help="按 OAS 与样本统计错误形态并给出建议声明")
    parser.add_argument("--prefix", default="", help="只统计该路径前缀")
    parser.add_argument("--samples", help="样本响应文件或目录（JSON：{status, body, endpoint}）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    try:
        packs = init_project_pack()
        contract = rules.load_error_contract(packs)
        # Pack 的 install() 可能用 register_error_contract 覆盖清单声明，以运行期登记为准
        contract = get_error_contract() or contract
        if args.show:
            if args.json:
                print(
                    json.dumps(
                        {"contract": contract.to_dict() if contract else None, "legacyAuthCodes": _legacy_auth_codes()},
                        ensure_ascii=False,
                        indent=1,
                    )
                )
            else:
                _print_show(contract, _legacy_auth_codes())
            return
        document = load_openapi_snapshot(project_input_path("PLATFORM_OAS_BASELINE", required=False))
        samples = load_samples(Path(args.samples)) if args.samples else None
        report = analyse(document, rules.active_profile(), contract, args.prefix, samples)
    except ValueError as exc:
        parser.error(str(exc))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    else:
        _print_suggest(report)


if __name__ == "__main__":
    main()
