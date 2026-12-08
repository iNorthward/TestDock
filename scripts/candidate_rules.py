#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R/F/D/E 候选生成器共用的规则：项目候选画像、接口形态判定、参数识别。

四个系列生成器只描述「该形态派生什么候选」；「这是什么形态」统一在这里判定，
避免同一接口在不同系列里被判成不同形态。

项目约定（分页参数名、分页容器字段、响应信封、POST 查询接口、归属 id 等）由所选
Pack 的 `candidate_profile` 声明。未声明时使用下方的平台默认值；默认值只是候选
启发式，不是契约。`scripts/candidate_profile.py --suggest` 可按 OAS 统计出本项目的
实际约定，供接入者核对后写入 Pack。

规则说明见 docs/guides/候选案例生成规则.md。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from openapi_contract import ELEMENT_CONSTRAINTS, resolve_schema, schema_issues, schema_type

DEFAULT_PROFILE = {
    "page_params": ["current"],
    "size_params": ["size"],
    "cursor_params": [],
    "sort_params": ["orderBy", "orderByField", "sortField", "sort", "sortOrder", "isAsc", "asc", "desc", "orderMode"],
    "page_records_fields": ["records"],
    "page_total_fields": ["total"],
    "envelope_fields": ["success", "code", "msg", "data"],
    "envelope_data_field": "data",
    "read_post_paths": [],
    "exclude_paths": [],
    "owner_id_params": [],
    "fuzzy_params": [],
    "exact_params": [],
    "active_write_path_words": [],
    "element_waivers": [],
}

_LIST_FIELDS = {
    "page_params",
    "size_params",
    "cursor_params",
    "sort_params",
    "page_records_fields",
    "page_total_fields",
    "envelope_fields",
    "read_post_paths",
    "exclude_paths",
    "owner_id_params",
    "fuzzy_params",
    "exact_params",
    "active_write_path_words",
}
_REGEX_FIELDS = {"read_post_paths", "exclude_paths"}
# 声明后必须非空：空列表会让对应候选整类消失，属于配置错误而不是「关闭」。
_NON_EMPTY_FIELDS = {"page_params", "size_params", "page_records_fields", "envelope_fields"}

# 路径分词后的形态词；按「词」匹配，不做子串匹配（/listing 不是 /list）。
LIST_WORDS = frozenset({"page", "list", "query", "search", "record", "records", "history", "select", "options"})
TREE_WORDS = frozenset({"tree"})
DETAIL_WORDS = frozenset({"detail", "info", "view", "get"})
AGGREGATE_WORDS = frozenset({"statistics", "stats", "stat", "overview", "summary", "chart", "total", "count", "amount"})
EXPORT_WORDS = frozenset({"export", "download"})
CREATE_WORDS = frozenset({"create", "save", "submit", "add", "apply", "bind", "open"})
# 天然可重复执行的 CRUD 写动词；其余 POST 写接口都要确认重复提交语义
MUTATE_WORDS = frozenset({"update", "edit", "modify", "remove", "delete", "enable", "disable"})

# 归属类资源 id 的通用名词；项目专有的归属 id 由 Pack 的 owner_id_params 追加。
OWNER_NOUNS = frozenset({"user", "account", "owner", "member", "customer", "client", "order"})

FROM_WORDS = frozenset({"from", "start", "begin", "since", "after", "min"})
TO_WORDS = frozenset({"to", "end", "until", "before", "max"})
_TIME_WORDS = frozenset(
    {
        "time",
        "date",
        "day",
        "at",
        "datetime",
        "timestamp",
        # createdFrom / updatedTo 这类以完成时态做基名的时间区间
        "created",
        "updated",
        "modified",
        "finished",
        "completed",
        "expired",
        "paid",
        "closed",
        "submitted",
        "approved",
    }
)
_EXACT_SUFFIX_WORDS = frozenset({"code", "hash", "key", "sn"})
_ENUM_WORDS = frozenset({"type", "status", "state", "category", "direction", "result", "mode", "level", "kind"})
_FUZZY_WORDS = frozenset({"keyword", "keywords", "name", "title", "remark", "mobile", "phone", "email"})
_BOOL_PREFIX_WORDS = frozenset({"is", "has", "enable", "enabled", "include"})


class CandidateProfileError(ValueError):
    """Pack 声明的 candidate_profile 不合法。"""


def words(name: str) -> list[str]:
    """把 camelCase / snake_case / kebab-case 名字拆成小写词。"""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name or ""))
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    return [token.lower() for token in re.findall(r"[A-Za-z0-9]+", spaced)]


def path_words(path: str) -> list[list[str]]:
    """逐段分词；路径模板段（{id}）返回空列表占位。"""
    out = []
    for segment in str(path or "").strip("/").split("/"):
        out.append([] if "{" in segment else words(segment))
    return out


@dataclass(frozen=True)
class CandidateProfile:
    page_params: tuple = ()
    size_params: tuple = ()
    cursor_params: tuple = ()
    sort_params: tuple = ()
    page_records_fields: tuple = ()
    page_total_fields: tuple = ()
    envelope_fields: tuple = ()
    envelope_data_field: str = "data"
    read_post_paths: tuple = ()
    exclude_paths: tuple = ()
    owner_id_params: tuple = ()
    fuzzy_params: tuple = ()
    exact_params: tuple = ()
    active_write_path_words: tuple = ()
    element_waivers: tuple = ()
    declared: frozenset = field(default_factory=frozenset)

    @property
    def pagination_params(self) -> frozenset:
        return frozenset(self.page_params) | frozenset(self.size_params) | frozenset(self.cursor_params)

    def is_read_post(self, path: str) -> bool:
        return any(re.search(pattern, path) for pattern in self.read_post_paths)

    def is_excluded(self, path: str) -> bool:
        return any(re.search(pattern, path) for pattern in self.exclude_paths)

    def to_dict(self) -> dict:
        out = {}
        for key in DEFAULT_PROFILE:
            value = getattr(self, key)
            out[key] = list(value) if isinstance(value, tuple) else value
        out["declared"] = sorted(self.declared)
        return out


def waiver_pattern(element):
    # Exact IDs may contain regex syntax such as |, {id} and [].
    parts = element.split("|")
    if (
        len(parts) == 3
        and re.fullmatch(r"[A-Z]+ /\S*", parts[0])
        and re.fullmatch(r"(?:operation|(?:body|form|query|path|header|cookie|response)(?:\.[\w.\[\]-]+)?)", parts[1])
        and parts[2] in (*ELEMENT_CONSTRAINTS, "required", "declared", "success", "security")
    ):
        return re.compile(re.escape(element))
    return re.compile(element)


