"""用一张参数表描述一批接口检查：一行是一个接口的一项检查，跑完每行给一条子结果。

项目准备 Row 列表和发请求的函数 send(method, path, identity, params, body) -> Reply。
send 连不上时抛 NoReply（或 ConnectionError、TimeoutError），那一行算未完成，不算失败。
表本身有问题（空表、重复请求、缺少预期、写接口的行不是拒绝类检查、认不出参数来源的列表）直接抛 ValueError，
一个请求都不发。写接口的行只要没得到预期的拒绝（成功、别的错误、没有响应），后面的写请求全部不发。
"""
import re
from dataclasses import dataclass, field

QUERY, DETAIL, ABSENT = "query", "detail", "absent"
INVALID, ANONYMOUS, FORBIDDEN = "invalid", "anonymous", "forbidden"
LABELS = {QUERY: "正常查询", DETAIL: "按主键查到数据", ABSENT: "查不到数据", INVALID: "参数错误被拒",
          ANONYMOUS: "未登录被拒", FORBIDDEN: "无权限被拒"}
REFUSALS = frozenset({INVALID, ANONYMOUS, FORBIDDEN})
AUTH_ONLY = frozenset({ANONYMOUS, FORBIDDEN})
READ_METHODS = frozenset({"GET", "HEAD"})
PASSED, FAILED, INCOMPLETE = "passed", "failed", "incomplete"
GIVE_UP_AFTER = 3  # 连续这么多次没有响应，后面的行不再发
ANY = object()  # 不检查这一项


class NoReply(Exception):
    """请求没有得到响应。"""


@dataclass(frozen=True)
class Reply:
    status: int
    code: object = None  # 业务码；响应里没有就是 None
    message: str = ""
    data: object = None


@dataclass(frozen=True)
class Expect:
    status: int
    code: object  # 写 None 表示响应不该带业务码，例如下载文件
    message: object = None  # 字符串要求完全相同，正则要求能匹配，None 不检查
    data: object = ANY  # 见 mismatch


@dataclass(frozen=True)
class Row:
    method: str
    path: str
    kind: str
    expect: Expect
    identity: str = ""
    params: dict = field(default_factory=dict)
    body: object = None
    note: str = ""
    read_only: bool = False  # 用 POST 查询的接口要写明 True，否则一律按写接口对待

    @property
    def writes(self):
        return self.method not in READ_METHODS and not self.read_only

    @property
    def operation(self):
        return "%s %s" % (self.method, self.path)

    @property
    def label(self):
        return "%s：%s%s" % (self.operation, LABELS.get(self.kind, self.kind), "（%s）" % self.note if self.note else "")


@dataclass(frozen=True)
class Pick:
    """参数值取自前面某一行返回的第一条数据，那一行的返回结构必须是 Rows 或 Page。

    where 从数据里挑符合条件的一条。
    required=False 表示那张表可能本来就没有数据：没有就不发这一行，并在来源行的说明里写明哪项没验。
    """
    source: Row
    field: str
    required: bool = True
    where: object = None


@dataclass(frozen=True)
class Rows:
    """列表，每个元素都要符合 each，条数在 least 和 most 之间。"""
    each: object
    least: int = 0
    most: object = None


@dataclass(frozen=True)
class Page:
    """分页结果的第一页。records、total 是列表和总数的字段名，fields 是其余字段。总数大于 0 时列表不能是空的。"""
    rows: Rows
    records: str
    total: str
    fields: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Sent:
    """和这一行发出去的某个参数相同（按文本比较，避免主键的数字和字符串写法不同）。"""
    name: str


@dataclass
class Result:
    row: Row
    status: str
    detail: str = ""
    empty: bool = False  # 通过了，但一条数据都没有，字段没验


