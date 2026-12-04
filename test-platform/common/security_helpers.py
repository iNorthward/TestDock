# -*- coding: utf-8 -*-
"""异常与安全（E 系列）—— 跨模块复用的拒绝 / 越权 / 注入断言。

项目策略由 Pack 提供。

收敛各 *_cases.py 里重复的
    ok = is_reject(d) or d.get("code") == 401
    detail = "已拒绝 code=… msg=…" / "⚠️意外成功 …"
这段逻辑，并提供注入 payload 全集、水平越权断言。

用法：
    from security_helpers import (
        assert_rejected, assert_unauthorized, sub_reject,
        INJECTION_STRINGS, PAGE_ABUSE_PARAMS, assert_no_cross_user_leak,
    )
"""

from __future__ import annotations

import os

from error_contract import classify_response, expectation_args, get_error_contract, judge_error  # noqa: F401  classify_response 供案例复用
from response_envelope import get_response_envelope


UNSCOPED_WRITE_OPT_IN = "PLATFORM_ENABLE_UNSCOPED_WRITE_CASE"
WRITE_CASE_OPT_IN = "PLATFORM_ENABLE_WRITE_CASE"


def parse_isolated_id(raw_value, *, minimum=2):
    """Parse an explicitly configured positive fixture ID and reject reserved low IDs.

    String comparisons are insufficient here: values such as ``"0001"`` resolve
    to the same database key as ``"1"`` and must receive the same rejection.
    """
    if isinstance(raw_value, bool) or raw_value is None:
        return None
    value = str(raw_value).strip()
    if not value or not value.isascii() or not value.isdigit():
        return None
    parsed = int(value)
    return parsed if parsed >= int(minimum) else None


def guard_unscoped_write(case_id, action="写请求"):
    """Fail closed unless this exact unscoped write case is explicitly enabled."""
    if os.environ.get(UNSCOPED_WRITE_OPT_IN) == case_id:
        return None
    return {
        "label": case_id,
        "ok": None,
        "status": "incomplete",
        "detail": (
            f"未执行：无资源标识的{action}可能扩大影响范围；仅在一次性隔离环境设置 "
            f"{UNSCOPED_WRITE_OPT_IN}={case_id} 后执行"
        ),
    }


def guard_write_case(case_id, reason="该用例可能产生持久化副作用"):
    """Require exact-case opt-in for a scoped but persistent test write."""
    if os.environ.get(WRITE_CASE_OPT_IN) == case_id:
        return None
    return {
        "label": case_id,
        "ok": None,
        "status": "incomplete",
        "detail": (f"未执行：{reason}；仅在隔离测试环境设置 {WRITE_CASE_OPT_IN}={case_id} 后执行"),
    }


def is_ok(d) -> bool:
    envelope = get_response_envelope()
    return bool(envelope and envelope.is_ok(d))


def is_reject(d, code=None) -> bool:
    """Use the selected envelope's explicit business-rejection semantics."""
    envelope = get_response_envelope()
    return bool(envelope and envelope.is_reject(d, code))


def _msg(d) -> str:
    envelope = get_response_envelope()
    return envelope.message(d) if envelope else ""


# ---------------------------------------------------------------------------
# 拒绝断言（返回 (ok, detail)，与现有 runner 的 detail 文案保持一致）
# ---------------------------------------------------------------------------
def assert_rejected(d, *, code=None, http_status=None):
    """断言请求被拒绝。

    - code：期望的业务错误码（能确定时必须传，规范要求断言具体码）。
    - http_status：透传的 HTTP 状态码（如 401），任一命中即算拒绝。
    返回 (ok, detail)。
    """
    rejected = is_reject(d)
    if (
        http_status is not None
        and isinstance(d, dict)
        and not is_ok(d)
        and _numeric_code(_business_code(d)) == _numeric_code(http_status)
        and _numeric_code(http_status) is not None
    ):
        rejected = True
    if not rejected:
        envelope = get_response_envelope()
        data = str(envelope.data(d) if envelope else d)[:40]
        return False, f"⚠️意外成功（疑似缺校验） data={data}"
    if code is not None and isinstance(d, dict):
        expected = _numeric_code(code)
        actual = _numeric_code(_business_code(d))
        matched = actual == expected if expected is not None and actual is not None else _business_code(d) == code
        if not matched:
            return False, f"已拒绝但码不符 期望={code} 实际={_business_code(d)} msg={_msg(d)}"
    return True, f"已拒绝 code={_business_code(d)} msg={_msg(d)}"