def _element_waivers(value):
    if not isinstance(value, list):
        raise CandidateProfileError("candidate_profile.element_waivers 必须是数组")
    for index, item in enumerate(value):
        label = f"candidate_profile.element_waivers[{index}]"
        if not isinstance(item, dict) or set(item) - {"element", "reason"}:
            raise CandidateProfileError(f"{label} 只接受 element 和 reason")
        for key in ("element", "reason"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise CandidateProfileError(f"{label}.{key} 必须是非空字符串")
        try:
            waiver_pattern(item["element"])
        except re.error as exc:
            raise CandidateProfileError(f"{label}.element 正则无效: {exc}") from exc
    return list(value)


def build_profile(declarations=None) -> CandidateProfile:
    """合并所选 Pack 的 candidate_profile 声明；后声明的 Pack 覆盖同名字段。"""
    values = {key: (list(value) if isinstance(value, list) else value) for key, value in DEFAULT_PROFILE.items()}
    declared = set()
    for declaration in declarations or []:
        if declaration is None:
            continue
        if not isinstance(declaration, dict):
            raise CandidateProfileError("candidate_profile 必须是对象")
        for key, value in declaration.items():
            if key not in DEFAULT_PROFILE:
                raise CandidateProfileError(f"candidate_profile 含未知字段 {key}；可用字段：{sorted(DEFAULT_PROFILE)}")
            if key == "element_waivers":
                values[key] = _element_waivers(value)
            elif key in _LIST_FIELDS:
                if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                    raise CandidateProfileError(f"candidate_profile.{key} 必须是非空字符串数组")
                if key in _NON_EMPTY_FIELDS and not value:
                    raise CandidateProfileError(f"candidate_profile.{key} 声明后不能为空")
                if len(set(value)) != len(value):
                    raise CandidateProfileError(f"candidate_profile.{key} 含重复项")
                if key in _REGEX_FIELDS:
                    for pattern in value:
                        try:
                            re.compile(pattern)
                        except re.error as exc:
                            raise CandidateProfileError(
                                f"candidate_profile.{key} 含无效正则 {pattern!r}: {exc}"
                            ) from exc
                values[key] = list(value)
            else:
                if not isinstance(value, str) or not value.strip():
                    raise CandidateProfileError(f"candidate_profile.{key} 必须是非空字符串")
                values[key] = value
            declared.add(key)
    if values["envelope_data_field"] not in values["envelope_fields"]:
        raise CandidateProfileError("candidate_profile.envelope_data_field 必须出现在 envelope_fields 中")
    for left, right in (
        ("page_params", "size_params"),
        ("page_params", "cursor_params"),
        ("size_params", "cursor_params"),
    ):
        if set(values[left]) & set(values[right]):
            raise CandidateProfileError(f"candidate_profile.{left} 与 {right} 不能重叠")
    return CandidateProfile(
        **{key: (tuple(value) if isinstance(value, list) else value) for key, value in values.items()},
        declared=frozenset(declared),
    )


def load_profile(selected_packs) -> CandidateProfile:
    return build_profile([pack.get("candidate_profile") for pack in selected_packs or [] if isinstance(pack, dict)])


_ACTIVE: CandidateProfile | None = None


def active_profile() -> CandidateProfile:
    """所选 Pack 的候选画像；首次使用时装载，测试可用 use_profile 覆盖。"""
    global _ACTIVE
    if _ACTIVE is None:
        from project_inputs import init_project_pack

        _ACTIVE = load_profile(init_project_pack())
    return _ACTIVE


def use_profile(profile: CandidateProfile | None) -> None:
    global _ACTIVE
    _ACTIVE = profile


def candidate_key(endpoint: str, kind: str, param: str | None = None) -> str:
    """候选唯一键 endpoint|kind|param；案例用 covers 引用它，评分卡据此统计。"""
    key = f"{endpoint}|{kind}"
    if param:
        key += f"|{param}"
    return key


def enum_from_schema(schema: dict) -> list:
    return schema.get("enum", []) if isinstance(schema, dict) and isinstance(schema.get("enum"), list) else []


def enum_from_desc(desc: str) -> list[str]:
    """从描述里粗略抓枚举取值（仅作提示，不是契约）。

    认两种写法：数字编码「0-禁用，1-启用」「0:关 1:开」；大写名字清单「PENDING、PAID」
    「DEPOSIT或WITHDRAW」。名字清单至少两项才算，避免把单个缩写当成枚举。
    """
    text = desc or ""
    numbers = sorted(set(re.findall(r"(?<![0-9A-Za-z.])(-?\d+)\s*[-:：=]", text)), key=lambda v: (len(v), v))
    if numbers:
        return numbers
    names = list(dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*(?![A-Za-z0-9_])", text)))
    names = [name for name in names if len(name) > 1]
    if len(names) >= 2 and re.search(r"[A-Z0-9_]\s*(?:、|,|，|/|\||或|or)\s*[A-Z]", text):
        return names
    return []


def schema_kind(schema: dict) -> str | None:
    declared = (schema or {}).get("type")
    if isinstance(declared, list):
        non_null = [item for item in declared if item != "null"]
        return non_null[0] if len(non_null) == 1 else None
    return declared


def is_enum_name(name: str) -> bool:
    return bool(set(words(name)) & _ENUM_WORDS)


def is_bool_param(name: str, schema: dict) -> bool:
    if schema_kind(schema) == "boolean":
        return True
    tokens = words(name)
    # isXxx / hasXxx 前缀：类型未声明、字符串或 0/1 整型时当作开关提示
    return len(tokens) > 1 and tokens[0] in _BOOL_PREFIX_WORDS and schema_kind(schema) in (None, "string", "integer")


def is_id_param(name: str) -> bool:
    tokens = words(name)
    return bool(tokens) and tokens[-1] in ("id", "ids", "no", "uid")


def is_owner_id_param(name: str, profile: CandidateProfile) -> bool:
    """可用于水平越权候选的归属类资源 id。"""
    if name in profile.owner_id_params:
        return True
    tokens = words(name)
    if tokens == ["id"]:
        return True
    return len(tokens) >= 2 and tokens[-1] == "id" and bool(set(tokens[:-1]) & OWNER_NOUNS)


def is_fuzzy_param(name: str, profile: CandidateProfile) -> bool:
    if name in profile.fuzzy_params:
        return True
    if name in profile.exact_params or is_id_param(name):
        return False
    return bool(set(words(name)) & _FUZZY_WORDS)


def is_exact_param(name: str, profile: CandidateProfile) -> bool:
    if name in profile.exact_params:
        return True
    if name in profile.fuzzy_params:
        return False
    tokens = words(name)
    return is_id_param(name) or is_enum_name(name) or (len(tokens) > 1 and tokens[-1] in _EXACT_SUFFIX_WORDS)


def is_sort_param(name: str, profile: CandidateProfile) -> bool:
    return name.lower() in {item.lower() for item in profile.sort_params}


def _is_time_like(name: str, schema: dict) -> bool:
    if (schema or {}).get("format") in ("date", "date-time", "time"):
        return True
    return bool(set(words(name)) & _TIME_WORDS)


def range_pairs(params: list[dict]) -> list[dict]:
    """识别成对的区间参数 → [{"from","to","base","kind"}]，kind ∈ time / number。

    支持 startDate/endDate、beginTime/endTime、createTimeFrom/createTimeTo、
    fromDate/toDate、minAmount/maxAmount、amountMin/amountMax 等前后缀写法；
    同一接口多组区间各自成对，互不覆盖。只有一侧的参数不成对，按普通参数处理。
    """
    sides: dict[str, dict] = {}
    order: list[str] = []
    for param in params:
        name = param["name"]
        tokens = words(name)
        if len(tokens) < 2:
            continue
        schema = param.get("schema") or {}
        for index in (0, len(tokens) - 1):
            token = tokens[index]
            side = "from" if token in FROM_WORDS else "to" if token in TO_WORDS else None
            if not side:
                continue
            rest = tokens[:index] + tokens[index + 1 :]
            if rest[-1] in ("id", "ids", "no", "uid"):
                break  # fromUserId / toUserId 是两个资源 id，不是区间
            base = "".join(rest)
            entry = sides.setdefault(base, {})
            if base not in order:
                order.append(base)
            entry.setdefault(side, (name, schema))
            break
    pairs = []
    for base in order:
        entry = sides[base]
        if "from" not in entry or "to" not in entry:
            continue
        (from_name, from_schema), (to_name, to_schema) = entry["from"], entry["to"]
        numeric = schema_kind(from_schema) in ("integer", "number") and schema_kind(to_schema) in ("integer", "number")
        time_like = _is_time_like(from_name, from_schema) or _is_time_like(to_name, to_schema)
        if time_like:
            kind = "time"
        elif numeric:
            kind = "number"
        else:
            continue
        pairs.append({"from": from_name, "to": to_name, "base": base, "kind": kind})
    return pairs


FILE_MEDIA_TYPES = {
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/csv",
}


def wire_policy(schema: dict) -> str | None:
    """该字段的 JSON 线型是否需要 Pack 的线型策略确认；只看 OAS 的 type/format，不看字段名。

    int64 在不少序列化配置下会以字符串返回，或随数值大小在数字与字符串之间切换；
    小数可能以字符串或数字返回；时间可能是格式化字符串或时间戳。OAS 类型不等于线上表示。
    """
    kind, fmt = schema_type(schema), schema.get("format")
    if kind == "integer" and fmt == "int64":
        return "int64：确认以数字还是字符串返回"
    if kind == "number":
        return "小数：确认以数字还是字符串返回，以及小数位与尾零"
    if fmt in ("date", "date-time", "time"):
        return "时间：确认格式与时区"
    return None


def field_info(name, fs, required):
    return {
        "name": name,
        "type": schema_type(fs) or ("array" if fs.get("items") else "object" if fs.get("properties") else None),
        "nullable": fs.get("nullable", False) or (isinstance(fs.get("type"), list) and "null" in fs["type"]),
        "schema": fs,
        "enum": fs.get("enum") if isinstance(fs.get("enum"), list) else None,
        "format": fs.get("format"),
        "required": required,
        "wirePolicy": wire_policy(fs),
    }


def fields_of(schema: dict) -> list[dict]:
    """展开一个对象 schema 的字段清单：[{name,type,enum,format,required}]。

    required 取自 schema 声明的 required 集——只有它们才应断言「必须存在」；
    其余字段可空/可省略（部分实现会省略 null），只能断言「出现即类型正确」。
    """
    schema = resolve_schema(schema)
    required = set(schema.get("required") or [])
    out = []
    for name, fs in (schema.get("properties") or {}).items():
        fs = resolve_schema(fs) if isinstance(fs, dict) else {}
        out.append(field_info(name, fs, name in required))
    return out


def walk_response(spec: dict, profile: CandidateProfile | None = None) -> dict | None:
    """解析成功响应，区分标准信封、原始值、文件和 OAS 未知结构。"""
    responses = spec.get("responses") or {}
    successful = {
        str(status): response
        for status, response in responses.items()
        if str(status).startswith("2") and isinstance(response, dict)
    }
    if not successful:
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": [],
            "enveloped": False,
            "reason": "缺少可用成功响应，需确认状态与响应契约",
        }
    statuses = sorted(successful)
    bodies = [response.get("content") for response in successful.values()]
    if len(successful) != 1 and any(body != bodies[0] for body in bodies[1:]):
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": [],
            "enveloped": False,
            "successStatuses": statuses,
            "reason": f"成功响应 {'/'.join(statuses)} 的响应体不同，需分别确认状态和响应形状",
        }
    # 多个成功状态（如 200/202）声明同一响应体时按一个形状处理，状态码集合随结果带出
    status, response = statuses[0], successful[statuses[0]]
    if len(successful) != 1:
        result = walk_response({"responses": {status: response}}, profile)
        if result is not None:
            result["successStatuses"] = statuses
        return result
    response_issues = schema_issues(response)
    if response_issues:
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": [],
            "enveloped": False,
            "reason": "; ".join(dict.fromkeys(response_issues)),
        }
    if status == "204" and not response.get("content"):
        return {"kind": "no_content", "fields": [], "mediaTypes": [], "enveloped": False}
    r = response.get("content", {})
    if not isinstance(r, dict) or not r:
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": [],
            "enveloped": False,
            "reason": "成功响应缺少 content/schema，需确认响应体",
        }
    media_types = [str(media_type).split(";", 1)[0].strip().lower() for media_type in r]
    media_entries = [
        (media_type, value) for media_type, value in zip(media_types, r.values()) if isinstance(value, dict)
    ]
    if len(media_entries) != 1 or len(media_entries) != len(r):
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": media_types,
            "enveloped": False,
            "reason": "多个或无效的响应媒体类型，需确认实际响应表示",
        }

    media_type, media = media_entries[0]
    raw_schema = media.get("schema", {})
    if not isinstance(raw_schema, dict):
        raw_schema = {}
    schema = resolve_schema(raw_schema)

    issues = schema_issues(schema)
    if issues:
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": media_types,
            "enveloped": False,
            "reason": "; ".join(dict.fromkeys(issues)),
        }

    file_media_types = [media_type for media_type in media_types if media_type in FILE_MEDIA_TYPES]
    is_binary_schema = schema.get("type") == "string" and schema.get("format") == "binary"
    if file_media_types or is_binary_schema:
        return {
            "kind": "file",
            "mediaTypes": media_types,
            "schema": schema,
            "enveloped": False,
            "fields": [],
        }

    wrapper = resolve_schema(schema)
    props = wrapper.get("properties") or {}
    profile = profile or active_profile()
    data_field = profile.envelope_data_field
    envelope_markers = set(profile.envelope_fields)
    if data_field in props and not envelope_markers.issubset(props):
        missing = sorted(envelope_markers - set(props))
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": media_types,
            "enveloped": False,
            "reason": f"schema 含 {data_field} 但未声明完整 {'/'.join(profile.envelope_fields)} 信封"
            f"（缺 {'/'.join(missing)}）；若项目信封不同，在 Pack 的 candidate_profile.envelope_fields 声明",
        }
    if data_field not in props:
        top_type = schema_type(wrapper)
        if top_type == "union":
            return {"kind": "raw_union", "schema": wrapper, "fields": [], "mediaTypes": media_types, "enveloped": False}
        if top_type in ("boolean", "string", "integer", "number", "null"):
            return {
                "kind": "raw_scalar",
                "scalarType": top_type,
                "schema": wrapper,
                "mediaTypes": media_types,
                "enveloped": False,
                "fields": [],
            }
        if top_type == "array":
            item_schema = wrapper.get("items") or {}
            return {
                "kind": "raw_array",
                "fields": fields_of(item_schema),
                "itemType": schema_type(resolve_schema(item_schema)),
                "itemSchema": resolve_schema(item_schema),
                "mediaTypes": media_types,
                "enveloped": False,
            }
        if top_type == "object" and props:
            return {
                "kind": "raw_object",
                "fields": fields_of(wrapper),
                "mediaTypes": media_types,
                "enveloped": False,
            }
        return {
            "kind": "unresolved",
            "fields": [],
            "mediaTypes": media_types,
            "enveloped": False,
        }

    data = resolve_schema(props[data_field])
    # 分页：data 有 Pack 声明的记录数组字段（默认 records）
    dprops = data.get("properties") or {}
    records_field = next((name for name in profile.page_records_fields if name in dprops), None)
    if records_field:
        records = resolve_schema(dprops[records_field] or {})
        if schema_type(records) != "array":
            return {
                "kind": "unresolved",
                "fields": [],
                "mediaTypes": media_types,
                "enveloped": False,
                "reason": f"{records_field} 未声明 array，不推断分页结构",
            }
        row = records.get("items", {})
        return {
            "kind": "page",
            "recordsField": records_field,
            "totalField": next((name for name in profile.page_total_fields if name in dprops), None),
            "fields": fields_of(row),
            "pageFields": fields_of(data),
            "mediaTypes": media_types,
            "enveloped": True,
            "envelopeFields": fields_of(wrapper),
        }
    # 数组：data 本身是数组
    if schema_type(data) == "array":
        item = props[data_field].get("items") or data.get("items") or {}
        return {
            "kind": "array",
            "fields": fields_of(item),
            "itemType": resolve_schema(item).get("type"),
            "itemSchema": resolve_schema(item),
            "mediaTypes": media_types,
            "enveloped": True,
            "envelopeFields": fields_of(wrapper),
        }
    if schema_type(data) == "union":
        return {
            "kind": "union",
            "dataSchema": data,
            "fields": [],
            "mediaTypes": media_types,
            "enveloped": True,
            "envelopeFields": fields_of(wrapper),
        }
    # 标量
    if schema_type(data) in ("boolean", "string", "integer", "number", "null"):
        return {
            "kind": "scalar",
            "scalarType": schema_type(data),
            "dataSchema": data,
            "mediaTypes": media_types,
            "enveloped": True,
            "envelopeFields": fields_of(wrapper),
        }
    # 对象 VO（详情）
    if dprops:
        return {
            "kind": "object",
            "fields": fields_of(data),
            "mediaTypes": media_types,
            "enveloped": True,
            "envelopeFields": fields_of(wrapper),
        }
    return {
        "kind": "envelope_only",
        "fields": [],
        "mediaTypes": media_types,
        "enveloped": True,
        "envelopeFields": fields_of(wrapper),
    }


