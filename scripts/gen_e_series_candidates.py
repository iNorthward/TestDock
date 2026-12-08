#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 OpenAPI 快照机械派生 E 系列（异常/安全）候选用例清单。

按接口参数 schema 自动枚举高度模板化的异常场景（规则见 docs/guides/候选案例生成规则.md「E 异常与安全」）：
  【通用鉴权】（认证方式按 Pack 的 e_series_role_map[].auth_scheme：token / signature / none）
  - 无 token（预期 401）
  - 坏/过期 token（预期 401）
  - 签名端：缺签名头 / 错签 / 签名后篡改 / 时间戳过期 / nonce 重放
  - 跨端/越权调用（低权限端 token 调管理/内部/风控接口，预期越权拒绝）
  - tenant-id 错位（拒绝或空，禁止串租户）
  - 公开接口（/public/）反向标注：无 token 应放行，不生成鉴权拒绝候选
  【参数健壮性】
  - 每个 required query 参数缺失一条
  - 每个 integer/枚举参数非法值一条 + 数值边界（溢出/负数）
  - 每个自由文本筛选参数注入探针（SQL/XSS/%通配符/超长串/emoji）
  - 时间参数非法（From > To）
  【分页滥用】（参数名取自 Pack 的 candidate_profile）
  - 分页越界（页码 0/-1/999999，条数 0/-1）
  - 条数超大（10000，防全量拉表）；只有条数参数的接口也生成
  - 游标分页：非法 / 不存在 / 他人数据的游标
  【水平越权】（规范最高优先级）
  - 列表/详情接口带资源 id（userId/clientId/orderId/{id} 等）：用户 A token 传用户 B 资源 id
  - 单资源详情接口：不存在 id（0/-1/99999999）应 not-found 而非 5xx
  【写接口补充】
  - requestBody 逐字段：必填缺失 / 枚举违规 / 类型违规（$ref 自动展开 components/schemas）
  - 错误 method（GET 调写接口）应 405/拒绝
  - 错误 content-type（text/plain）应拒绝
  - create/save/submit 类：重复提交应幂等或拒绝；其余 POST 业务动作先确认幂等语义
  - 写接口上的候选一律 mode=live（拒绝类写请求没被拒绝就会真的写入）
  【POST 查询接口】Pack 在 candidate_profile.read_post_paths 声明后按读接口处理：
  - body 顶层字段与 query 参数一样做必填 / 枚举 / 类型 / 注入 / 区间倒置，不生成写类候选

每条拒绝类候选带 errorExpect（期望的拒绝类别，按 Pack 的 error_contract 分层判定，断言用
security_helpers.sub_error_expect）；没有 error_contract 时认证与参数校验类候选降到 confirm。

并对照 coverage.json 标记该路径现有用例数，供 Agent 补全「具体业务码断言」后落地为 *_cases.py。本脚本只产出候选，不写死断言码。
注入/越权/拒绝断言统一复用 test-platform/common/security_helpers.py，本脚本不复制 payload。

用法：
  python3 scripts/gen_e_series_candidates.py --prefix /v1/items
  python3 scripts/gen_e_series_candidates.py --prefix /v1/users --json
  python3 scripts/gen_e_series_candidates.py --covered-only   # 只针对已接入用例的路径