_AUTH_REJECT_CODES = frozenset({401, 403})
_PROJECT_AUTH_CODES: frozenset = frozenset()


def register_auth_reject_codes(codes):
    """Pack 声明本项目表示「未认证 / 无权限」的业务码（如 HTTP 401 配 body code 40100）。

    只扩充 body 业务码的认定范围；HTTP 状态仍只认 401/403。返回之前的声明，便于测试恢复。
    """
    global _PROJECT_AUTH_CODES
    previous = _PROJECT_AUTH_CODES
    _PROJECT_AUTH_CODES = frozenset(codes or ())
    return previous


def _is_auth_code(value) -> bool:
    numeric = _numeric_code(value)
    if numeric in _AUTH_REJECT_CODES:
        return True
    return any(codes_equal(value, declared) for declared in _PROJECT_AUTH_CODES)


def _numeric_code(value):
    """Normalize a response or HTTP code through the active envelope adapter."""
    envelope = get_response_envelope()
    return envelope.normalize_code(value) if envelope else None


def _business_code(response):
    envelope = get_response_envelope()
    return envelope.business_code(response) if envelope else None


def codes_equal(actual, expected) -> bool:
    """Compare envelope codes allowing int/digit-string equivalence."""
    left, right = _numeric_code(actual), _numeric_code(expected)
    if left is not None and right is not None:
        return left == right
    return actual == expected


def code_in(actual, expected_codes) -> bool:
    """Membership check for expected business codes with int/string normalization."""
    if expected_codes is None:
        return False
    return any(codes_equal(actual, expected) for expected in expected_codes)


def _is_explicit_auth_reject(d, http_status=None):
    """Only 401/403 proves an authorization decision; 400/404/5xx do not."""
    if not isinstance(d, dict) or is_ok(d):
        return False

    status = _numeric_code(http_status)
    if status is not None:
        if status == 0 or (400 <= status <= 599 and status not in _AUTH_REJECT_CODES):
            return False
        if status in _AUTH_REJECT_CODES:
            # An HTTP auth status is evidence only when the envelope does not
            # contradict it. Transport/other business codes can accompany a
            # gateway response and must not turn an unrelated failure green.
            body_code = _numeric_code(_business_code(d))
            if body_code is not None and not _is_auth_code(_business_code(d)):
                return False
            return True

    return _is_auth_code(_business_code(d))


def assert_unauthorized(d, *, http_status=None):
    """断言未授权/坏 token 被拦。

    Pack 声明了 error_contract 且调用方给出 HTTP 状态时，按契约判定类别为 unauthenticated / forbidden；
    契约覆盖不到该响应（未分类）时退回下面的旧规则，已用 register_auth_reject_codes 的 Pack 不受影响。

    旧规则：HTTP 状态只认 401/403；body 业务码认 401/403 以及 Pack 用 register_auth_reject_codes
    声明的项目码。400/404/5xx 与其他业务失败不算认证生效。
    """
    if http_status is not None and get_error_contract() is not None:
        ok, detail, result = judge_error(http_status, d, AUTH_REJECT_CATEGORIES)
        if ok is not None:
            return ok, detail
        if result.outcome == "transport":
            return False, detail
    ok = _is_explicit_auth_reject(d, http_status=http_status)
    code = _business_code(d)
    status = _numeric_code(http_status)
    status_detail = f" http={status}" if status is not None else ""
    return ok, f"code={code}{status_detail} msg={_msg(d)}"