def body_schema(spec: dict) -> dict:
    content = (spec.get("requestBody") or {}).get("content") or {}
    media = content.get("application/json") if isinstance(content, dict) else None
    schema = (media or {}).get("schema") if isinstance(media, dict) else None
    return schema if isinstance(schema, dict) else {}


def body_filter_params(spec: dict) -> list[dict]:
    """把 POST 查询接口的 JSON body 顶层字段展开成与 query 参数同形的条目（in=body）。"""
    schema = body_schema(spec)
    if not schema or schema_issues(schema):
        return []
    required = set(schema.get("required") or [])
    out = []
    for name, child in (schema.get("properties") or {}).items():
        child = child if isinstance(child, dict) else {}
        out.append(
            {
                "name": name,
                "in": "body",
                "required": name in required,
                "schema": child,
                "description": child.get("description", ""),
            }
        )
    return out


@dataclass(frozen=True)
class EndpointShape:
    method: str
    path: str
    read: bool
    read_post: bool
    excluded: bool
    filters: tuple
    path_params: tuple
    page_param: str | None
    size_param: str | None
    cursor_param: str | None
    list_like: bool
    tree: bool
    detail: bool
    aggregate: bool
    export: bool
    create_like: bool
    mutate_like: bool
    response_kind: str | None
    has_total: bool | None
    shape_source: str
    conflict: str | None

    @property
    def paginated(self) -> bool:
        """页码或游标分页。只有条数上限参数（单独的 size / limit）不算分页。"""
        return bool(self.page_param or self.cursor_param)

    @property
    def business_filters(self) -> list[dict]:
        skip = {self.page_param, self.size_param, self.cursor_param}
        return [param for param in self.filters if param["name"] not in skip]

    def location(self, name: str | None) -> str:
        """参数实际所在位置（query / body / path）；筛选在 body、分页在 query 的接口两者不同。"""
        for param in self.filters + self.path_params:
            if param["name"] == name:
                return param.get("in", "query")
        return "body" if self.read_post else "query"

    @property
    def filter_location(self) -> str:
        locations = {param.get("in", "query") for param in self.business_filters}
        if len(locations) == 1:
            return locations.pop()
        return "mixed" if locations else ("body" if self.read_post else "query")