def mismatch(value, shape, sent=None, where="data"):
    """返回不符合的地方，符合时返回空串。只说字段名和类型，不带出实际值。

    shape 可以是：类型、字段字典、Rows、Page、Sent、检查函数（返回问题说明或空）、其余按固定值比较。
    """
    if shape is ANY:
        return ""
    if isinstance(shape, type):
        return "" if type(value) is shape else "%s 应为 %s，实际是 %s" % (where, shape.__name__, type(value).__name__)
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return "%s 应为对象，实际是 %s" % (where, type(value).__name__)
        for key, item in shape.items():
            if key not in value:
                return "%s 缺少字段 %s" % (where, key)
            problem = mismatch(value[key], item, sent, "%s.%s" % (where, key))
            if problem:
                return problem
        return ""
    if isinstance(shape, Rows):
        if not isinstance(value, list):
            return "%s 应为数组，实际是 %s" % (where, type(value).__name__)
        if len(value) < shape.least or (shape.most is not None and len(value) > shape.most):
            return "%s 有 %d 条，应为至少 %d 条%s" % (
                where, len(value), shape.least, "" if shape.most is None else "、至多 %d 条" % shape.most)
        problems = (mismatch(item, shape.each, sent, "%s[%d]" % (where, i)) for i, item in enumerate(value))
        return next((p for p in problems if p), "")
    if isinstance(shape, Page):
        problem = mismatch(value, {shape.total: int, shape.records: list, **shape.fields}, sent, where)
        if not problem and value[shape.total] > 0 and not value[shape.records]:
            problem = "%s 的 %s 大于 0，第一页却是空的" % (where, shape.total)
        return problem or mismatch(value[shape.records], shape.rows, sent, "%s.%s" % (where, shape.records))
    if isinstance(shape, Sent):
        same = type(value) in (str, int) and str(value) == str((sent or {})[shape.name])
        return "" if same else "%s 和请求参数 %s 不同" % (where, shape.name)
    if callable(shape):
        problem = shape(value)
        return "%s %s" % (where, problem) if problem else ""
    return "" if type(value) is type(shape) and value == shape else "%s 不是预期值" % where


def _parts(shape, value=None):
    """只由列表组成的字典，返回各部分的 (结构, 值)；有别的字段时返回 None。"""
    if isinstance(shape, dict) and all(isinstance(item, (Rows, Page, dict)) for item in shape.values()):
        return [(item, value[key] if value else None) for key, item in shape.items()]
    return None


def may_be_empty(shape):
    """一条数据都没有时也能符合 shape。这样的检查不能保证验过字段。"""
    if isinstance(shape, Page):
        return may_be_empty(shape.rows)
    if isinstance(shape, Rows):
        return shape.least == 0
    parts = _parts(shape)
    if parts is not None:
        return all(may_be_empty(item) for item, _ in parts)
    if isinstance(shape, type):
        return shape in (dict, list)
    if callable(shape):
        return any(not shape(value) for value in (None, {}, []))
    return shape is None or shape is ANY


def _nothing(value, shape):
    """已经符合 shape 的返回内容里一条数据都没有。"""
    if isinstance(shape, Page):
        return not value[shape.records]
    parts = _parts(shape, value)
    if parts and value:
        return all(_nothing(part, item) for item, part in parts)
    return value is None or value in ({}, [])


def _problem(row, earlier, success):
    """这一行写得不对的地方，没有问题返回空串。earlier 是表里更靠前的行。"""
    expect = row.expect
    if row.kind not in LABELS:
        return "检查类型 %r 不认识" % (row.kind,)
    if not isinstance(expect, Expect) or type(expect.status) is not int:
        return "缺少预期"
    if expect.code is None and expect.data is ANY:
        return "缺少预期：业务码和返回内容至少要写一项"
    if row.kind in (QUERY, DETAIL) and expect.data is ANY:
        return "缺少预期：查询要写返回结构"
    if row.kind in REFUSALS and (expect.code is None or expect.code == success):
        return "拒绝类检查的预期不能是成功"
    if row.writes and row.kind not in REFUSALS:
        return "写接口只能做拒绝类检查"
    for value in row.params.values():
        if not isinstance(value, Pick):
            continue
        if not any(value.source is other for other in earlier):
            return "参数来源必须是表里更靠前的一行"
        if not isinstance(value.source.expect.data, (Rows, Page)):
            return "认不出 %s 的列表在哪里，它的返回结构要写成 Rows 或 Page" % value.source.operation
    return ""


def validate(rows, success=200):
    if not rows:
        raise ValueError("参数表是空的")
    seen = set()
    for index, row in enumerate(rows):
        problem = _problem(row, rows[:index], success)
        if not problem:
            key = (row.method, row.path, row.identity, repr(sorted(row.params.items())), repr(row.body))
            problem = "重复的请求" if key in seen else ""
            seen.add(key)
        if problem:
            raise ValueError("第 %d 行 %s %s：%s" % (index + 1, row.method, row.path, problem))


def judge(row, reply, sent):
    """返回不符合预期的地方，符合时返回空串。"""
    expect = row.expect
    if (reply.status, reply.code) != (expect.status, expect.code) or type(reply.code) is not type(expect.code):
        return "预期 HTTP %s、业务码 %s，实际 HTTP %s、业务码 %s" % (expect.status, expect.code, reply.status, reply.code)
    if expect.message is not None:
        text = reply.message if isinstance(reply.message, str) else ""
        matched = expect.message.search(text) if isinstance(expect.message, re.Pattern) else expect.message == text
        if not matched:
            return "HTTP 状态和业务码正确，提示语不是预期的“%s”" % getattr(expect.message, "pattern", expect.message)
    return mismatch(reply.data, expect.data, sent)