# ---------------------------------------------------------------------------
# 分层错误契约（error_contract）：按期望类别判定拒绝
# ---------------------------------------------------------------------------
AUTH_REJECT_CATEGORIES = ("unauthenticated", "forbidden")


def assert_error_category(d, *, http_status, categories, layers=None, allow_success=None, contract_required=True):
    """按 Pack 的 error_contract 判定拒绝类别。返回 (ok, detail)，ok 可能为 None（无法判定）。

    命中期望类别 → True；意外成功、类别或层不符、5xx、泄露堆栈 → False；
    传输未完成、契约未声明、失败响应不在契约内 → None（案例按 incomplete 处理）。
    """
    ok, detail, _ = judge_error(
        http_status,
        d,
        categories,
        layers=layers,
        allow_success=allow_success,
        contract_required=contract_required,
    )
    return ok, detail


def sub_error_category(case_id, d, *, http_status, categories, label=None, **options):
    """产出一个 subs 条目；无法判定时为 incomplete（ok=None）。"""
    ok, detail = assert_error_category(d, http_status=http_status, categories=categories, **options)
    sub = {"label": label or case_id, "ok": ok, "detail": detail}
    if ok is None:
        sub["status"] = "incomplete"
    return sub


def sub_error_expect(case_id, d, *, http_status, expect, label=None):
    """按候选的 errorExpect 字段判定（gen_e_series_candidates.py 输出的 categories / layers / allowSuccess）。"""
    return sub_error_category(case_id, d, http_status=http_status, label=label, **expectation_args(expect))


def sub_reject(case_id, d, *, code=None, http_status=None, label=None):
    """直接产出一个 subs 条目（runner 常用返回 [sub_reject(...)]）。"""
    ok, detail = assert_rejected(d, code=code, http_status=http_status)
    return {"label": label or case_id, "ok": ok, "detail": detail}


def sub_unauthorized(case_id, d, *, http_status=None, label=None):
    ok, detail = assert_unauthorized(d, http_status=http_status)
    return {"label": label or case_id, "ok": ok, "detail": detail}


# ---------------------------------------------------------------------------
# 注入 / 健壮性 payload 全集（docs/guides/候选案例生成规则.md「E 异常与安全」）
# ---------------------------------------------------------------------------
# keyword / 模糊字段注入：SQL 注入、通配符、XSS、超长串、emoji
INJECTION_STRINGS = [
    "' OR '1'='1",
    "'; DROP TABLE project_entity; --",
    "%",  # LIKE 通配符不得被当模式导致全量命中
    "_",
    "<script>alert(1)</script>",
    "😀🚀",
    "a" * 512,  # 超长串
]

# 分页越界参数（current/size 的非法组合）
PAGE_ABUSE_PARAMS = [
    {"current": 0, "size": 10},
    {"current": -1, "size": 10},
    {"current": 999999, "size": 10},
    {"current": 1, "size": 0},
    {"current": 1, "size": -1},
]

# size 超大：不得全量拉表
PAGE_SIZE_ABUSE = {"current": 1, "size": 10000}


def page_abuse_params(page_param="current", size_param="size"):
    """按项目的分页参数名生成越界组合；参数名与 Pack candidate_profile 的声明保持一致。"""
    return [
        {page_param: 0, size_param: 10},
        {page_param: -1, size_param: 10},
        {page_param: 999999, size_param: 10},
        {page_param: 1, size_param: 0},
        {page_param: 1, size_param: -1},
    ]


def page_size_abuse(page_param="current", size_param="size", size=10000):
    """超大每页条数探针；服务端应截断到上限或拒绝。"""
    return {page_param: 1, size_param: size}