_COLLECTION_RESPONSES = frozenset({"page", "array", "raw_array"})
_SINGLE_RESPONSES = frozenset({"object", "raw_object"})


def classify(method: str, path: str, spec: dict, profile: CandidateProfile | None = None) -> EndpointShape:
    """判定接口形态；四个系列生成器都以这里的结论为准。

    证据优先级：分页参数 > 成功响应 schema > 路径末段的形态词。响应 schema 说明是单对象而
    路径词像列表（如 GET /orders/query 返回一条）时以响应为准，并在 conflict 里说明。
    """
    profile = profile or active_profile()
    method = method.upper()
    params = [param for param in (spec.get("parameters") or []) if isinstance(param, dict)]
    query = [param for param in params if param.get("in") == "query"]
    path_params = [param for param in params if param.get("in") == "path"]
    read_post = method == "POST" and profile.is_read_post(path)
    read = method == "GET" or read_post
    filters = list(query) + (body_filter_params(spec) if read_post else [])

    names = [param["name"] for param in filters]
    page_param = next((name for name in names if name in profile.page_params), None)
    size_param = next((name for name in names if name in profile.size_params), None)
    cursor_param = next((name for name in names if name in profile.cursor_params), None)
    # 单独的条数参数（K 线 size、最近 N 条 limit）不是分页；要有页码或游标才算
    paginated = bool(page_param or cursor_param)

    segments = path_words(path)
    all_words = {token for segment in segments for token in segment}
    literal = [segment for segment in segments if segment]
    last_words = set(literal[-1]) if literal else set()
    last_is_template = bool(segments) and not segments[-1] and path.rstrip("/").endswith("}")
    has_template = "{" in path

    response = walk_response(spec, profile) if read and spec.get("responses") else None
    response_kind = response["kind"] if response and response["kind"] != "unresolved" else None
    if response_kind == "page":
        has_total = bool(response.get("totalField"))
    elif response_kind in ("array", "raw_array"):
        has_total = False  # 直接返回数组，没有总数可对账
    else:
        has_total = None

    aggregate = bool(all_words & AGGREGATE_WORDS)
    export = bool(all_words & EXPORT_WORDS) or response_kind == "file"
    tree = bool(last_words & TREE_WORDS)
    list_word = bool(last_words & LIST_WORDS)
    detail_word = bool(last_words & DETAIL_WORDS)
    collection_word = list_word or tree or aggregate or export

    conflict = None
    if paginated:
        list_like, detail, source = True, False, "params"
        if response_kind in _SINGLE_RESPONSES and not aggregate:
            conflict = "带分页参数但成功响应是单对象，确认分页容器字段是否已在 candidate_profile 声明"
    elif response_kind in _COLLECTION_RESPONSES:
        list_like, detail, source = True, False, "response"
        if last_is_template:
            conflict = "路径末段是资源 id 但成功响应是集合，按集合处理"
    elif response_kind in _SINGLE_RESPONSES and not aggregate and not export and not tree:
        list_like, detail, source = False, True, "response"
        if list_word:
            conflict = "路径词像列表但成功响应是单对象，按单资源处理"
    else:
        source = "path"
        list_like = list_word
        # 末段是路径模板（/items/{id}）才是单资源；/users/{id}/orders、/getList 按集合处理
        detail = last_is_template or ((detail_word or has_template) and not collection_word)

    return EndpointShape(
        method=method,
        path=path,
        read=read,
        read_post=read_post,
        excluded=profile.is_excluded(path),
        filters=tuple(filters),
        path_params=tuple(path_params),
        page_param=page_param,
        size_param=size_param,
        cursor_param=cursor_param,
        list_like=list_like,
        tree=tree,
        detail=detail,
        aggregate=aggregate,
        export=export,
        create_like=bool(last_words & CREATE_WORDS),
        mutate_like=bool(last_words & MUTATE_WORDS),
        response_kind=response_kind,
        has_total=has_total,
        shape_source=source,
        conflict=conflict,
    )


