"""Pack 的逐字段线型画像（wire_profile）：字段在请求、响应、DB 三种表示下的类型与空值表示。

画像由所选 Pack 在 ``pack.json`` 的 ``wire_profile`` 声明，规则名沿用 ``json_wire_types`` 的同一张
规则表（平台内置规则 + Pack 用 ``register_wire_rule`` 注册的规则），不另起一套校验。

运行期入口：

- ``check_wire(payload, "GET /v1/items")``：按画像检查已解码、未经强转的 JSON 响应（或
  ``direction="request"`` 的请求 JSON body）。先判原始类型与空值表示，通过后才给出转换后的值。
- ``check_db_row(row, "t_item")``：按画像检查驱动返回的 DB 行（int / Decimal / datetime ...）。

结果是 ``WireCheck``：``ok`` 为 True / False / None（incomplete）。画像缺失、规则冲突、规则未注册、
要求检查的字段没有声明、数组为空没法验证，都是 incomplete，不算通过。

字段路径写法：从 JSON 根开始用 ``.`` 连接键名，数组项用 ``[]``，例如 ``data.records[].id``；
未包裹的顶层数组写 ``[].id``。DB 规则的字段是列名。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache

DIRECTIONS = ("request", "response", "db")
JSON_DIRECTIONS = ("request", "response")
EMPTY_FORMS = ("null", "absent", "empty_string", "zero")
DB_TYPES = ("int", "decimal", "str", "datetime", "date", "bool", "bytes")
RULE_KEYS = frozenset(
    {"id", "direction", "operations", "path", "table", "field", "name", "wire", "db_type", "empty", "enum", "evidence"}
)
_OPERATION = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) /\S*$")
_PATH_TOKEN = re.compile(r"^([^.\[\]]*)((?:\[\])*)$")
_MISSING = object()


class WireProfileError(ValueError):
    """Pack 声明的 wire_profile 不合法。"""


@dataclass(frozen=True)
class WireRule:
    index: int
    id: str
    direction: str
    evidence: str
    empty: tuple
    operations: tuple = ()
    path: str | None = None
    table: str | None = None
    field: str | None = None
    name: str | None = None
    wire: str | None = None
    db_type: str | None = None
    enum: tuple | None = None

    @property
    def policy(self) -> tuple:
        """规则给出的结论；同一优先级下两条规则结论不同即为冲突。"""
        return (self.wire or self.db_type, tuple(sorted(self.empty)), self.enum)

    @property
    def rank(self) -> tuple:
        """越具体越优先：逐接口 > 路径正则 / 表 > 全局；精确字段 > 字段名正则。"""
        scope = 2 if self.operations else 1 if (self.path or self.table) else 0
        return (scope, 1 if self.field is not None else 0)

    def in_scope(self, operation: str | None = None, table: str | None = None) -> bool:
        if self.direction == "db":
            return self.table is None or self.table == table
        if self.operations:
            return operation in self.operations
        if self.path:
            api_path = (operation or "").split(" ", 1)[-1]
            return re.search(self.path, api_path) is not None
        return True

    def selects(self, field_path: str, key: str) -> bool:
        if self.field is not None:
            return self.field == field_path
        return re.fullmatch(self.name, key) is not None

    def describe(self) -> dict:
        out = {"ruleId": self.id, "empty": list(self.empty), "evidence": self.evidence}
        out["wire" if self.wire else "dbType"] = self.wire or self.db_type
        if self.enum is not None:
            out["enum"] = list(self.enum)
        out["matchedBy"] = "field" if self.field is not None else "name"
        return out


class WireProfile:
    def __init__(self, rules):
        self.rules = tuple(rules)

    def for_direction(self, direction):
        return [rule for rule in self.rules if rule.direction == direction]

    def resolve(self, direction, field_path, key, *, operation=None, table=None):
        """返回 (规则, 冲突说明)。没有规则匹配时返回 (None, None)。"""
        matches = [
            rule
            for rule in self.rules
            if rule.direction == direction and rule.in_scope(operation, table) and rule.selects(field_path, key)
        ]
        if not matches:
            return None, None
        top = max(rule.rank for rule in matches)
        best = [rule for rule in matches if rule.rank == top]
        if len({rule.policy for rule in best}) > 1:
            ids = "、".join(rule.id for rule in best)
            return None, f"{field_path or key}: 同一优先级的规则 {ids} 给出不同线型或空值表示"
        return best[0], None

    def exact_rules(self, direction, *, operation=None, table=None):
        """作用于该接口 / 表的精确字段规则；它们声明了字段应在何处出现。"""
        return [
            rule
            for rule in self.rules
            if rule.direction == direction and rule.field is not None and rule.in_scope(operation, table)
        ]


# ---- 声明解析 ----


def _string_list(value, where, pattern=None):
    if not isinstance(value, list) or not value:
        raise WireProfileError(f"{where} 必须是非空字符串数组")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise WireProfileError(f"{where} 必须是非空字符串数组")
    if len(set(value)) != len(value):
        raise WireProfileError(f"{where} 含重复项")
    if pattern is not None:
        for item in value:
            if not pattern.fullmatch(item):
                raise WireProfileError(f"{where} 的 {item!r} 须写成「METHOD /path」")
    return tuple(value)


def _regex(value, where):
    if not isinstance(value, str) or not value:
        raise WireProfileError(f"{where} 必须是非空正则字符串")
    try:
        re.compile(value)
    except re.error as exc:
        raise WireProfileError(f"{where} 是无效正则 {value!r}: {exc}") from exc
    return value


def parse_field_path(path):
    """``data.records[].id`` → [("data", 0), ("records", 1), ("id", 0)]；不合法时抛 WireProfileError。"""
    if not isinstance(path, str) or not path:
        raise WireProfileError("字段路径必须是非空字符串")
    tokens = []
    for position, token in enumerate(path.split(".")):
        match = _PATH_TOKEN.fullmatch(token)
        if not match or (not match.group(1) and (position or not match.group(2))):
            raise WireProfileError(f"字段路径 {path!r} 不合法：键名用 . 连接，数组项写 []，只有根数组可以省略键名")
        tokens.append((match.group(1), len(match.group(2)) // 2))
    return tokens


def _rule(index, raw):
    where = f"wire_profile.rules[{index}]"
    if not isinstance(raw, dict):
        raise WireProfileError(f"{where} 必须是对象")
    unknown = sorted(set(raw) - RULE_KEYS)
    if unknown:
        raise WireProfileError(f"{where} 含未知字段 {unknown}；可用字段：{sorted(RULE_KEYS)}")
    direction = raw.get("direction")
    if direction not in DIRECTIONS:
        raise WireProfileError(f"{where}.direction 须为 {'/'.join(DIRECTIONS)} 之一")
    rule_id = raw.get("id", f"rules[{index}]")
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise WireProfileError(f"{where}.id 必须是非空字符串")
    evidence = raw.get("evidence")
    if not isinstance(evidence, str) or not evidence.strip():
        raise WireProfileError(f"{where}.evidence 必须写明依据（实现、配置或已授权响应），不能为空")
    if ("field" in raw) == ("name" in raw):
        raise WireProfileError(f"{where} 须且只能声明 field（精确路径）或 name（字段名正则）之一")
    values = {"index": index, "id": rule_id, "direction": direction, "evidence": evidence}
    if "field" in raw:
        if direction == "db":
            if not isinstance(raw["field"], str) or not raw["field"].strip():
                raise WireProfileError(f"{where}.field 必须是列名")
        else:
            parse_field_path(raw["field"])
        values["field"] = raw["field"]
    else:
        values["name"] = _regex(raw["name"], f"{where}.name")

    empty = raw.get("empty")
    if not isinstance(empty, list) or any(item not in EMPTY_FORMS for item in empty) or len(set(empty)) != len(empty):
        raise WireProfileError(f"{where}.empty 必须是 {'/'.join(EMPTY_FORMS)} 组成的不重复数组；字段不允许空值时写 []")
    if direction == "db" and "absent" in empty:
        raise WireProfileError(f"{where}.empty 不能含 absent：DB 行总带着查询选出的列")
    values["empty"] = tuple(empty)

    if direction == "db":
        for key in ("wire", "operations", "path"):
            if key in raw:
                raise WireProfileError(f"{where} 是 db 规则，不能声明 {key}")
        if raw.get("db_type") not in DB_TYPES:
            raise WireProfileError(f"{where}.db_type 须为 {'/'.join(DB_TYPES)} 之一")
        values["db_type"] = raw["db_type"]
        if "table" in raw:
            if not isinstance(raw["table"], str) or not raw["table"].strip():
                raise WireProfileError(f"{where}.table 必须是非空字符串")
            values["table"] = raw["table"]
    else:
        for key in ("db_type", "table"):
            if key in raw:
                raise WireProfileError(f"{where} 是 {direction} 规则，不能声明 {key}")
        wire = raw.get("wire")
        if not isinstance(wire, str) or not wire.isidentifier():
            raise WireProfileError(f"{where}.wire 须为 json_wire_types 的规则名（内置或 Pack 注册）")
        values["wire"] = wire
        if "operations" in raw and "path" in raw:
            raise WireProfileError(f"{where} 不能同时声明 operations 与 path")
        if "operations" in raw:
            values["operations"] = _string_list(raw["operations"], f"{where}.operations", _OPERATION)
        if "path" in raw:
            values["path"] = _regex(raw["path"], f"{where}.path")

    if "enum" in raw:
        enum = raw["enum"]
        if (
            not isinstance(enum, list)
            or not enum
            or any(type(item) not in (str, int) for item in enum)
            or len({(type(item), item) for item in enum}) != len(enum)
        ):
            raise WireProfileError(f"{where}.enum 必须是不重复的字符串或整数数组（不含布尔）")
        values["enum"] = tuple(enum)
    return WireRule(**values)


def build_wire_profile(declaration) -> WireProfile | None:
    """解析 Pack 的 wire_profile 声明；未声明返回 None。同一选择器重复声明且结论不同时报错。"""
    if declaration is None:
        return None
    if not isinstance(declaration, dict) or set(declaration) - {"rules"}:
        raise WireProfileError("wire_profile 必须是只含 rules 的对象")
    raw_rules = declaration.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        raise WireProfileError("wire_profile.rules 声明后必须是非空数组")
    rules = [_rule(index, raw) for index, raw in enumerate(raw_rules)]
    ids, seen = set(), {}
    for rule in rules:
        if rule.id in ids:
            raise WireProfileError(f"wire_profile.rules 的 id {rule.id!r} 重复")
        ids.add(rule.id)
        selector = (rule.direction, rule.operations, rule.path, rule.table, rule.field, rule.name)
        other = seen.setdefault(selector, rule)
        if other is not rule and other.policy != rule.policy:
            raise WireProfileError(f"wire_profile.rules 的 {other.id} 与 {rule.id} 选择同一字段却给出不同结论")
    return WireProfile(rules)


@lru_cache(maxsize=8)
def _cached(text):
    return build_wire_profile(json.loads(text))


def active_wire_profile() -> WireProfile | None:
    """所选 Pack 声明的画像；未声明返回 None，声明有误抛 WireProfileError。"""
    from scripts.project_inputs import init_project_pack

    declarations = [pack.get("wire_profile") for pack in init_project_pack() if isinstance(pack, dict)]
    declarations = [item for item in declarations if item is not None]
    if not declarations:
        return None
    if len(declarations) > 1:
        raise WireProfileError("一个进程只装载一个 Pack，却读到多份 wire_profile")
    return _cached(json.dumps(declarations[0], sort_keys=True, ensure_ascii=False))


# ---- 运行期检查 ----


@dataclass
class WireCheck:
    """一次画像检查的结果；``ok`` 为 None 表示 incomplete，不是通过。"""

    direction: str
    target: str
    errors: list = field(default_factory=list)
    gaps: list = field(default_factory=list)
    fields: list = field(default_factory=list)
    values: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        if self.errors:
            return "failed"
        if self.gaps or not self.fields:
            return "incomplete"
        return "passed"

    @property
    def ok(self):
        return {"passed": True, "failed": False}.get(self.status)

    def detail(self) -> str:
        if self.errors:
            return "；".join(self.errors[:8]) + (f" 等 {len(self.errors)} 处" if len(self.errors) > 8 else "")
        if self.gaps:
            return "；".join(self.gaps[:8]) + (f" 等 {len(self.gaps)} 处" if len(self.gaps) > 8 else "")
        if not self.fields:
            return "画像没有覆盖本次数据的任何字段，原始线型未被验证"
        return f"{len(self.fields)} 处字段的原始线型与空值表示符合画像"

    def as_sub(self, label="原始线型（Pack 画像）") -> dict:
        """转成案例子断言；incomplete 时与 case_result_status.incomplete_sub 同形。"""
        return {"label": label, "ok": self.ok, "status": self.status, "detail": self.detail()}


def _incomplete(direction, target, reason):
    check = WireCheck(direction, target)
    check.gaps.append(reason)
    return check


def _profile_or_gap(profile, direction, target):
    if profile is not None:
        return profile, None
    try:
        profile = active_wire_profile()
    except (WireProfileError, RuntimeError, ValueError) as exc:
        return None, _incomplete(direction, target, f"wire_profile 无法使用：{exc}")
    if profile is None:
        return None, _incomplete(direction, target, "所选 Pack 未声明 wire_profile，原始线型未被验证")
    return profile, None


def _is_zero(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, Decimal)) and value == 0


def _apply(check, rule, value, concrete, parsers):
    """按一条规则判定一个已出现的值；返回该字段的结果条目。"""
    entry = {"path": concrete, **rule.describe()}
    if value is None:
        if "null" in rule.empty:
            entry["outcome"] = "empty:null"
        else:
            check.errors.append(f"{concrete}: 为 null，画像声明的空值表示是 {list(rule.empty) or '不允许为空'}")
            entry["outcome"] = "failed"
        return entry
    if value == "" and type(value) is str and "empty_string" in rule.empty:
        entry["outcome"] = "empty:empty_string"
        return entry
    if rule.db_type is not None:
        parsed = _db_value(rule.db_type, value)
        expected = rule.db_type
    else:
        parser = parsers.get(rule.wire)
        if parser is None:
            check.gaps.append(f"{concrete}: 线型规则 {rule.wire} 未注册（内置规则或 Pack 的 register_wire_rule）")
            entry["outcome"] = "incomplete"
            return entry
        parsed = parser(value)
        expected = rule.wire
    if parsed is None:
        check.errors.append(f"{concrete}: 原始值 {value!r}（{type(value).__name__}）不符合 {expected}")
        entry["outcome"] = "failed"
        return entry
    # 类型已通过：零值若被声明为「无值」，先于取值集合判断
    if "zero" in rule.empty and _is_zero(parsed):
        entry["outcome"] = "empty:zero"
        return entry
    if rule.enum is not None and not any(type(value) is type(item) and value == item for item in rule.enum):
        check.errors.append(f"{concrete}: 取值 {value!r} 不在画像声明的取值 {list(rule.enum)} 内")
        entry["outcome"] = "failed"
        return entry
    entry["outcome"] = "value"
    check.values.setdefault(concrete, parsed)
    return entry


def _walk(value, path="", concrete=""):
    """产出 (规范路径, 键名, 具体路径, 值)；数组项的规范路径写 []，具体路径写下标。"""
    if isinstance(value, dict):
        for key, child in value.items():
            key = str(key)
            child_path = f"{path}.{key}" if path else key
            child_concrete = f"{concrete}.{key}" if concrete else key
            yield child_path, key, child_concrete, child
            yield from _walk(child, child_path, child_concrete)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, f"{path}[]", f"{concrete}[{index}]")


def _locate(payload, field_path):
    """按精确路径找出全部落点 [(具体路径, 值或 _MISSING)]；上级无法到达时返回说明。"""
    places = [("", payload)]
    for key, depth in parse_field_path(field_path):
        found = []
        for where, node in places:
            if key:
                if node is _MISSING:
                    return [], f"{field_path}: 上级 {where} 不存在，无法验证"
                if node is None:
                    return [], f"{field_path}: 上级 {where or '根'} 为 null，无法验证"
                if not isinstance(node, dict):
                    return [], f"{field_path}: 上级 {where or '根'} 不是对象，无法定位"
                here = f"{where}.{key}" if where else key
                if key not in node:
                    found.append((here, _MISSING))
                    continue
                where, node = here, node[key]
            level = [(where, node)]
            for _ in range(depth):
                deeper = []
                for spot, item in level:
                    if item is None:
                        return [], f"{field_path}: {spot} 为 null，无法验证"
                    if not isinstance(item, list):
                        return [], f"{field_path}: {spot} 不是数组"
                    if not item:
                        return [], f"{field_path}: 数组 {spot} 为空，字段未被验证"
                    deeper.extend((f"{spot}[{index}]", child) for index, child in enumerate(item))
                level = deeper
            found.extend(level)
        places = found
    return places, None


def check_wire(payload, operation, *, direction="response", fields=None, profile=None) -> WireCheck:
    """按画像检查一份已解码 JSON 的原始线型与空值表示。

    payload：未经字段强转的解码结果（建议用 Adapter 的解码器，精度敏感时用 lossless_json_loads）。
    operation：``"GET /v1/items/{id}"`` 形式，与 OAS 的 method + path 模板一致。
    fields：本案例要求必须有画像声明的字段路径；任一未声明即 incomplete。
    """
    import json_wire_types

    if direction not in JSON_DIRECTIONS:
        raise ValueError("check_wire 的 direction 须为 request/response，DB 行用 check_db_row")
    profile, gap = _profile_or_gap(profile, direction, operation)
    if gap:
        return gap
    check = WireCheck(direction, operation)
    parsers = json_wire_types.wire_parsers()
    seen = set()
    conflicts = set()
    for path, key, concrete, value in _walk(payload):
        rule, conflict = profile.resolve(direction, path, key, operation=operation)
        if conflict:
            if conflict not in conflicts:
                conflicts.add(conflict)
                check.gaps.append(conflict)
            continue
        if rule is None:
            continue
        seen.add(path)
        check.fields.append(_apply(check, rule, value, concrete, parsers))
    for rule in profile.exact_rules(direction, operation=operation):
        # 已出现的值在上面逐个检查过；这里只找缺失的落点（含数组里个别项缺字段）
        best, conflict = profile.resolve(
            direction, rule.field, parse_field_path(rule.field)[-1][0], operation=operation
        )
        if conflict or best is not rule:
            continue
        places, unreachable = _locate(payload, rule.field)
        if unreachable:
            check.gaps.append(unreachable)
            continue
        for concrete, value in places:
            if value is not _MISSING:
                continue
            entry = {"path": concrete, **rule.describe()}
            if "absent" in rule.empty:
                entry["outcome"] = "empty:absent"
            else:
                check.errors.append(f"{concrete}: 缺失，画像声明的空值表示是 {list(rule.empty) or '不允许为空'}")
                entry["outcome"] = "failed"
            check.fields.append(entry)
            seen.add(rule.field)
    for wanted in fields or ():
        tokens = parse_field_path(wanted)
        rule, conflict = profile.resolve(direction, wanted, tokens[-1][0], operation=operation)
        if conflict:
            if conflict not in conflicts:
                check.gaps.append(conflict)
        elif rule is None:
            check.gaps.append(f"{wanted}: 画像没有声明该字段的线型")
        elif wanted not in seen and not any(gap.startswith(f"{wanted}: ") for gap in check.gaps):
            check.gaps.append(f"{wanted}: 本次数据里没有出现，线型未被验证")
    return check


def _db_value(db_type, value):
    if db_type == "int":
        return value if type(value) is int else None
    if db_type == "decimal":
        # 驱动返回的 Decimal；JsonDecimal 是线上 JSON 数值，float 已丢精度，都不算
        return value if type(value) is Decimal and value.is_finite() else None
    if db_type == "str":
        return value if type(value) is str else None
    if db_type == "datetime":
        return value if isinstance(value, datetime) else None
    if db_type == "date":
        return value if type(value) is date else None
    if db_type == "bool":
        return value if type(value) is bool else None
    if db_type == "bytes":
        return bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else None
    return None


def check_db_row(row, table, *, columns=None, profile=None) -> WireCheck:
    """按画像检查驱动返回的一行（dict）：列的 Python 表示与空值表示。

    columns：本案例要求必须有画像声明的列；未声明或查询没选出该列即 incomplete。
    """
    profile, gap = _profile_or_gap(profile, "db", table)
    if gap:
        return gap
    check = WireCheck("db", table)
    if not isinstance(row, dict):
        check.gaps.append(f"{table}: DB 行不是 dict，无法按列检查")
        return check
    for column, value in row.items():
        column = str(column)
        rule, conflict = profile.resolve("db", column, column, table=table)
        if conflict:
            check.gaps.append(conflict)
            continue
        if rule is not None:
            check.fields.append(_apply(check, rule, value, f"{table}.{column}", {}))
    for wanted in columns or ():
        rule, conflict = profile.resolve("db", wanted, wanted, table=table)
        if rule is None and not conflict:
            check.gaps.append(f"{table}.{wanted}: 画像没有声明该列的表示")
        elif wanted not in row:
            check.gaps.append(f"{table}.{wanted}: 查询没有选出该列")
    return check
