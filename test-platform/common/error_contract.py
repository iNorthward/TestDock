# -*- coding: utf-8 -*-
"""分层错误契约：把一个响应归到（层, 类别），并按期望类别判定「是否被正确拒绝」。

同一项目里，网关、框架、业务三层的失败响应往往不同：HTTP 状态不同，body 形状也不同。
Pack 在 ``pack.json`` 的 ``error_contract`` 里分别声明三层的识别方式（body 形状、码字段、
消息字段）和规则（HTTP 状态、码值或码段、消息模式 → 语义类别）。Core 只提供机制，
不认识任何项目的业务码。

判定顺序（``classify_response``）：

1. 传输错误、响应截断或超限：``transport``，不判定。
2. 按 business → framework → gateway 的顺序找「形状吻合」的层；第一个吻合的层拥有该响应，
   在该层的规则里找第一条命中的规则得到类别。形状吻合但没有规则命中：``unclassified``。
3. 没有层拥有该响应时，看是否成功（契约的 ``success`` 声明，否则 Adapter 信封的 ``is_ok``，
   否则 2xx）。
4. 堆栈与内部异常泄露（``leak``）与上面的结果并列给出，任何状态下都算失败。

码值按原始 JSON 类型比较：声明为整数的码只匹配 JSON 整数（不含 bool），声明为字符串的码
只匹配 JSON 字符串，不做 ``"40100" == 40100`` 这类转换。

规则说明见 docs/guides/候选案例生成规则.md「E 异常与安全」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

LAYERS = ("gateway", "framework", "business")
# 判定时的层顺序：形状最具体的业务信封先认领，网关通常只靠 HTTP 状态识别，最后兜底
LAYER_ORDER = ("business", "framework", "gateway")
CATEGORIES = (
    "unauthenticated",
    "forbidden",
    "not_found",
    "validation",
    "method_not_allowed",
    "unsupported_media_type",
    "conflict",
    "rate_limited",
    "server_error",
)
BODY_KINDS = ("any", "json", "non_json", "empty")
_STATUS_CLASS = re.compile(r"^[1-5]xx$")
_KIND_KEY = re.compile(r"^[a-z][a-z0-9_]*$")

# 平台默认的泄露识别：语言 / 框架层面的堆栈与异常类名，不含任何项目业务词。
DEFAULT_LEAK_PATTERNS = (
    r"\bat\s+(?:[A-Za-z_$][\w$]*\.){2,}[\w$<>]+\((?:[\w$]+\.(?:java|kt|scala|groovy):\d+|Native Method|Unknown Source)\)",
    r"Traceback \(most recent call last\)",
    r"File \"[^\"]+\", line \d+, in ",
    r"\n\s+at .+ \(.+:\d+:\d+\)",
    r"\b(?:java|javax|jakarta|org|com|io|net|kotlin|scala)\.(?:[a-z_][\w$]*\.)+[A-Z][\w$]*(?:Exception|Error)\b",
    r"\bSQLSTATE\b",
    r"You have an error in your SQL syntax",
    r"\bORA-\d{5}\b",
)
# 顶层出现这些键且值非空，视为把异常细节直接回给了调用方
LEAK_KEYS = ("trace", "stackTrace", "stack_trace", "stack", "exception")
_TRANSPORT_MARKERS = ("_transport_error", "_response_incomplete", "_response_too_large")
_MAX_SCAN_STRINGS = 400


class ErrorContractError(ValueError):
    """Pack 声明的 error_contract 不合法。"""


def _path(value) -> tuple:
    return tuple(part for part in str(value).split(".") if part)


def _lookup(body, path: tuple):
    missing = _Missing
    value = body
    for key in path:
        if isinstance(value, dict) and key in value:
            value = value[key]
        else:
            return missing
    return value


class _MissingType:
    __slots__ = ()

    def __repr__(self):
        return "<missing>"


_Missing = _MissingType()


def _is_json_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _status_matches(status, matchers) -> bool:
    if not _is_json_int(status):
        return False
    for matcher in matchers:
        if isinstance(matcher, str):
            if str(status)[0] == matcher[0] and len(str(status)) == 3:
                return True
        elif status == matcher:
            return True
    return False


def _code_equal(actual, expected) -> bool:
    if _is_json_int(expected):
        return _is_json_int(actual) and actual == expected
    return isinstance(actual, str) and actual == expected


@dataclass(frozen=True)
class ErrorRule:
    category: str
    http_status: tuple = ()
    codes: tuple = ()
    code_ranges: tuple = ()
    message_pattern: re.Pattern | None = None
    description: str = ""

    def matches(self, status, code, message) -> bool:
        if self.http_status and not _status_matches(status, self.http_status):
            return False
        if self.codes or self.code_ranges:
            in_codes = any(_code_equal(code, expected) for expected in self.codes)
            in_ranges = _is_json_int(code) and any(low <= code <= high for low, high in self.code_ranges)
            if not (in_codes or in_ranges):
                return False
        if self.message_pattern is not None:
            if not isinstance(message, str) or not self.message_pattern.search(message):
                return False
        return True


@dataclass(frozen=True)
class ErrorLayer:
    name: str
    body: str = "any"
    body_fields: tuple = ()
    code_field: tuple = ()
    message_field: tuple = ()
    rules: tuple = ()

    def owns(self, body) -> bool:
        kind = body_kind(body)
        if self.body != "any" and kind != self.body:
            return False
        if self.body_fields:
            return kind == "json" and all(_lookup(body, path) is not _Missing for path in self.body_fields)
        return True

    def code(self, body):
        value = _lookup(body, self.code_field) if self.code_field else _Missing
        return None if value is _Missing else value

    def message(self, body) -> str:
        value = _lookup(body, self.message_field) if self.message_field else _Missing
        return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class SuccessRule:
    http_status: tuple = ()
    field: tuple = ()
    equals: object = True

    def decide(self, status, body):
        if self.http_status:
            if not _status_matches(status, self.http_status):
                return False
        elif not (_is_json_int(status) and 200 <= status < 300):
            return False
        if not self.field:
            return True
        value = _lookup(body, self.field)
        if value is _Missing:
            return False
        if isinstance(self.equals, bool) or isinstance(value, bool):
            return isinstance(value, bool) and isinstance(self.equals, bool) and value == self.equals
        if _is_json_int(self.equals):
            return _is_json_int(value) and value == self.equals
        return value == self.equals and type(value) is type(self.equals)


@dataclass(frozen=True)
class ErrorContract:
    layers: dict = field(default_factory=dict)  # name -> ErrorLayer
    success: SuccessRule | None = None
    expectations: dict = field(default_factory=dict)  # kind -> {"categories": (...), "layers": (...)}
    leak_patterns: tuple = ()

    def declared_categories(self) -> dict:
        """类别 -> 声明了该类别规则的层（按 LAYERS 顺序）。"""
        found: dict[str, list] = {}
        for name in LAYERS:
            layer = self.layers.get(name)
            for rule in layer.rules if layer else ():
                found.setdefault(rule.category, [])
                if name not in found[rule.category]:
                    found[rule.category].append(name)
        return {category: tuple(names) for category, names in found.items()}

    def to_dict(self) -> dict:
        out = {}
        for name in LAYERS:
            layer = self.layers.get(name)
            if layer is None:
                continue
            out[name] = {
                "body": layer.body,
                "body_fields": [".".join(path) for path in layer.body_fields],
                "code_field": ".".join(layer.code_field) or None,
                "message_field": ".".join(layer.message_field) or None,
                "rules": [
                    {
                        "category": rule.category,
                        **({"http_status": list(rule.http_status)} if rule.http_status else {}),
                        **({"codes": list(rule.codes)} if rule.codes else {}),
                        **({"code_ranges": [list(pair) for pair in rule.code_ranges]} if rule.code_ranges else {}),
                        **({"message_pattern": rule.message_pattern.pattern} if rule.message_pattern else {}),
                    }
                    for rule in layer.rules
                ],
            }
        if self.success:
            out["success"] = {
                **({"http_status": list(self.success.http_status)} if self.success.http_status else {}),
                **(
                    {"field": ".".join(self.success.field), "equals": self.success.equals} if self.success.field else {}
                ),
            }
        if self.expectations:
            out["expectations"] = {
                kind: {key: list(value) for key, value in entry.items()} for kind, entry in self.expectations.items()
            }
        return out


def _string_list(value, where, *, allow_empty=False) -> tuple:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ErrorContractError(f"{where} 必须是非空字符串数组")
    if not value and not allow_empty:
        raise ErrorContractError(f"{where} 不能为空")
    if len(set(value)) != len(value):
        raise ErrorContractError(f"{where} 含重复项")
    return tuple(value)


def _statuses(value, where) -> tuple:
    if not isinstance(value, list) or not value:
        raise ErrorContractError(f"{where} 必须是非空数组（HTTP 状态码整数或 4xx 这样的状态段）")
    out = []
    for item in value:
        if _is_json_int(item) and 100 <= item <= 599:
            out.append(item)
        elif isinstance(item, str) and _STATUS_CLASS.match(item):
            out.append(item)
        else:
            raise ErrorContractError(f"{where} 含无效取值 {item!r}；写 100-599 的整数或 1xx-5xx")
    return tuple(out)


def _codes(value, where) -> tuple:
    if not isinstance(value, list) or not value:
        raise ErrorContractError(f"{where} 必须是非空数组")
    for item in value:
        if not (_is_json_int(item) or (isinstance(item, str) and item)):
            raise ErrorContractError(f"{where} 含无效码 {item!r}；码按 JSON 原始类型写整数或字符串")
    return tuple(value)


def _ranges(value, where) -> tuple:
    if not isinstance(value, list) or not value:
        raise ErrorContractError(f"{where} 必须是非空数组，每项写 [下限, 上限]")
    out = []
    for item in value:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not all(_is_json_int(bound) for bound in item)
            or item[0] > item[1]
        ):
            raise ErrorContractError(f"{where} 含无效码段 {item!r}；写 [下限, 上限] 两个整数且下限不大于上限")
        out.append((item[0], item[1]))
    return tuple(out)


def _regex(value, where) -> re.Pattern:
    if not isinstance(value, str) or not value:
        raise ErrorContractError(f"{where} 必须是非空正则字符串")
    try:
        return re.compile(value)
    except re.error as exc:
        raise ErrorContractError(f"{where} 不是有效正则：{exc}") from exc


_RULE_KEYS = {"category", "http_status", "codes", "code_ranges", "message_pattern", "description"}
_LAYER_KEYS = {"description", "body", "body_fields", "code_field", "message_field", "rules"}


def _parse_rule(raw, where, layer: ErrorLayer) -> ErrorRule:
    if not isinstance(raw, dict):
        raise ErrorContractError(f"{where} 必须是对象")
    unknown = set(raw) - _RULE_KEYS
    if unknown:
        raise ErrorContractError(f"{where} 含未知字段 {sorted(unknown)}；可用字段：{sorted(_RULE_KEYS)}")
    category = raw.get("category")
    if category not in CATEGORIES:
        raise ErrorContractError(f"{where}.category={category!r} 无效；可用类别：{'/'.join(CATEGORIES)}")
    if not any(key in raw for key in ("http_status", "codes", "code_ranges", "message_pattern")):
        raise ErrorContractError(f"{where} 至少声明 http_status、codes、code_ranges、message_pattern 之一")
    if ("codes" in raw or "code_ranges" in raw) and not layer.code_field:
        raise ErrorContractError(f"{where} 按码识别，但 {layer.name}.code_field 未声明")
    if "message_pattern" in raw and not layer.message_field:
        raise ErrorContractError(f"{where} 按消息识别，但 {layer.name}.message_field 未声明")
    statuses = _statuses(raw["http_status"], f"{where}.http_status") if "http_status" in raw else ()
    only_success = statuses and all(str(item).startswith("2") for item in statuses)
    if only_success and not any(key in raw for key in ("codes", "code_ranges", "message_pattern")):
        # HTTP 200 + 业务失败码风格：只写 2xx 会把成功响应也判成拒绝
        raise ErrorContractError(f"{where} 只按 2xx 识别会吞掉成功响应；同时声明 codes、code_ranges 或 message_pattern")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ErrorContractError(f"{where}.description 必须是字符串")
    return ErrorRule(
        category=category,
        http_status=statuses,
        codes=_codes(raw["codes"], f"{where}.codes") if "codes" in raw else (),
        code_ranges=_ranges(raw["code_ranges"], f"{where}.code_ranges") if "code_ranges" in raw else (),
        message_pattern=_regex(raw["message_pattern"], f"{where}.message_pattern")
        if "message_pattern" in raw
        else None,
        description=description,
    )


def _parse_layer(name, raw) -> ErrorLayer:
    where = f"error_contract.{name}"
    if not isinstance(raw, dict):
        raise ErrorContractError(f"{where} 必须是对象")
    unknown = set(raw) - _LAYER_KEYS
    if unknown:
        raise ErrorContractError(f"{where} 含未知字段 {sorted(unknown)}；可用字段：{sorted(_LAYER_KEYS)}")
    body = raw.get("body", "any")
    if body not in BODY_KINDS:
        raise ErrorContractError(f"{where}.body={body!r} 无效；可用值：{'/'.join(BODY_KINDS)}")
    body_fields = (
        tuple(_path(item) for item in _string_list(raw["body_fields"], f"{where}.body_fields"))
        if "body_fields" in raw
        else ()
    )
    if body_fields and body not in ("any", "json"):
        raise ErrorContractError(f"{where}.body_fields 只能用于 JSON body")
    if name != "gateway" and not body_fields:
        # 网关常只能靠 HTTP 状态识别；框架与业务层必须靠 body 形状与其他层区分，否则会吞掉所有响应
        raise ErrorContractError(f"{where}.body_fields 必须声明：框架层与业务层按 body 形状识别")
    for key in ("code_field", "message_field"):
        if key in raw and (not isinstance(raw[key], str) or not raw[key].strip()):
            raise ErrorContractError(f"{where}.{key} 必须是非空字符串（可用 a.b 表示嵌套字段）")
    layer = ErrorLayer(
        name=name,
        body=body,
        body_fields=body_fields,
        code_field=_path(raw["code_field"]) if raw.get("code_field") else (),
        message_field=_path(raw["message_field"]) if raw.get("message_field") else (),
    )
    rules_raw = raw.get("rules")
    if not isinstance(rules_raw, list) or not rules_raw:
        raise ErrorContractError(f"{where}.rules 必须是非空数组")
    rules = tuple(_parse_rule(item, f"{where}.rules[{index}]", layer) for index, item in enumerate(rules_raw))
    return replace(layer, rules=rules)


def parse_error_contract(raw) -> ErrorContract | None:
    """校验并解析 Pack 声明；None 表示未声明。声明有误抛 ErrorContractError。"""
    if raw is None:
        return None
    if isinstance(raw, ErrorContract):
        return raw
    if not isinstance(raw, dict):
        raise ErrorContractError("error_contract 必须是对象")
    allowed = set(LAYERS) | {"description", "success", "expectations", "leak_patterns"}
    unknown = set(raw) - allowed
    if unknown:
        raise ErrorContractError(f"error_contract 含未知字段 {sorted(unknown)}；可用字段：{sorted(allowed)}")
    layers = {name: _parse_layer(name, raw[name]) for name in LAYERS if name in raw}
    if not layers:
        raise ErrorContractError("error_contract 至少声明 gateway、framework、business 中的一层")

    success = None
    if "success" in raw:
        spec = raw["success"]
        if not isinstance(spec, dict) or set(spec) - {"http_status", "field", "equals", "description"}:
            raise ErrorContractError("error_contract.success 只能声明 http_status、field、equals")
        if "equals" in spec and "field" not in spec:
            raise ErrorContractError("error_contract.success.equals 需要同时声明 field")
        if "field" in spec and (not isinstance(spec["field"], str) or not spec["field"].strip()):
            raise ErrorContractError("error_contract.success.field 必须是非空字符串")
        equals = spec.get("equals", True)
        if not (isinstance(equals, (bool, str)) or _is_json_int(equals)):
            raise ErrorContractError("error_contract.success.equals 只能是布尔、整数或字符串")
        success = SuccessRule(
            http_status=_statuses(spec["http_status"], "error_contract.success.http_status")
            if "http_status" in spec
            else (),
            field=_path(spec["field"]) if spec.get("field") else (),
            equals=equals,
        )

    expectations = {}
    raw_expect = raw.get("expectations", {})
    if not isinstance(raw_expect, dict):
        raise ErrorContractError("error_contract.expectations 必须是对象：候选 kind -> {categories, layers}")
    for kind, entry in raw_expect.items():
        where = f"error_contract.expectations.{kind}"
        if not _KIND_KEY.match(str(kind)):
            raise ErrorContractError(f"{where}：键必须是候选 kind（小写字母、数字、下划线）")
        if not isinstance(entry, dict) or not entry or set(entry) - {"categories", "layers"}:
            raise ErrorContractError(f"{where} 只能声明 categories 与 layers")
        parsed = {}
        if "categories" in entry:
            categories = _string_list(entry["categories"], f"{where}.categories")
            bad = [item for item in categories if item not in CATEGORIES]
            if bad:
                raise ErrorContractError(f"{where}.categories 含无效类别 {bad}")
            parsed["categories"] = categories
        if "layers" in entry:
            names = _string_list(entry["layers"], f"{where}.layers")
            bad = [item for item in names if item not in LAYERS]
            if bad:
                raise ErrorContractError(f"{where}.layers 含无效层 {bad}")
            parsed["layers"] = names
        expectations[str(kind)] = parsed

    raw_leak = raw.get("leak_patterns", [])
    if not isinstance(raw_leak, list):
        raise ErrorContractError("error_contract.leak_patterns 必须是正则字符串数组")
    leak = tuple(_regex(item, f"error_contract.leak_patterns[{index}]").pattern for index, item in enumerate(raw_leak))
    if "description" in raw and not isinstance(raw["description"], str):
        raise ErrorContractError("error_contract.description 必须是字符串")
    return ErrorContract(layers=layers, success=success, expectations=expectations, leak_patterns=leak)


_ACTIVE: ErrorContract | None = None


def register_error_contract(contract):
    """登记当前 Pack 的错误契约（dict 或 ErrorContract，None 清除）；返回之前的登记，便于测试恢复。

    平台装载 Pack 时按 ``pack.json`` 的 ``error_contract`` 自动登记；Pack 的 ``install()`` 也可以再调用覆盖。
    """
    global _ACTIVE
    previous = _ACTIVE
    _ACTIVE = parse_error_contract(contract)
    return previous


def get_error_contract() -> ErrorContract | None:
    return _ACTIVE


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------
def body_kind(body) -> str:
    """json / non_json / empty / transport；平台 transport 用下划线标记表示非 JSON 与传输失败。"""
    if isinstance(body, dict):
        if any(body.get(marker) is True for marker in _TRANSPORT_MARKERS):
            return "transport"
        if body.get("_parse_error") is True or body.get("_binary") is True:
            return "non_json"
        return "empty" if not body else "json"
    if body is None:
        return "empty"
    if isinstance(body, (list, str, int, float, bool)):
        return "json"
    return "non_json"


def _strings(value, depth=0, budget=None):
    budget = budget if budget is not None else [_MAX_SCAN_STRINGS]
    if budget[0] <= 0 or depth > 8:
        return
    if isinstance(value, str):
        budget[0] -= 1
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                budget[0] -= 1
                yield key
            yield from _strings(child, depth + 1, budget)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child, depth + 1, budget)


def detect_leak(body, extra_patterns=()) -> str | None:
    """响应里是否带了堆栈、异常类名或 SQL 报错；返回命中的片段说明，未命中返回 None。

    非 JSON body 的原文不在平台 transport 里保留，这类响应只能靠 HTTP 状态判断。
    """
    if isinstance(body, dict):
        for key in LEAK_KEYS:
            value = body.get(key)
            if isinstance(value, (str, list, dict)) and value:
                return f"顶层字段 {key} 带有异常细节"
    patterns = [re.compile(item) for item in (*DEFAULT_LEAK_PATTERNS, *extra_patterns)]
    for text in _strings(body):
        for pattern in patterns:
            match = pattern.search(text)
            if match:
                snippet = match.group(0).strip().replace("\n", " ")
                return f"命中 {snippet[:80]}"
    return None


@dataclass(frozen=True)
class ErrorClass:
    """响应的分类结果。

    outcome: error（命中规则）/ unclassified（层形状吻合或失败响应但没有规则命中）/
             success / transport（未到达或不完整）/ no_contract（未登记契约且不是成功）。
    """

    outcome: str
    http_status: int | None = None
    layer: str | None = None
    category: str | None = None
    code: object = None
    message: str = ""
    leak: str | None = None
    rule: str = ""

    def describe(self) -> str:
        parts = [f"http={self.http_status}" if self.http_status is not None else "http=?"]
        if self.layer:
            parts.append(f"层={self.layer}")
        if self.category:
            parts.append(f"类别={self.category}")
        if self.code is not None:
            parts.append(f"code={self.code!r}")
        if self.message:
            parts.append(f"msg={self.message[:60]}")
        return " ".join(parts)


def _fallback_success(status, body):
    if not (_is_json_int(status) and 200 <= status < 300):
        return False
    try:
        from response_envelope import get_response_envelope
    except ImportError:  # pragma: no cover - 平台导入路径缺失时只按 HTTP 判断
        get_response_envelope = lambda: None  # noqa: E731
    envelope = get_response_envelope()
    if envelope is not None:
        try:
            return bool(envelope.is_ok(body))
        except Exception:  # noqa: BLE001 - Adapter 认不出的 body 不算成功
            return False
    return None  # 未知：没有信封也没有 success 声明


def classify_response(status, body, contract: ErrorContract | None = None) -> ErrorClass:
    """把 (HTTP 状态, 已解码 body) 归到（层, 类别）。contract 缺省取已登记的契约。"""
    contract = contract if contract is not None else get_error_contract()
    http = status if _is_json_int(status) else None
    kind = body_kind(body)
    if kind == "transport" or http in (None, 0):
        return ErrorClass("transport", http_status=http)
    leak = detect_leak(body, contract.leak_patterns if contract else ())

    owner = None
    if contract is not None:
        for name in LAYER_ORDER:
            layer = contract.layers.get(name)
            if layer is not None and layer.owns(body):
                owner = layer
                break
    if owner is not None:
        code, message = owner.code(body), owner.message(body)
        for index, rule in enumerate(owner.rules):
            if rule.matches(http, code, message):
                return ErrorClass(
                    "error",
                    http_status=http,
                    layer=owner.name,
                    category=rule.category,
                    code=code,
                    message=message,
                    leak=leak,
                    rule=f"{owner.name}.rules[{index}]",
                )
    if contract is not None and contract.success is not None:
        success = contract.success.decide(http, body)
    else:
        success = _fallback_success(http, body)
        if success is None:
            # 2xx 且没有任何成功定义：body 形状吻合某层的错误 body 时无法区分成功与失败；
            # 只靠状态识别的层（如网关）不说明 2xx body 是失败，按 HTTP 成功处理
            success = owner is None or not owner.body_fields
    if success:
        return ErrorClass("success", http_status=http, leak=leak)
    if owner is not None:
        return ErrorClass(
            "unclassified",
            http_status=http,
            layer=owner.name,
            code=owner.code(body),
            message=owner.message(body),
            leak=leak,
        )
    return ErrorClass("no_contract" if contract is None else "unclassified", http_status=http, leak=leak)


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def judge_error(
    status,
    body,
    categories,
    *,
    layers=None,
    allow_success=None,
    contract_required=True,
    contract: ErrorContract | None = None,
):
    """按期望类别判定一次「应当被拒绝」的请求。返回 (ok, detail, ErrorClass)。

    - ok=True：命中期望类别（和期望层）；或 allow_success 给出且请求成功（调用方须继续按该条件核对）。
    - ok=False：意外成功、命中错误层但类别或层不对、5xx 或 server_error、泄露堆栈 / 内部异常。
    - ok=None：传输未完成；Pack 未声明契约（contract_required=True 时）；失败响应不在契约内。
    contract_required=False 时，没有契约的非 5xx 拒绝按「已拒绝、未泄露」放行，只适用于
    「拒绝或安全兜底、禁止 5xx」一类的候选。
    """
    categories = tuple(categories or ())
    bad = [item for item in categories if item not in CATEGORIES]
    if not categories or bad:
        raise ValueError(f"期望类别无效：{list(categories)}；可用类别：{'/'.join(CATEGORIES)}")
    layers = tuple(layers or ())
    if any(item not in LAYERS for item in layers):
        raise ValueError(f"期望层无效：{list(layers)}")
    contract = contract if contract is not None else get_error_contract()
    result = classify_response(status, body, contract)
    where = result.describe()
    if result.outcome == "transport":
        return None, f"请求未到达服务端或响应不完整，无法判定 {where}", result
    if result.leak:
        return False, f"响应泄露内部异常：{result.leak}（{where}）", result
    if result.http_status is not None and result.http_status >= 500:
        return False, f"服务端 5xx，未按契约拒绝（{where}）", result
    if result.category == "server_error":
        return False, f"命中 server_error，不是有效拒绝（{where}）", result
    if result.outcome == "success":
        if allow_success:
            return True, f"未拒绝，按允许条件继续核对：{allow_success}（{where}）", result
        return False, f"⚠️意外成功（期望 {'/'.join(categories)} 拒绝）{where}", result
    if result.outcome == "error":
        if result.category not in categories:
            return False, f"已拒绝但类别不符：期望 {'/'.join(categories)}，实际 {where}", result
        if layers and result.layer not in layers:
            return False, f"类别符合但抛出层不符：期望 {'/'.join(layers)} 层，实际 {where}", result
        return True, f"按契约拒绝 {where}", result
    if contract is None:
        if not contract_required:
            return True, f"已拒绝且无 5xx / 泄露；Pack 未声明 error_contract，未核对类别（{where}）", result
        return None, f"Pack 未声明 error_contract，无法按层判定类别（{where}）", result
    declared = contract.declared_categories()
    undeclared = [item for item in categories if item not in declared]
    hint = f"；契约未声明期望类别 {'/'.join(undeclared)}" if undeclared else ""
    if result.layer:
        return None, f"响应属于 {result.layer} 层，但没有规则覆盖该失败（{where}）{hint}", result
    return None, f"失败响应不属于契约声明的任何一层（{where}）{hint}", result


def expectation_args(expect) -> dict:
    """把候选的 errorExpect（或同形状的字典）转成 judge_error 的关键字参数。"""
    if not isinstance(expect, dict) or not expect.get("categories"):
        raise ValueError("errorExpect 至少包含 categories")
    return {
        "categories": tuple(expect["categories"]),
        "layers": tuple(expect.get("layers") or ()),
        "allow_success": expect.get("allowSuccess"),
        "contract_required": expect.get("contractRequired", True) is not False,
    }