# ---- 落地信息：候选除了「测什么」，还要说明「能不能直接写、怎么取样本、什么时候算未完成」 ----
TIERS = ("mechanical", "confirm", "hint")
TIER_LABELS = {"mechanical": "可直接落地", "confirm": "需业务确认", "hint": "仅提示"}

_NO_ROWS = "基线无数据或样本字段为空时返回 incomplete，不判通过也不判失败"
_NEED_DB = "未配置只读数据库连接，或表与口径尚未确认时返回 incomplete"
_NEED_IDENTITY = "缺少所需的第二身份 / 他端身份时返回 incomplete"
_NEED_PAGES = "数据不足两页时返回 incomplete"

# kind -> (tier, sample, incompleteWhen)
#   sample: none 不需要样本；baseline 先调无筛选基线取首条；db 从库取样本；identity 需要额外身份
KIND_META = {
    # R
    "contract_base": ("mechanical", "none", None),
    "page_envelope": ("mechanical", "none", None),
    "field_contract": ("mechanical", "baseline", _NO_ROWS),
    "nested_field_contract": (
        "mechanical",
        "baseline",
        "记录或数组为空、上级字段缺失或所需线型未确认，未观察到的检查返回 incomplete",
    ),
    "array_contract": ("mechanical", "baseline", _NO_ROWS),
    "enum_field_contract": ("mechanical", "baseline", _NO_ROWS),
    "data_type": ("mechanical", "none", None),
    "data_union_contract": ("mechanical", "none", None),
    "raw_response_union": ("mechanical", "none", None),
    "raw_response_type": ("mechanical", "none", None),
    "raw_response_array": ("mechanical", "baseline", _NO_ROWS),
    "raw_response_object": ("mechanical", "none", None),
    "file_response_contract": ("mechanical", "none", None),
    "no_content_response": ("mechanical", "none", None),
    "response_schema_unresolved": ("hint", "none", None),
    # F
    "baseline_no_filter": ("mechanical", "none", None),
    "exact_match": ("confirm", "baseline", _NO_ROWS),
    "fuzzy_match_positive": ("confirm", "baseline", _NO_ROWS),
    "fuzzy_match_negative": ("mechanical", "none", None),
    "enum_each_value": ("mechanical", "none", None),
    "bool_toggle": ("confirm", "none", None),
    "sort_order": ("confirm", "baseline", _NEED_PAGES),
    "time_window": ("confirm", "baseline", _NO_ROWS),
    "time_from_only": ("confirm", "baseline", _NO_ROWS),
    "time_to_only": ("confirm", "baseline", _NO_ROWS),
    "time_future_empty": ("mechanical", "none", None),
    "number_range": ("confirm", "baseline", _NO_ROWS),
    "number_range_empty": ("confirm", "none", None),
    "page_size_small": ("mechanical", "none", None),
    "page_dedup": ("mechanical", "none", _NEED_PAGES),
    "cursor_advance": ("mechanical", "none", _NEED_PAGES),
    "combo_filter": ("confirm", "baseline", _NO_ROWS),
    "filter_unclassified": ("hint", "none", None),
    "multi_value_match": ("confirm", "baseline", "取不到两个不同的样本值或不能完整核对并集时返回 incomplete"),
    # E
    "public_no_auth": ("mechanical", "none", None),
    "no_token": ("mechanical", "none", None),
    "bad_token": ("mechanical", "none", None),
    "bad_tenant": ("confirm", "identity", _NEED_IDENTITY),
    "cross_side": ("confirm", "identity", _NEED_IDENTITY),
    "cross_user": ("confirm", "identity", _NEED_IDENTITY),
    "sign_missing": ("mechanical", "none", None),
    "sign_invalid": ("mechanical", "none", None),
    "sign_body_tamper": ("mechanical", "none", None),
    "sign_expired": ("mechanical", "none", None),
    "sign_replay": ("mechanical", "none", None),
    "auth_scheme_unverified": ("hint", "none", None),
    "page_abuse": ("mechanical", "none", None),
    "page_size_abuse": ("mechanical", "none", None),
    "cursor_abuse": ("mechanical", "none", None),
    "resource_not_found": ("mechanical", "none", None),
    "missing_required": ("mechanical", "none", None),
    "invalid_enum": ("mechanical", "none", None),
    "invalid_type": ("mechanical", "none", None),
    "number_boundary": ("mechanical", "none", None),
    "injection": ("mechanical", "none", None),
    "invalid_time_range": ("mechanical", "none", None),
    "invalid_number_range": ("mechanical", "none", None),
    "method_not_allowed": ("confirm", "none", None),
    "wrong_content_type": ("mechanical", "none", None),
    "body_missing_required": ("mechanical", "none", None),
    "body_missing": ("mechanical", "none", "缺少可核对的 validation 拒绝契约或无法省略整个正文时返回 incomplete"),
    "body_enum_violation": ("mechanical", "none", None),
    "body_type_violation": ("mechanical", "none", None),
    "body_number_boundary": ("mechanical", "none", None),
    "body_maxlength": ("mechanical", "none", None),
    "body_minlength": ("mechanical", "none", None),
    "body_pattern_violation": ("mechanical", "none", None),
    "body_array_size": ("mechanical", "none", "缺少可核对的数组长度边界或拒绝契约时返回 incomplete"),
    "body_array_unique": ("mechanical", "none", "取不到合法数组项、无法单独违反唯一性或缺少拒绝契约时返回 incomplete"),
    "body_null_required": ("mechanical", "none", "缺少不可空约束或拒绝契约时返回 incomplete"),
    "body_format_violation": ("mechanical", "none", "格式或拒绝契约未确认时返回 incomplete"),
    "body_injection": ("confirm", "none", "缺少可独立核对的拒绝或原样写回契约时返回 incomplete"),
    "param_maxlength": ("mechanical", "none", "缺少长度或拒绝契约时返回 incomplete"),
    "param_minlength": ("mechanical", "none", "缺少长度或拒绝契约时返回 incomplete"),
    "param_pattern_violation": ("mechanical", "none", "缺少模式或拒绝契约时返回 incomplete"),
    "param_format_violation": ("mechanical", "none", "缺少格式或拒绝契约时返回 incomplete"),
    "duplicate_submit": ("confirm", "none", None),
    "request_schema_unresolved": ("hint", "none", None),
    # D
    "total_reconcile": ("confirm", "db", _NEED_DB),
    "sample_in_records": ("confirm", "db", _NEED_DB),
    "enum_group_reconcile": ("confirm", "db", _NEED_DB),
    "time_window_reconcile": ("confirm", "db", _NEED_DB),
    "record_fields_reconcile": ("confirm", "db", _NEED_DB),
    "aggregate_reconcile": ("confirm", "db", _NEED_DB),
    # LIVE
    "write_success": ("confirm", "none", "缺少必填输入示例、可用测试资源或成功契约时返回 incomplete"),
    "write_response_contract": (
        "mechanical",
        "none",
        "写请求未成功或缺少响应 schema、行样本、线型依据时返回 incomplete",
    ),
    "write_read_back": ("confirm", "baseline", "对应读接口、资源标识或一致性窗口未确认时返回 incomplete"),
    "delete_then_not_found": ("confirm", "baseline", "缺少可删除的测试资源或无法确认不存在的口径时返回 incomplete"),
    "write_persisted_db": ("confirm", "db", _NEED_DB),
}