def assert_injection_safe(d, *, records=None, max_records=None):
    """注入字符串的响应必须安全：不得 5xx、不得 SQL 报错、`%`/`_` 不得全量命中。

    - d：响应体（success 可 true 但结果应为空/受控，或明确业务拒绝）。
    - records / max_records：给定时校验命中条数未爆表（防 `%` 通配符全量命中）。
    返回 (ok, detail)。
    """
    code = _business_code(d)
    numeric_code = _numeric_code(code)
    if (
        not isinstance(d, dict)
        or d.get("_transport_error") is True
        or d.get("_parse_error") is True
        or numeric_code == 0
    ):
        return False, "响应缺失或请求未到达服务端，无法确认注入安全"
    msg = _msg(d).lower()
    if any(k in msg for k in ("sql", "syntax", "sqlexception", "jdbc")):
        return False, f"响应疑似泄露 SQL 错误：msg={_msg(d)}"
    if numeric_code is not None and 500 <= numeric_code < 600:
        return False, f"注入触发 5xx code={code}"
    if records is not None and max_records is not None and len(records) > max_records:
        return False, f"疑似通配符全量命中 records={len(records)} > {max_records}"
    return True, "注入被安全处理（无 5xx / 无 SQL 报错 / 未全量命中）"


# 分页壳上的元数据。没有 records、也没有目标 id 时视为空页，而不是一条业务记录。
_PAGE_META = frozenset({"total", "current", "size", "pages"})


def _records_from_data(data, id_field, records_field="records"):
    """把 data 收成待扫描记录。null 视为没有记录；无法识别时返回 None。"""
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if records_field in data:
            recs = data.get(records_field)
            return [] if recs is None else recs
        if _PAGE_META.intersection(data) and id_field not in data:
            return []
        return [data]
    return None


# ---------------------------------------------------------------------------
# 水平越权断言（docs/guides/候选案例生成规则.md「E 异常与安全」，自助端最高优先级）
# ---------------------------------------------------------------------------
def assert_no_cross_user_leak(
    d,
    victim_id,
    *,
    id_field="userId",
    records=None,
    http_status=None,
    records_field="records",
):
    """用户 A 的 token 传用户 B 的资源 id：要么被拒，要么结果里绝不含 B 的数据。

    records_field：分页响应里记录数组的字段名，与 Pack 的分页约定一致（缺省 records）。

    - d：A token 携带 B 资源 id 的响应。
    - victim_id：B 的资源标识（userId / 订单 id 等）。
    - records：显式传入结果列表；不传则从 d.data.records、列表或单对象取。
      ``data`` 为 null、或 ``records`` 为 null，视为没有记录。
    成功响应里每条记录都必须带 ``id_field``，缺字段不能当成「属于当前用户」。
    拒绝响应只有明确 401/403 才能证明鉴权拦截；若 body 里仍带有对方记录，同样判泄露。
    若调用方保留了 HTTP 状态，可通过 ``http_status`` 传入以排除路由/服务端错误。
    返回 (ok, detail)。
    """
    if not isinstance(d, dict):
        return False, "响应不是对象，无法确认越权已被拒绝"
    if records is None:
        envelope = get_response_envelope()
        records = _records_from_data(envelope.data(d) if envelope else None, id_field, records_field)
    shape_ok = isinstance(records, list) and all(isinstance(r, dict) for r in records)
    if not shape_ok:
        if not is_ok(d) and not _is_explicit_auth_reject(d, http_status=http_status):
            return False, "响应缺少明确 401/403 拒绝标记，无法确认越权已被拒绝"
        return False, "响应数据结构无法校验用户归属"
    leaked = [r for r in records if id_field in r and str(r.get(id_field)) == str(victim_id)]
    if leaked:
        return False, f"泄露 {len(leaked)} 条他人（{id_field}={victim_id}）数据"
    if is_ok(d):
        missing = sum(1 for r in records if id_field not in r)
        if missing:
            return False, f"有 {missing} 条记录缺少 {id_field}，无法确认用户归属"
        return True, "未泄露他人数据（结果均归属当前 token）"
    if _is_explicit_auth_reject(d, http_status=http_status):
        return True, f"越权被拒 code={_business_code(d)}"
    return False, "响应缺少明确 401/403 拒绝标记，无法确认越权已被拒绝"