"""

from __future__ import annotations
import argparse
import json
import re
from pathlib import Path
from candidate_inputs import load_coverage as _load_coverage
from candidate_inputs import load_openapi_snapshot, iter_openapi_operations
import _platform_paths
import candidate_rules as rules
from candidate_rules import candidate_key  # noqa: F401  (re-exported for callers)
from openapi_contract import (
    body_location,
    media_schemas,
    node_constraints,
    parameter_elements,
    required_body_elements,
    resolve_schema,
    schema_elements,
    schema_issues,
    schema_nodes,
)
from project_inputs import init_project_pack, pack_data_path, project_input_path

ROOT = Path(__file__).resolve().parents[1]

LOCAL_OAS = project_input_path("PLATFORM_OAS_BASELINE", required=False)
COVERAGE_JSON = pack_data_path("coverage.json")
SELECTED_PACKS = init_project_pack(ROOT)

# Project role/path semantics are supplied by the selected Pack manifest. With no
# declaration, cross-side candidates stay explicitly unconfirmed.
AUTH_SCHEMES = ("token", "signature", "none")

ROLE_MAP = []
ROLE_MAP_ERROR = None  # 声明有误时在 main / derive_for_op 里报出来，不在导入时退出
ROLE_AUTH = {}  # prefix -> {"scheme": token/signature/none, "tenant": bool}
SELF_SERVICE_ROLES = set()
PUBLIC_PATH_SEGMENTS = set()
PUBLIC_OPERATIONS = set()  # "GET /path" 或 "/path"（任意方法）


def role_headers(entry, key):
    names = entry.get(key, [])
    if not isinstance(names, list) or any(
        not isinstance(n, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~\w-]+", n, re.ASCII) for n in names
    ):
        raise ValueError(f"e_series_role_map[{entry['prefix']}].{key} 必须是 HTTP 头名数组")
    folded = {n.lower() for n in names}
    if len(folded) != len(names):
        raise ValueError(f"e_series_role_map[{entry['prefix']}].{key} 含重复头名")
    return folded


for selected_pack in SELECTED_PACKS:
    PUBLIC_PATH_SEGMENTS.update(selected_pack.get("e_series_public_path_segments") or [])
    for operation in selected_pack.get("e_series_public_operations") or []:
        parts = str(operation).split()
        PUBLIC_OPERATIONS.add(f"{parts[0].upper()} {parts[1]}" if len(parts) == 2 else str(operation).strip())
    for entry in selected_pack.get("e_series_role_map") or []:
        if not isinstance(entry, dict) or not str(entry.get("prefix") or "").startswith("/"):
            ROLE_MAP_ERROR = (
                ROLE_MAP_ERROR or f"e_series_role_map 条目无效：prefix 必须是以 / 开头的路径前缀，实际为 {entry!r}"
            )
            continue
        bad_flag = next(
            (
                flag
                for flag in ("self_service", "auth_confirmed", "tenant_isolation")
                if flag in entry and not isinstance(entry[flag], bool)
            ),
            None,
        )
        if bad_flag:
            ROLE_MAP_ERROR = ROLE_MAP_ERROR or (
                f"e_series_role_map[{entry['prefix']}].{bad_flag} 必须是布尔值，实际为 {entry[bad_flag]!r}"
            )
            continue
        role = str(entry.get("role") or "other")
        ROLE_MAP.append(
            (
                str(entry["prefix"]),
                (
                    role,
                    str(entry.get("cross_side_desc") or "用未授权身份调用该端接口"),
                    bool(entry.get("auth_confirmed")),
                ),
            )
        )
        scheme = str(entry.get("auth_scheme") or "token")
        if scheme not in AUTH_SCHEMES:
            ROLE_MAP_ERROR = ROLE_MAP_ERROR or (
                f"e_series_role_map[{entry['prefix']}].auth_scheme={scheme!r} 无效；可用值：{'/'.join(AUTH_SCHEMES)}"
            )
            continue
        try:
            auth_headers, tenant_headers = role_headers(entry, "auth_headers"), role_headers(entry, "tenant_headers")
            if auth_headers & tenant_headers:
                raise ValueError(f"e_series_role_map[{entry['prefix']}] 的 auth_headers 与 tenant_headers 不能重叠")
        except ValueError as exc:
            ROLE_MAP_ERROR = ROLE_MAP_ERROR or str(exc)
            continue
        ROLE_AUTH[str(entry["prefix"])] = {
            "scheme": scheme,
            "tenant": entry.get("tenant_isolation") is not False,
            "auth_headers": auth_headers,
            "tenant_headers": tenant_headers,
        }
        if entry.get("self_service") is True:
            SELF_SERVICE_ROLES.add(role)
ROLE_MAP.sort(key=lambda item: len(item[0]), reverse=True)

# 分层错误契约（Pack 的 error_contract）：候选按它写出期望的拒绝类别，没有声明时拒绝类候选保持待确认
try:
    # Pack 的 install() 可以用 register_error_contract 覆盖清单声明；以运行期登记为准，与断言 helper 一致
    from error_contract import get_error_contract

    ERROR_CONTRACT = get_error_contract() or rules.load_error_contract(SELECTED_PACKS)
    ERROR_CONTRACT_ERROR = None
except ValueError as exc:
    ERROR_CONTRACT, ERROR_CONTRACT_ERROR = None, str(exc)


def load_coverage(*, required: bool = False) -> dict[str, dict]:
    return _load_coverage(COVERAGE_JSON, required=required)


def body_schema_of(spec: dict) -> dict:
    """取 requestBody 的 json schema 并展开 $ref。"""
    request_body = spec.get("requestBody") or {}
    if schema_issues(request_body):
        return resolve_schema(request_body)
    raw = request_body.get("content", {}).get("application/json", {}).get("schema", {})
    return resolve_schema(raw) if raw else {}


def side_of(path: str) -> tuple[str, str, bool]:
    """返回 (角色标签, cross_side 文案, auth_confirmed)；未知端鉴权模型视为未确认。"""
    for prefix, role in ROLE_MAP:
        if path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/"):
            return role
    return "other", "用低权限/他端 token 调该接口（确认端角色后细化）", False


def auth_of(path: str) -> dict:
    """该路径所属端的认证方式与是否有租户隔离；未声明时按 token + 有租户处理。"""
    for prefix, _ in ROLE_MAP:
        if path == prefix.rstrip("/") or path.startswith(prefix.rstrip("/") + "/"):
            return ROLE_AUTH.get(prefix, {"scheme": "token", "tenant": True})
    return {"scheme": "token", "tenant": True}


def is_public(path: str, method: str | None = None) -> bool:
    """公开接口由所选 Pack 声明（逐接口清单或路径片段）；没有声明不猜测公开语义。"""
    if path in PUBLIC_OPERATIONS or (method and f"{method.upper()} {path}" in PUBLIC_OPERATIONS):
        return True
    return bool(set(path.strip("/").split("/")) & PUBLIC_PATH_SEGMENTS)


def is_single_resource(method: str, path: str, all_query: list, shape=None) -> bool:
    """单资源（详情）接口：适合派生「不存在 id」候选。"""
    shape = shape or rules.classify(method, path, {"parameters": all_query})
    if shape.detail:
        return True
    has_id = any(rules.words(p["name"]) == ["id"] for p in shape.filters)
    return shape.read and not shape.paginated and not shape.list_like and has_id


def _number_checks(add, name, schema, desc, *, kind_type, kind_boundary, expect_type, expect_boundary, where):
    """数值参数：非法类型一条；声明了边界或整型位宽时再加一条边界。"""
    ptype = rules.schema_kind(schema)
    enums = rules.enum_from_schema(schema) or rules.enum_from_desc(desc)
    hint = f"（合法枚举≈{enums[:3]}{'...' if len(enums) > 3 else ''}）" if enums else ""
    add(kind_type, f"{name} 传非法值 -999/abc{hint}", param=name, expect=expect_type, **{"in": where})
    if enums and where != "path":
        return
    fmt = schema.get("format")
    limits = {k: schema[k] for k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum") if k in schema}
    if limits or (ptype == "integer" and fmt in ("int32", "int64")):
        boundary = (
            str(limits)
            if limits
            else ("9223372036854775808（超 int64）" if fmt == "int64" else "2147483648（超 int32）")
        )
        add(
            kind_boundary,
            f"{name} 边界：{boundary}",
            param=name,
            expect=expect_boundary,
            constraints=limits,
            format=fmt,
            **{"in": where},
        )


STRING_FORMATS = frozenset(
    {"date", "date-time", "time", "uuid", "email", "uri", "uri-reference", "hostname", "ipv4", "ipv6"}
)
FORM_MEDIA = frozenset({"multipart/form-data", "application/x-www-form-urlencoded"})


def _text_parameter(name, schema, paired, profile):
    return not (
        rules.enum_from_schema(schema)
        or name in paired
        or rules.is_id_param(name)
        or rules.is_enum_name(name)
        or rules.is_bool_param(name, schema)
        or rules.is_sort_param(name, profile)
        or schema.get("format") in ("date", "date-time", "time", "uuid")
    )


def _free_text(name, schema, paired, profile):
    return _text_parameter(name, schema, paired, profile) and not schema.get("format") and not schema.get("pattern")


def _string_checks(schema):
    for keyword, suffix in (
        ("maxLength", "maxlength"),
        ("minLength", "minlength"),
        ("pattern", "pattern_violation"),
        ("format", "format_violation"),
    ):
        value = schema.get(keyword)
        if value is None or (keyword == "minLength" and value == 0) or (keyword == "pattern" and not value):
            continue
        if keyword == "format" and value not in STRING_FORMATS:
            continue
        yield keyword, suffix, value


def _param_key(param):
    return param["in"], param["name"].lower() if param["in"] == "header" else param["name"]


def _protected_parameters(spec, auth, public):
    if public:
        return {}
    reserved = {}
    kind = {"token": "no_token", "signature": "sign_missing"}.get(auth["scheme"])
    if kind:
        for where, name in spec.get("x-platform-security-parameters", []):
            reserved[(where, name.lower() if where == "header" else name)] = kind
        for name in auth.get("auth_headers", ()):
            reserved[("header", name)] = kind
        if auth["scheme"] == "token":
            reserved[("header", "authorization")] = kind
    if auth["tenant"]:
        for name in auth.get("tenant_headers", ()):
            reserved[("header", name)] = "bad_tenant"
    return reserved


def _parameter_checks(add, ep, parameters, protected):
    # Process old query candidates before these, even when a header was declared first.
    for p in sorted(parameters, key=lambda p: (("query", "path", "header", "cookie").index(p["in"]), p["name"])):
        if _param_key(p) in protected:
            continue
        where, name, schema = p["in"], p["name"], p.get("schema") or {}
        kind = rules.schema_kind(schema)
        location = {"in": where}
        if where in ("header", "cookie"):
            if p.get("required"):
                add("missing_required", f"缺失必填 {where} 参数 {name}", "按拒绝契约核对", param=name, **location)
            if rules.enum_from_schema(schema):
                add(
                    "invalid_enum",
                    f"{where} 参数 {name} 传声明枚举外的值",
                    "按契约拒绝或返回空结果",
                    param=name,
                    enum=schema["enum"],
                    **location,
                )
            if kind in ("integer", "number"):
                add(
                    "invalid_type",
                    f"{where} 参数 {name} 无法绑定为声明数值类型",
                    "按输入契约核对",
                    param=name,
                    **location,
                )
        if where == "path" and kind in ("integer", "number"):
            _number_checks(
                add,
                name,
                schema,
                p.get("description", ""),
                kind_type="invalid_type",
                kind_boundary="number_boundary",
                expect_type="按路径绑定契约核对",
                expect_boundary="按路径声明的边界核对",
                where=where,
            )
        if (
            where == "query"
            and kind == "array"
            and rules.schema_kind(schema.get("items") or {}) in ("number", "integer")
        ):
            add(
                "invalid_type",
                f"{name} 数组的一项无法绑定为数值",
                "按数组项绑定契约核对",
                param=name,
                elements=[f"{ep}|query.{name}[]|type"],
                **location,
            )
        if where in ("query", "path", "header") and kind == "string":
            for keyword, suffix, value in _string_checks(schema):
                add(
                    "param_" + suffix,
                    f"{where} 参数 {name} 违反 {keyword}={value}",
                    "按参数拒绝契约核对",
                    param=name,
                    elements=[f"{ep}|{where}.{name}|{keyword}"],
                    constraints={keyword: value},
                    **location,
                )


def _body_field(add, ep, media, path, schema, required, *, write, paired, profile):
    location = body_location(media)
    base = f"{ep}|{location}.{path}|"
    kind = rules.schema_kind(schema)
    leaf = path.rsplit(".", 1)[-1].removesuffix("[]")

    def emit(kind, text, checks, **extra):
        add(
            kind,
            text,
            "按原始请求表示和已确认的输入契约核对，拒绝写入时复核无副作用",
            param=path,
            elements=[base + check for check in checks],
            mediaType=media,
            **{"in": location},
            **extra,
        )

    if required:
        parent = path.rpartition(".")[0]
        condition = f"（仅当父字段 {parent} 出现时成立）" if parent else ""
        emit("body_missing_required", f"缺少必填字段 {path}{condition}", ["required"])
    if schema.get("format") == "binary":
        return
    if required and kind in ("integer", "number", "boolean", "string", "object", "array"):
        nullable = schema.get("nullable") or (isinstance(schema.get("type"), list) and "null" in schema["type"])
        if not nullable:
            emit("body_null_required", f"必填字段 {path} 显式传 null", ["nullable" if "nullable" in schema else "type"])
    if rules.enum_from_schema(schema):
        emit("body_enum_violation", f"{path} 传声明枚举外的值", ["enum"], enum=schema["enum"])
    if kind in ("integer", "number", "boolean", "string", "object", "array"):
        need_binding = kind == "string" or location == "form"
        extra = (
            {"uncertain": True, "confirmation": "字符串可能自动转换，表单按媒体类型绑定，先确认拒绝口径"}
            if need_binding
            else {}
        )
        emit("body_type_violation", f"{path} 传与 {kind} 不符的值", ["type"], **extra)
    if kind in ("integer", "number"):
        limits = {
            k: schema[k]
            for k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")
            if k in schema
        }
        if limits:
            emit(
                "body_number_boundary", f"{path} 越过声明数值边界 {limits}", number_elements(limits), constraints=limits
            )
    if kind == "string":
        for keyword, suffix, value in _string_checks(schema):
            emit(
                "body_" + suffix,
                f"{path} 违反 {keyword}={value}",
                [keyword],
                constraints={keyword: value},
                **({keyword: value} if keyword in ("pattern", "format") else {}),
            )
        if write and _free_text(leaf, schema, paired, profile):
            emit(
                "body_injection",
                f"{path} 自由文本中的特殊字符按字符串原值处理",
                ["type"],
                confirmation="确认允许的文本、拒绝条件及写后核对方法",
            )


def number_elements(limits):
    return [
        key
        for key, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum"))
        if key in limits or exclusive in limits
    ]


def _is_array(schema):
    return isinstance(schema, dict) and (
        rules.schema_kind(schema) == "array"
        or (
            "type" not in schema
            and not schema.keys() & {"properties", "oneOf", "anyOf"}
            and bool(schema.keys() & {"items", "minItems", "maxItems", "uniqueItems"})
        )
    )


def _array_checks(add, ep, media, path, schema):
    where = body_location(media)
    location = f"{where}.{path}" if path else where
    # An array item that is itself an array already owns the historical parameter "[]".
    param = path or ("$" if _is_array(schema.get("items")) else "[]")
    limits = {k: schema[k] for k in ("minItems", "maxItems") if k in schema and (k != "minItems" or schema[k] > 0)}
    if limits:
        add(
            "body_array_size",
            f"{location} 数组项数超出 {limits}",
            "保持其他输入合法，在声明的长度边界外核对 validation 拒绝",
            param=param,
            mediaType=media,
            constraints=limits,
            elements=[f"{ep}|{location}|{k}" for k in limits],
            **{"in": where},
        )
    if schema.get("uniqueItems") is True:
        minimum, maximum = schema.get("minItems", 0), schema.get("maxItems")
        gaps = []
        if maximum is not None and maximum < max(2, minimum):
            gaps.append("声明的长度范围无法容纳两个合法的重复项，不能单独验证 uniqueItems")
        add(
            "body_array_unique",
            f"{location} 包含两个相同的合法数组项",
            "保持数组长度及各项其他约束合法，重复同一个原始 JSON 值，按 validation 拒绝契约核对",
            param=param,
            mediaType=media,
            constraints={"uniqueItems": True},
            elements=[f"{ep}|{location}|uniqueItems"],
            **{"in": where},
            **({"inputGaps": gaps, "confirmFirst": True} if gaps else {}),
        )


def _body_checks(add, ep, request, profile, write, *, field_checks, legacy_unresolved):
    reasons, gap_ids = [], set()
    parsed_root_array = False
    # JSON keys predate form support and must win name collisions regardless of declaration order.
    for media, schema in sorted(media_schemas(request), key=lambda pair: (pair[0] != "application/json", pair[0])):
        where = body_location(media)
        schema = resolve_schema(schema)
        problems = schema_issues(schema)
        if where == "form" and media.partition(";")[0].strip().lower() not in FORM_MEDIA:
            problems.append(f"未支持的媒体类型 {media}")
        if not schema:
            problems.append(f"{media} 未声明 schema")
        elif not schema.get("properties") and not _is_array(schema):
            problems.append(f"{media} 请求体无法按对象字段或数组项展开")
        if problems:
            reasons.extend(problems)
            gap_ids.add(f"{ep}|{where}|declared")
            gap_ids.update(schema_elements(ep, where, schema, request.get("required") is True))
            continue
        if _is_array(schema):
            parsed_root_array = True
            partial = rules.spec_gaps({"requestBody": schema})
            if partial:
                reasons.extend(partial)
                gap_ids.add(f"{ep}|{where}|declared")
        paired_by_parent = {}
        for path, node, required in schema_nodes(schema, branches=False):
            if _is_array(node):
                _array_checks(add, ep, media, path, node)
            if not field_checks:
                continue
            if node.get("properties"):
                params = [{"name": k, "schema": value} for k, value in node["properties"].items()]
                paired_by_parent[path] = {pair[side] for pair in rules.range_pairs(params) for side in ("from", "to")}
            if "oneOf" in node or "anyOf" in node:
                location = f"{where}.{path}" if path else where
                reasons.append(f"{media} {location} 须按完整联合分支确认字段约束")
                gap_ids.update(schema_elements(ep, where, node, required, prefix=path))
            if not path:
                continue
            if not write and where == "body" and "." not in path and "[]" not in path:
                # A read POST already treats top-level JSON fields as query filters.
                continue
            if node.get("format") == "binary":
                reasons.append(f"{media} {path} 文件字段仅规划必填缺失，内容与文件表示待核对")
                gap_ids.update(f"{ep}|{where}.{path}|{k}" for k in node_constraints(node, False))
            _body_field(
                add,
                ep,
                media,
                path,
                node,
                required,
                write=write,
                profile=profile,
                paired=paired_by_parent.get(path.rpartition(".")[0], ()),
            )
    if not request.get("content"):
        reasons.extend(schema_issues(request) or ["requestBody 缺少 content/schema"])
        gap_ids.add(f"{ep}|body|declared")
    if field_checks and (reasons or legacy_unresolved):
        text = "；".join(dict.fromkeys(reasons))
        add(
            "request_schema_unresolved",
            text or "历史候选键，当前媒体类型已能按字段派生",
            text or "按同接口逐字段候选落地",
            uncertain=True,
            reasons=list(dict.fromkeys(reasons)),
            inputGaps=list(dict.fromkeys(reasons)),
            elements=sorted(gap_ids),
            historical=parsed_root_array and not reasons,
        )


def derive_for_op(method: str, path: str, spec: dict, cov: dict) -> dict:
    if ROLE_MAP_ERROR or ERROR_CONTRACT_ERROR:
        raise ValueError(ROLE_MAP_ERROR or ERROR_CONTRACT_ERROR)  # 评分卡等调用方会把它转成命令行错误
    ep = f"{method} {path}"
    profile = rules.active_profile()
    shape = rules.classify(method, path, spec, profile)
    role, cross_side_desc, auth_confirmed = side_of(path)
    security = spec.get("security")
    public = security == [] or (isinstance(security, list) and {} in security)
    auth_known = security is not None or auth_confirmed
    if security is None:
        public = is_public(path, method)
        auth_known = auth_known or public

    path_params = list(shape.path_params)
    filters = shape.business_filters  # query 参数；POST 查询接口还包含 body 顶层字段
    single = is_single_resource(method, path, list(shape.filters), shape)
    is_write = method in ("POST", "PUT", "PATCH", "DELETE") and not shape.read_post

    body = body_schema_of(spec)
    has_body = bool(body.get("properties")) and not schema_issues(body)

    candidates: list[dict] = []
    historical_candidates = []

    body_fields = set(body.get("properties") or {}) if has_body else set()
    parameters = {(p["in"], p["name"]): p for p in [*spec.get("parameters", []), *shape.filters]}

    def filter_links(names, *checks):
        return {
            eid
            for name in names
            if name
            for eid in parameter_elements(ep, parameters[shape.location(name), name], *checks)
        }

    used_keys = set()

    def add(kind, desc, expect, param=None, *, historical=False, **extra):
        key = candidate_key(ep, kind, param)
        if key in used_keys and param and "in" in extra:
            # Older query/JSON keys keep priority. Only a second location/media needs qualification.
            key = candidate_key(ep, kind, f"{extra.get('mediaType') or extra['in']}.{param}")
        used_keys.add(key)
        c = {"kind": kind, "desc": desc, "expect": expect, "key": key}
        if param:
            c["param"] = param
            if "in" not in extra and "+" not in param:
                # 参数类候选都带位置：写接口 body 字段是 body，其余取参数声明的位置
                c["in"] = (
                    "body" if kind.startswith("body_") or (is_write and param in body_fields) else shape.location(param)
                )
        c.update(extra)
        if "elements" not in c:
            checks = {
                "missing_required": ("required",),
                "invalid_type": ("type",),
                "invalid_enum": () if c.get("enumSource") == "description" else ("enum",),
            }.get(kind, ())
            if kind in ("number_boundary", "body_number_boundary"):
                checks = number_elements(c.get("constraints", {}))
                if c.get("format") and not checks:
                    checks.append("format")
            c["elements"] = [f"{ep}|{c['in']}.{param}|{check}" for check in checks]
            if kind in ("public_no_auth", "no_token", "bad_token", "auth_scheme_unverified") or kind.startswith(
                "sign_"
            ):
                c["elements"] = [f"{ep}|operation|security"] if security is not None else []
        used = parameters.get((c.get("in"), param))
        if used and not c.get("compatibilityOnly"):
            c["elements"] = sorted(set(c["elements"]) | set(parameter_elements(ep, used)))
        if c.get("params"):
            c["elements"] = sorted(set(c["elements"]) | filter_links(c["params"]))
        (historical_candidates if historical else candidates).append(c)

    # ===== 1. 通用鉴权 =====
    if public:
        add("public_no_auth", "公开接口：无 token 访问应放行", "按实际响应形状和 Adapter 判断成功；不得因缺认证拒绝")
    else:
        auth = auth_of(path)
        if auth["scheme"] == "signature":
            reject = "按 Auth Adapter 确认验签失败的 HTTP 状态与业务码"
            add("sign_missing", "缺少签名相关请求头", reject)
            add("sign_invalid", "签名值错误（密钥或签名串不对）", reject)
            add("sign_body_tamper", "签名后篡改 body 或 query 再发送", reject + "；禁止按篡改后的内容处理")
            add("sign_expired", "时间戳超出允许窗口", reject + "；窗口大小按项目签名契约")
            add(
                "sign_replay",
                "同一 nonce / 同一签名请求原样重放",
                "第二次被拒绝；写接口不得产生第二次副作用",
                note="每个探针使用新的 nonce 与时间戳，重放候选除外",
            )
        elif auth["scheme"] == "token":
            add("no_token", "无 token 访问", "按 Auth Adapter 确认 HTTP 状态与未登录业务码")
            add("bad_token", "伪造/过期 token", "按 Auth Adapter 确认 HTTP 状态与未登录业务码")
        if auth["tenant"]:
            add("bad_tenant", "错误租户标识", "确认项目租户隔离后断言拒绝或隔离，禁止串数据", uncertain=True)
        if auth["scheme"] == "none":
            add(
                "auth_scheme_unverified",
                "Pack 声明该端不走平台已知的认证方式",
                "确认该端的真实准入方式（来源校验、回调验签等）后补拒绝候选；未确认前不得视为公开接口",
                uncertain=True,
            )
        if auth_confirmed:
            add("cross_side", cross_side_desc, "按 Pack 权限与 Adapter 拒绝契约验证越权拒绝或隔离")
        else:
            add(
                "cross_side",
                cross_side_desc + "（先确认该端是否走 user-token 鉴权）",
                "若走 user-token 则越权拒绝；否则据实际鉴权模型（内网/签名）调整预期，勿假设必拒",
                uncertain=True,
            )

    if not auth_known:
        for candidate in candidates:
            candidate["uncertain"] = True
            candidate["expect"] = "先确认 Pack/Adapter 鉴权与租户契约；" + candidate["expect"]

    # ===== 2. 分页滥用 =====
    if shape.paginated or shape.size_param:
        page_name, size_name = shape.page_param, shape.size_param
        if page_name:
            probes = f"{page_name}=0/-1/999999" + (f"、{size_name}=0/-1" if size_name else "")
            add(
                "page_abuse",
                f"分页越界（{probes}）",
                "核对声明的分页类型和上下界，越界时拒绝或安全兜底（空页），禁止 5xx",
                elements=sorted(
                    filter_links([page_name], "type", "minimum", "maximum")
                    | filter_links([size_name], "type", "minimum")
                ),
                **{"in": shape.location(page_name)},
            )
        if size_name:
            # 没有页码时，条数参数自己的 0 / 负数也在这里探
            low = "" if page_name else f"{size_name}=0/-1、"
            size_schema = next((p.get("schema") or {} for p in shape.filters if p["name"] == size_name), {})
            declared_default = size_schema.get("default")
            try:
                large_default = declared_default is not None and float(declared_default) >= 10000
            except (TypeError, ValueError):
                large_default = False
            extra = (
                {
                    "uncertain": True,
                    "note": f"{size_name} 的声明默认值已是 {declared_default}，10000 不算超大；"
                    "先确认服务端实际上限，再决定探针取值或是否保留本条",
                }
                if large_default
                else {}
            )
            add(
                "page_size_abuse",
                f"{low}{size_name}=10000 超大条数",
                "有声明上限时按实际边界核对截断或拒绝；0 / 负数须拒绝或安全兜底",
                elements=sorted(filter_links([size_name], "type", "minimum", "maximum")),
                **{"in": shape.location(size_name)},
                **extra,
            )
        if shape.cursor_param:
            add(
                "cursor_abuse",
                f"{shape.cursor_param} 传不存在 / 格式错误 / 他人数据的游标",
                "拒绝或空页，禁止 5xx，禁止返回不属于当前身份的数据",
                param=shape.cursor_param,
                elements=sorted(filter_links([shape.cursor_param], "type", "format")),
                **{"in": shape.location(shape.cursor_param)},
            )

    # ===== 3. 水平越权：仅自服务端（查自己的数据）才有意义 =====
    #   管理/内部端管理员本就可查任意用户，越权轴是跨租户（bad_tenant），不发 cross_user，
    #   否则会生成「预期方向错」的候选（管理员查他人本是设计内行为）。
    if role in SELF_SERVICE_ROLES:
        # 写接口的归属 id 常在 body（如下单时的账户 id），一并纳入
        body_ids = (
            [{"name": name, "in": "body", "schema": fs} for name, fs in body["properties"].items()]
            if is_write and has_body
            else []
        )
        for p in filters + path_params + body_ids:
            name = p["name"]
            if not rules.is_owner_id_param(name, profile):
                continue
            add(
                "cross_user",
                f"用户 A token 传用户 B 的 {name}",
                "拒绝或结果仅归属 A，禁止返回 B 数据（security_helpers.assert_no_cross_user_leak）",
                param=name,
                elements=parameter_elements(ep, p),
                **{"in": p.get("in", "query")},
            )

    # ===== 3b. 单资源不存在 id =====
    if single:
        # 主键优先取 id 类参数；没有时取必填参数或编码类参数（按 code / key 查单条的接口）
        lookup = filters + path_params
        key_param = (
            next((p for p in lookup if rules.is_id_param(p["name"])), None)
            or next((p for p in lookup if p.get("required")), None)
            or next((p for p in lookup if rules.is_exact_param(p["name"], profile)), None)
        )
        if key_param:
            add(
                "resource_not_found",
                f"{key_param['name']} 传不存在的值（如 0 / -1 / 99999999 / 不存在的编码）",
                param=key_param["name"],
                **{"in": key_param["in"]},
                expect="not-found / 空 data，禁止 5xx",
            )

    # ===== 4. 筛选参数健壮性（query；POST 查询接口含 body 字段） =====
    pairs = rules.range_pairs(filters)
    paired = {name for pair in pairs for name in (pair["from"], pair["to"])}
    for p in filters:
        name = p["name"]
        schema = p.get("schema") or {}
        ptype = rules.schema_kind(schema)
        desc = p.get("description", "")
        where = p.get("in", "query")

        # 4.1 必填缺失
        if p.get("required"):
            add("missing_required", f"必填参数 {name} 缺失", param=name, expect="参数校验失败业务码", **{"in": where})

        if rules.enum_from_schema(schema):
            add(
                "invalid_enum",
                f"{name} 传声明 enum 之外的值",
                param=name,
                expect="按参数与业务契约断言拒绝或空结果，禁止 5xx",
                enum=schema["enum"],
                **{"in": where},
            )
        elif ptype == "string" and rules.is_enum_name(name) and rules.enum_from_desc(desc):
            add(
                "invalid_enum",
                f"{name} 传描述取值之外的值",
                param=name,
                expect="拒绝或空结果，禁止 5xx；取值来自描述文字，全集以枚举定义为准",
                enum=rules.enum_from_desc(desc),
                enumSource="description",
                uncertain=True,
                **{"in": where},
            )

        # 4.2 数值：非法类型 + 边界
        if ptype in ("integer", "number"):
            _number_checks(
                add,
                name,
                schema,
                desc,
                kind_type="invalid_type",
                kind_boundary="number_boundary",
                expect_type="参数校验失败或空结果（勿假绿）",
                expect_boundary="按声明边界测试拒绝或安全兜底，禁止 5xx",
                where=where,
            )

        # 4.3 注入：仅自由文本参数（跳过 id/枚举/布尔/区间/排序/带 schema.enum）
        elif ptype == "string":
            if _text_parameter(name, schema, paired, profile):
                add(
                    "injection",
                    f"{name} 的特殊字符按输入契约处理",
                    param=name,
                    expect="核对参数被拒绝或按字面值绑定后的结果；响应不能含内部错误或意外扩大结果集",
                    **{"in": where},
                )

    # 4.4 区间倒置
    for pair in pairs:
        if pair["kind"] == "time":
            add(
                "invalid_time_range",
                f"{pair['from']} > {pair['to']}（时间倒置）",
                param=f"{pair['from']}+{pair['to']}",
                params=[pair["from"], pair["to"]],
                expect="拒绝或空结果，禁止 5xx",
                **{"in": shape.location(pair["from"])},
            )
        else:
            add(
                "invalid_number_range",
                f"{pair['from']} > {pair['to']}（区间倒置）",
                param=f"{pair['from']}+{pair['to']}",
                params=[pair["from"], pair["to"]],
                expect="拒绝或空结果，禁止 5xx",
                **{"in": shape.location(pair["from"])},
            )

    # ===== 5. 写接口 =====
    if is_write:
        # 5.1 错误 method / content-type
        if "GET" not in spec.get("x-platform-path-methods", []):
            if "method_not_allowed" in (ERROR_CONTRACT.declared_categories() if ERROR_CONTRACT else {}):
                add("method_not_allowed", "用 GET 调该写接口", "按 error_contract 的 method_not_allowed 断言拒绝")
            else:
                add("method_not_allowed", "用 GET 调该写接口", "确认路由后断言 405 / 拒绝", uncertain=True)
        media = list(media_schemas(spec.get("requestBody") or {}))
        media_types = [m for m, _ in media]
        if has_body or any(body_location(m) == "body" or m in FORM_MEDIA for m in media_types):
            roots = {f"{ep}|{body_location(m)}|declared" for m in media_types}
            roots.update(
                f"{ep}|{body_location(m)}|type"
                for m, schema in media
                if "type" in schema and (body_location(m) == "body" or m in FORM_MEDIA)
            )
            add(
                "wrong_content_type",
                "按声明的根类型准备请求体，再指定未声明的 Content-Type",
                "按不支持的媒体类型拒绝，核对无写入",
                mediaTypes=media_types,
                elements=sorted(roots),
            )

        # 5.3 重复提交：create 类直接要求幂等或拒绝；其余 POST 写接口（/pay、/approve、/lock 这类
        #     不带 CRUD 动词的业务动作）先确认幂等语义。update/remove 这类天然可重复的不生成。
        if shape.create_like:
            add("duplicate_submit", "相同 body 连续提交两次", "幂等或拒绝重复，禁止产生两条重复记录（需库表校验）")
        elif method == "POST" and not shape.mutate_like:
            add(
                "duplicate_submit",
                "相同请求连续提交两次",
                "先确认该动作的幂等语义（幂等键 / 状态前置条件）；第二次应返回首次结果或被拒绝，不得重复生效",
                uncertain=True,
            )
    request_body = spec.get("requestBody") or {}
    required_body = required_body_elements(ep, request_body)
    if required_body:
        add(
            "body_missing",
            "省略整个必填请求体",
            "保持其他必填输入合法，按 validation 拒绝契约核对缺少正文的请求",
            omitBody=True,
            elements=required_body,
        )
    if request_body:
        _body_checks(
            add,
            ep,
            request_body,
            profile,
            is_write,
            field_checks=is_write or shape.read_post,
            legacy_unresolved=not has_body,
        )

    protected = _protected_parameters(spec, auth_of(path), public)
    for c in candidates:
        for p in spec.get("parameters", []):
            if protected.get(_param_key(p)) == c["kind"]:
                c["elements"].extend(parameter_elements(ep, p, "required"))
                if p.get("required"):
                    c["desc"] += f"（含必填 {p['in']} {p['name']} 缺失）"
    _parameter_checks(add, ep, spec.get("parameters", []), protected)

    rules.finalize("E", candidates, write=is_write, gaps=rules.spec_gaps(spec))
    rules.finalize("E", historical_candidates, write=is_write)
    rules.apply_error_contract(candidates, ERROR_CONTRACT)
    rules.link_rejection_statuses(ep, candidates, spec.get("responses") or {})

    return {
        "endpoint": ep,
        "side": role,
        "public": public,
        "single_resource": single,
        "readPost": shape.read_post,
        "authScheme": None if public else auth_of(path)["scheme"],
        "errorContract": "declared" if ERROR_CONTRACT is not None else "missing",
        "shapeSource": shape.shape_source,
        "shapeConflict": shape.conflict,
        "summary": spec.get("summary", ""),
        "existingCaseCount": cov.get("caseCount", 0),
        "covered": bool(cov.get("covered")),
        "candidateCount": len(candidates),
        "candidates": candidates,
        **({"historicalCandidates": historical_candidates} if historical_candidates else {}),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", default="", help="只处理该路径前缀，如 /v1/users")
    parser.add_argument("--covered-only", action="store_true", help="只针对已接入用例的路径")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    rules.add_output_arguments(parser)
    args = parser.parse_args()

    if ROLE_MAP_ERROR or ERROR_CONTRACT_ERROR:
        parser.error(ROLE_MAP_ERROR or ERROR_CONTRACT_ERROR)
    try:
        rules.active_profile()  # 画像声明有误时在这里报清楚，不留到逐接口派生时才抛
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
        results.append(derive_for_op(method.upper(), path, spec, cov))

    results = rules.filter_tiers(results, args.tier)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return

    total_cand = sum(r["candidateCount"] for r in results)
    print(
        f"接口 {len(results)} 个，派生 E 候选 {total_cand} 条"
        + (f"（前缀 {args.prefix}）" if args.prefix else "")
        + "\n"
    )
    for r in results:
        flag = f"已覆盖 {r['existingCaseCount']} 条" if r["covered"] else "★ 未覆盖"
        tags = "".join(t for t in [" [公开]" if r["public"] else "", " [单资源]" if r["single_resource"] else ""])
        print(f"● {r['endpoint']}  [{r['summary']}]  ({flag}){tags}")
        for c in r["candidates"]:
            expect = c.get("errorExpect")
            category = (
                f" ⟨{'/'.join(expect['categories'])}{'' if expect['contract'] == 'declared' else '，契约未声明'}⟩"
                if expect
                else ""
            )
            print(f"    - [{c['kind']}] {c['desc']} → {c['expect']}{category}")
        print()
    print(rules.tier_summary(results))
    if ERROR_CONTRACT is None and results:
        print(
            "\n未声明 error_contract：认证、参数校验等拒绝类候选只能待确认。"
            "先运行 python3 scripts/error_contract_profile.py --suggest 核对各层错误形态。"
        )


if __name__ == "__main__":
    main()