# ---- 线型画像（Pack 的 wire_profile）：R 系列逐字段线型候选 ----
# 已声明字段机械断言；需要确认却未声明的字段只列缺口。规则见 scripts/wire_type_profile.py。
KIND_META.update(
    {
        "wire_field_contract": (
            "mechanical",
            "baseline",
            "画像缺失、规则未注册或冲突、数组为空导致字段未出现时返回 incomplete",
        ),
        "wire_profile_gap": ("confirm", "none", None),
    }
)

# A business assertion may lack an OAS element. Explicit status declarations can still link these candidates.
ELEMENTLESS_REASONS = {
    "cross_side": "跨角色权限矩阵由 Pack 确认，接口可能没有声明相应拒绝状态。",
    "method_not_allowed": "未提供的方法没有 operation，要素关联取决于是否显式声明 405。",
    "duplicate_submit": "重复写入与幂等业务语义独立于 OAS，接口可能没有声明冲突状态。",
    "total_reconcile": "库内计数与接口统计口径需要独立的表和筛选映射。",
    "sample_in_records": "库内样本与响应记录间的同一资源关系由项目确定。",
    "record_fields_reconcile": "响应值与数据库列的等价关系由项目映射确定。",
    "aggregate_reconcile": "数据库聚合公式与统计范围由业务口径确定。",
    "write_read_back": "写入与读回同一资源属于跨接口关系，需独立确认。",
    "delete_then_not_found": "另一个读接口在删除后的可见性取决于资源及删除语义。",
    "write_persisted_db": "持久化效果需要表、列、资源标识和一致性窗口。",
}

# 请求不会到达写处理逻辑的候选；写接口上的其余候选都可能真的写入
_NEVER_WRITES = frozenset({"method_not_allowed"})
WRITE_RISK = "拒绝类写请求默认按 live 逐例放行；只有拿到「未落库」证据（库表或查询接口复核）才可改标 safe"


# ---- 快照来源：不是从运行中的服务导出的快照，必填与枚举只能当提示 ----
CONTRACT_SOURCE_KEY = "x-platform-contract-source"
LOW_CONFIDENCE_NOTE = "快照来源低可信（{origin}）：{basis}取自源码或文档的声明，按实际接口确认后再断言"
_REQUIRED_KINDS = frozenset({"missing_required", "body_missing_required", "body_missing", "body_null_required"})
# 声明边界（长度、数值范围、格式）也只是源码 / 文档里的声明
_CONSTRAINT_KINDS = frozenset(
    {
        "number_boundary",
        "body_number_boundary",
        "body_maxlength",
        "body_minlength",
        "body_pattern_violation",
        "body_array_size",
        "body_array_unique",
        "body_format_violation",
        "body_null_required",
        "param_maxlength",
        "param_minlength",
        "param_pattern_violation",
        "param_format_violation",
    }
)
_ENUM_KINDS = frozenset(
    {"enum_each_value", "enum_field_contract", "invalid_enum", "body_enum_violation", "enum_group_reconcile"}
)
_LOW_CONFIDENCE_ORIGIN: str | None = None


def contract_source(document) -> dict | None:
    """快照根节点的来源标记；没有标记（正常导出的 OAS）返回 None。"""
    source = document.get(CONTRACT_SOURCE_KEY) if isinstance(document, dict) else None
    return source if isinstance(source, dict) else None


def use_contract_source(document) -> None:
    """登记当前快照的来源；confidence=low 时 finalize 把依赖 required / enum 的候选标为 uncertain。"""
    global _LOW_CONFIDENCE_ORIGIN
    source = contract_source(document) or {}
    low = source.get("confidence") == "low"
    _LOW_CONFIDENCE_ORIGIN = str(source.get("origin") or "unknown") if low else None


def declared_constraint_basis(candidate: dict) -> list[str]:
    """该候选的预期依赖快照声明的哪些约束：required（必填 / 必返）、enum（枚举取值）、constraint（边界与格式）。"""
    kind, basis = candidate.get("kind"), []
    if kind == "write_response_contract":
        return list(dict.fromkeys(b for clause in candidate["contracts"] for b in declared_constraint_basis(clause)))
    fields = [item for item in candidate.get("fields") or [] if isinstance(item, dict)]
    if kind in _REQUIRED_KINDS or candidate.get("requiredParams") or any(item.get("required") for item in fields):
        basis.append("required")
    if kind in _ENUM_KINDS or candidate.get("enum") or any(item.get("enum") for item in fields):
        basis.append("enum")
    if kind in _CONSTRAINT_KINDS or (
        kind == "nested_field_contract"
        and any(set(f["checks"]) - {"type", "required", "nullable", "enum"} for f in fields)
    ):
        basis.append("constraint")
    return basis