def _first(data, pick):
    """第一条符合条件的数据的某个字段；没有数据或字段为空返回 None，字段不存在抛 KeyError。"""
    shape = pick.source.expect.data
    for record in data[shape.records] if isinstance(shape, Page) else data:
        if (pick.where is None or pick.where(record)) and record[pick.field] not in (None, ""):
            return record[pick.field]
    return None


def run(rows, send, success=200):
    """逐行执行，返回 Result 列表。来源表没有数据、又不强求的行不单独出结果，写在来源行的说明里。"""
    rows = list(rows)
    validate(rows, success)
    results, replies, silent, doubtful = {}, {}, 0, None
    for index, row in enumerate(rows):
        result = results[index] = Result(row, INCOMPLETE)
        if silent >= GIVE_UP_AFTER:
            result.detail = "前面连续 %d 次没有响应，这一行没有发" % silent
            continue
        if doubtful and row.writes:
            result.detail = "%s 没有得到预期的拒绝，可能已经改了数据，后面的写请求都不发" % doubtful.operation
            continue
        sent = dict(row.params)
        for name, value in row.params.items():
            if not isinstance(value, Pick):
                continue
            origin = next(i for i, earlier in enumerate(rows) if earlier is value.source)
            if origin not in results or results[origin].status != PASSED:
                result.detail = "参数来源 %s 没有通过，这一行没有发" % value.source.operation
                break
            try:
                sent[name] = _first(replies[origin].data, value)
            except (KeyError, TypeError):
                result.status, result.detail = FAILED, "%s 返回的数据没有字段 %s" % (value.source.operation, value.field)
                break
            if sent[name] is None:
                result.detail = "%s 没有可用的 %s，这一行没有发" % (value.source.operation, value.field)
                if not value.required:
                    del results[index]
                    gap = "没有可用的 %s，没验 %s" % (value.field, row.label)
                    results[origin].detail = "；".join(filter(None, (results[origin].detail, gap)))
                break
        else:
            try:
                reply = replies[index] = send(row.method, row.path, row.identity, sent, row.body)
            except (NoReply, ConnectionError, TimeoutError) as error:
                silent += 1
                result.detail = "没有得到响应：%s" % (error or type(error).__name__)
                if row.writes:  # 请求可能已经送到
                    doubtful = row
                continue
            silent = 0
            result.detail = judge(row, reply, sent)
            result.status = FAILED if result.detail else PASSED
            if row.writes and result.status == FAILED:  # 返回失败的写请求也可能改了一半
                doubtful = row
                result.detail = "%s 没有得到预期的拒绝，可能已经改了数据；%s" % (row.operation, result.detail)
            elif result.status == PASSED and row.kind in (QUERY, DETAIL) and _nothing(reply.data, row.expect.data):
                result.empty, result.detail = True, "返回 0 条，字段没验"
    return list(results.values())


def overall(results):
    statuses = {result.status for result in results}
    return FAILED if FAILED in statuses else INCOMPLETE if INCOMPLETE in statuses or not statuses else PASSED


TIERS = ("checked", "empty", "unsent", "refused", "auth")


def _tier(rows, sent, full):
    kinds = {row.kind for row in rows}
    if kinds <= REFUSALS:
        return "auth" if kinds <= AUTH_ONLY else "refused"
    business = [row for row in rows if row.kind not in REFUSALS and sent(row)]
    if not business:
        return "unsent"
    return "checked" if any(row.kind in (QUERY, DETAIL) and full(row) for row in business) else "empty"


def _by_operation(rows):
    operations = {}
    for row in rows:
        operations.setdefault(row.operation, []).append(row)
    return sorted(operations.items())


def coverage(rows):
    """按参数表最少能验到什么给接口分档，库里没有数据时也不会比这更少。

    checked 一定验到返回的字段；empty 可能只验到查不到或 0 条；unsent 可能一个业务请求都不发；
    refused 只验了参数错误被拒；auth 只验了未登录或无权限，不能算覆盖了接口。
    """
    tiers = {tier: [] for tier in TIERS}
    for operation, found in _by_operation(rows):
        tiers[_tier(found, lambda row: not any(isinstance(v, Pick) and not v.required for v in row.params.values()),
                    lambda row: not may_be_empty(row.expect.data))].append(operation)
    return tiers


def verified(rows, results):
    """按这次实际跑到的结果分档，档位同 coverage；有一项没通过的接口归到 unfinished。"""
    done = {id(result.row): result for result in results}
    tiers = {tier: [] for tier in (*TIERS, "unfinished")}
    for operation, found in _by_operation(rows):
        if any(id(row) in done and done[id(row)].status != PASSED for row in found):
            tiers["unfinished"].append(operation)
        else:
            tiers[_tier(found, lambda row: id(row) in done, lambda row: not done[id(row)].empty)].append(operation)
    return tiers