# ---- 快照里标出的缺口：入参或响应没能完整解析，按快照生成的候选可能缺项或方向错 ----
UNRESOLVED_INPUTS_KEY = "x-platform-unresolved-inputs"
PARTIAL_KEY = "x-platform-partial"


def spec_gaps(spec: dict) -> list[str]:
    """该接口在快照里被标出的缺口（未解析的入参、只解析了一部分的 schema），去重后返回。"""
    notes: list[str] = []
    declared = spec.get(UNRESOLVED_INPUTS_KEY) if isinstance(spec, dict) else None
    if isinstance(declared, list):
        notes.extend(str(item) for item in declared)
    elif declared:
        notes.append(str(declared))

    def walk(value):
        if isinstance(value, dict):
            if value.get(PARTIAL_KEY):
                notes.append(str(value[PARTIAL_KEY]))
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    for part in ("parameters", "requestBody", "responses"):
        walk(spec.get(part) if isinstance(spec, dict) else None)
    return list(dict.fromkeys(notes))


def finalize(series: str, candidates: list[dict], *, write: bool = False, gaps=None) -> list[dict]:
    """给候选补上落地信息：series / tier / mode / sample / incompleteWhen。

    tier 以 KIND_META 为准；R、E 的候选若已标 uncertain（预期依赖 Pack/Adapter 确认），
    至少降到 confirm。写接口上会到达写逻辑的候选一律 mode=live 并带 writeRisk。
    快照来源低可信时，依赖 required / enum / 声明边界的候选一律标 uncertain 并至少降到 confirm。
    gaps 是该接口在快照里被标出的缺口（spec_gaps）；有缺口时该接口的全部候选都降到 confirm：
    缺的可能正是分页、必填或请求体字段，按残缺契约生成的「可直接落地」候选并不可靠。
    """
    gap_note = "快照缺口：" + "；".join(gaps) if gaps else None
    for candidate in candidates:
        tier, sample, incomplete_when = KIND_META.get(candidate["kind"], ("confirm", "none", None))
        basis = declared_constraint_basis(candidate) if _LOW_CONFIDENCE_ORIGIN else []
        if basis:
            labels = "、".join({"required": "必填", "enum": "枚举", "constraint": "边界与格式"}[item] for item in basis)
            note = LOW_CONFIDENCE_NOTE.format(origin=_LOW_CONFIDENCE_ORIGIN, basis=labels)
            candidate["uncertain"] = True
            candidate["contractConfidence"] = "low"
            candidate["confirmation"] = "；".join(filter(None, [candidate.get("confirmation"), note]))
            if tier == "mechanical":
                tier = "confirm"
        if gap_note:
            candidate["uncertain"] = True
            if "gapElements" in candidate:
                candidate["gapElements"] = sorted(set(candidate["gapElements"]) | set(candidate["elements"]))
            candidate["inputGaps"] = list(dict.fromkeys([*(candidate.get("inputGaps") or []), *gaps]))
            candidate["confirmation"] = "；".join(filter(None, [candidate.get("confirmation"), gap_note]))
            if tier == "mechanical":
                tier = "confirm"
        # 生成器判断这条候选需要先确认（如时间单位未知），不论系列都不放在可直接落地层
        if candidate.pop("confirmFirst", False) and tier == "mechanical":
            tier = "confirm"
        if candidate.get("supersededBy") or candidate.get("compatibilityOnly"):
            tier = "hint"
        if tier == "mechanical" and candidate.get("enumSource") in ("description", "unknown"):
            tier = "confirm"
        if tier == "mechanical" and series in ("R", "E") and candidate.get("uncertain"):
            tier = "confirm"
        candidate["series"] = series
        candidate["tier"] = tier
        candidate["sample"] = sample
        if incomplete_when:
            candidate.setdefault("incompleteWhen", incomplete_when)
        if write and candidate["kind"] not in _NEVER_WRITES:
            candidate["mode"] = "live"
            candidate["writeRisk"] = "正向写请求须逐例授权并确认测试资源及清理方式" if series == "LIVE" else WRITE_RISK
        else:
            candidate["mode"] = "safe"
    return candidates


def add_output_arguments(parser) -> None:
    parser.add_argument(
        "--tier",
        action="append",
        choices=TIERS,
        help="只保留该层候选，可重复：mechanical 可直接落地 / confirm 需业务确认 / hint 仅提示",
    )


def filter_tiers(results: list[dict], tiers) -> list[dict]:
    """按 --tier 过滤候选；过滤后没有候选的接口不再列出。"""
    if not tiers:
        return results
    kept = []
    for result in results:
        candidates = [c for c in result["candidates"] if c.get("tier") in tiers]
        if candidates:
            kept.append({**result, "candidates": candidates, "candidateCount": len(candidates)})
    return kept


def tier_summary(results: list[dict]) -> str:
    """候选按层、按 kind 的分布；先看这张表再决定从哪一层开始落地。"""
    by_tier: dict[str, dict[str, int]] = {tier: {} for tier in TIERS}
    for result in results:
        for candidate in result["candidates"]:
            bucket = by_tier.setdefault(candidate.get("tier", "confirm"), {})
            bucket[candidate["kind"]] = bucket.get(candidate["kind"], 0) + 1
    lines = ["候选分层："]
    for tier in TIERS:
        kinds = by_tier.get(tier) or {}
        if not kinds:
            continue
        detail = "、".join(f"{kind}×{count}" for kind, count in sorted(kinds.items(), key=lambda item: -item[1]))
        lines.append(f"  {TIER_LABELS[tier]}（{tier}）{sum(kinds.values())} 条：{detail}")
    conflicts = [result for result in results if result.get("shapeConflict")]
    if conflicts:
        lines.append(f"  形态证据冲突 {len(conflicts)} 个接口（详见 --json 的 shapeConflict）")
    return "\n".join(lines)


# ---- 分层错误契约（Pack 的 error_contract）：E 候选期望的拒绝类别 ----
# 「被正确拒绝」按类别判定，不看单一码表。类别与层的识别方式由 Pack 声明，见
# test-platform/common/error_contract.py；这里只说明每类 E 候选期望哪种拒绝。
#
# kind -> (期望类别, 不拒绝时可接受的条件或 None, 是否必须有契约才可直接落地)
#   契约必需（True）：只有类别对上才算通过，没有契约就不能机械断言，候选降到 confirm 并列入 inputGaps。
#   契约可选（False）：「拒绝或安全兜底、禁止 5xx」一类；没有契约时仍可按「非 5xx、未泄露」落地，
#   有契约时再按类别收紧。
E_ERROR_EXPECTATIONS = {
    "no_token": (("unauthenticated",), None, True),
    "bad_token": (("unauthenticated",), None, True),
    "sign_missing": (("unauthenticated", "forbidden"), None, True),
    "sign_invalid": (("unauthenticated", "forbidden"), None, True),
    "sign_body_tamper": (("unauthenticated", "forbidden"), None, True),
    "sign_expired": (("unauthenticated", "forbidden"), None, True),
    "sign_replay": (("unauthenticated", "forbidden", "conflict"), None, True),
    "bad_tenant": (("forbidden", "unauthenticated"), "隔离生效：结果为空或只含本租户数据", True),
    "cross_side": (("forbidden", "unauthenticated"), None, True),
    "cross_user": (("forbidden", "not_found"), "结果只归属当前身份（assert_no_cross_user_leak）", True),
    "page_abuse": (("validation",), "安全兜底：空页或纠正后的合法页", False),
    "page_size_abuse": (("validation",), "条数被截断到上限", False),
    "cursor_abuse": (("validation", "not_found"), "空页且不含他人数据", False),
    "resource_not_found": (("not_found",), "data 为空", False),
    "missing_required": (("validation",), None, True),
    "invalid_enum": (("validation",), "结果为空", False),
    "invalid_type": (("validation",), "结果为空", False),
    "number_boundary": (("validation",), "安全兜底且结果受控", False),
    "injection": (("validation",), "转义后无结果或结果受控（assert_injection_safe）", False),
    "invalid_time_range": (("validation",), "结果为空", False),
    "invalid_number_range": (("validation",), "结果为空", False),
    "method_not_allowed": (("method_not_allowed",), None, True),
    "wrong_content_type": (("unsupported_media_type", "validation"), None, True),
    "body_missing_required": (("validation",), None, True),
    "body_missing": (("validation",), None, True),
    "body_enum_violation": (("validation",), None, True),
    "body_type_violation": (("validation",), None, True),
    "body_number_boundary": (("validation",), None, True),
    "body_maxlength": (("validation",), "安全截断且未落库超长值", True),
    "body_minlength": (("validation",), None, True),
    "body_pattern_violation": (("validation",), None, True),
    "body_array_size": (("validation",), None, True),
    "body_array_unique": (("validation",), None, True),
    "body_format_violation": (("validation",), None, True),
    "body_null_required": (("validation",), None, True),
    "body_injection": (("validation",), "自由文本按契约原样作为数据处理", False),
    "param_maxlength": (("validation",), None, True),
    "param_minlength": (("validation",), None, True),
    "param_pattern_violation": (("validation",), None, True),
    "param_format_violation": (("validation",), None, True),
    "duplicate_submit": (("conflict", "validation"), "幂等：返回首次结果且未重复生效", True),
}
# 只因「拒绝形态未知」才放在 confirm 层的 kind：契约声明了对应类别后可直接落地
_CONTRACT_UPGRADES = frozenset({"method_not_allowed"})
ERROR_CONTRACT_GAP = "error_contract 未声明 {categories} 类拒绝"

# Only these documented rejection paths have an HTTP-status assertion. Keep
# the status code distinct from any project-specific business code or layer.
HTTP_ERROR_CATEGORIES = {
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
_REJECTION_CATEGORY_BY_KIND = {
    "no_token": "unauthenticated",
    "bad_token": "unauthenticated",
    "cross_side": "forbidden",
    "cross_user": "forbidden",
    "bad_tenant": "forbidden",
    "resource_not_found": "not_found",
    "method_not_allowed": "method_not_allowed",
    "wrong_content_type": "unsupported_media_type",
    "duplicate_submit": "conflict",
}


def link_rejection_statuses(endpoint, candidates, responses):
    declared = {
        str(code): HTTP_ERROR_CATEGORIES.get(int(code))
        for code in responses
        if re.fullmatch(r"[1-5][0-9]{2}", str(code))
    }
    for candidate in candidates:
        expect = candidate.get("errorExpect")
        if not expect or candidate.get("compatibilityOnly"):
            continue
        kind = candidate["kind"]
        default_categories = E_ERROR_EXPECTATIONS[kind][0]
        category = _REJECTION_CATEGORY_BY_KIND.get(kind)
        if category is None and "validation" in default_categories:
            category = "validation"
        expected = set(expect["categories"])
        if expected == set(default_categories):
            expected.intersection_update([category])
        statuses = sorted(code for code, semantic in declared.items() if semantic in expected)
        if statuses:
            candidate["declaredErrorStatuses"] = statuses
            candidate["elements"] = sorted(
                set(candidate["elements"]) | {f"{endpoint}|response.{code}|declared" for code in statuses}
            )


def error_expectation(kind: str, contract=None) -> dict | None:
    """该 kind 的期望拒绝：{categories, layers?, allowSuccess?, contractRequired}；不是拒绝类候选返回 None。

    Pack 可在 error_contract.expectations 里按 kind 改写期望类别或限定抛出层。
    """
    base = E_ERROR_EXPECTATIONS.get(kind)
    if base is None:
        return None
    categories, allow_success, required = base
    expect = {"categories": list(categories), "contractRequired": required}
    override = (getattr(contract, "expectations", None) or {}).get(kind) or {}
    if override.get("categories"):
        expect["categories"] = list(override["categories"])
    if override.get("layers"):
        expect["layers"] = list(override["layers"])
    if allow_success:
        expect["allowSuccess"] = allow_success
    return expect


def apply_error_contract(candidates: list[dict], contract=None) -> list[dict]:
    """在 finalize 之后给 E 候选写出期望类别（errorExpect），并按契约调整落地层。

    - 契约声明了任一期望类别：errorExpect.contract=declared；只因拒绝形态未知而待确认的 kind
      （如 method_not_allowed）在没有其他待确认事项时升为 mechanical。
    - 没有声明：errorExpect.contract=missing；契约必需的 kind 降到 confirm，缺口写进 inputGaps。
    """
    declared = contract.declared_categories() if contract is not None else {}
    for candidate in candidates:
        expect = error_expectation(candidate["kind"], contract)
        if expect is None:
            continue
        covered = [category for category in expect["categories"] if category in declared]
        expect["contract"] = "declared" if covered else "missing"
        candidate["errorExpect"] = expect
        if covered:
            if (
                candidate["kind"] in _CONTRACT_UPGRADES
                and candidate.get("tier") == "confirm"
                and not candidate.get("uncertain")
                and not candidate.get("inputGaps")
            ):
                candidate["tier"] = "mechanical"
            continue
        if not expect["contractRequired"]:
            continue
        gap = ERROR_CONTRACT_GAP.format(categories="/".join(expect["categories"]))
        candidate["inputGaps"] = list(dict.fromkeys([*(candidate.get("inputGaps") or []), gap]))
        candidate["confirmation"] = "；".join(filter(None, [candidate.get("confirmation"), gap]))
        if candidate.get("tier") == "mechanical":
            candidate["tier"] = "confirm"
    return candidates


def load_error_contract(selected_packs):
    """所选 Pack 清单里的 error_contract（已解析）；未声明返回 None，声明有误抛 ValueError。"""
    from error_contract import parse_error_contract

    contract = None
    for pack in selected_packs or []:
        if isinstance(pack, dict) and pack.get("error_contract") is not None:
            contract = parse_error_contract(pack["error_contract"])
    return contract
