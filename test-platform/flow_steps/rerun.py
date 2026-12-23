"""从运行历史重跑案例、按步骤读取留存报文的判断逻辑。

本模块不导入平台其他模块，也不认识任何业务：读历史、当前环境、案例目录、执行入口、
Pack 扩展与脱敏函数都由宿主通过 ``Host`` 传入，便于整体移植。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

CASE_MISSING = "CASE_MISSING"
ENVIRONMENT_MISMATCH = "ENVIRONMENT_MISMATCH"
UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"

MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_BYTES = 512 * 1024
MAX_EVIDENCE_REF = 512
_OMITTED = "（内容超过显示上限，已省略）"
_ITEM_FIELDS = ("sequence", "kind", "method", "path", "params", "request", "httpStatus", "response", "startedAt")
_BODY_FIELDS = ("path", "params", "request", "response")
_STEP = re.compile(r"S[0-9]{2,4}\Z")
_MAX_ID = 9223372036854775807
_REDACTED = "[redacted]"
_STOPPED = ("cancelled", "timed_out", "interrupted")
_RERUN_FIELDS = {"caseResultId", "requestId", "confirmLive", "acknowledgeUnknown"}
# 历史参数只能还原 Pack 自己的字段，不得覆盖执行控制字段。
_CONTROL_FIELDS = _RERUN_FIELDS | {"id", "mode", "suite", "background", "timeoutSeconds", "rerunOf"}


class RerunRejected(RuntimeError):
    """拒绝处理，``code`` 只使用接口约定的三个拒绝码，其余原因为 None。"""

    def __init__(self, status, reason, code=None):
        super().__init__(reason)
        self.status, self.reason, self.code = status, reason, code


@dataclass(frozen=True)
class Host:
    read_case_result: Callable[[int], Optional[dict]]
    # (案例编号, 环境名, 环境目标, 执行参数或 None) → 该环境内最近一条记录，跳过 settles_nothing 的；
    # 给出执行参数时只看参数完全相同的记录
    read_latest_result: Callable[[str, str, str, Optional[dict]], Optional[dict]]
    has_receipt: Callable[[str], bool]
    current_environment: Callable[[], dict]
    is_readonly: Callable[[], bool]
    live_enabled: Callable[[], bool]
    find_case: Callable[[str], Optional[dict]]
    build_options: Callable[[dict], dict]
    code_fingerprint: Callable[[], Optional[str]]
    run_case: Callable[..., dict]
    extensions: Callable[[], Iterable]
    artifact_root: Callable[[], Optional[Path]]
    redact: Callable[[object], object]
    encode: Callable[[object], bytes]
    # 案例还有没写进历史的执行时返回原因；平台没有提供时只看历史。
    unsettled: Callable[[str], Optional[str]] = lambda _case_id: None


def writes_data(case):
    """案例是否需要 LIVE 开关与确认；执行入口与重跑判断共用同一条规则。"""
    return case.get("mode") == "live" or bool(
        case.get("requires_write_opt_in") or case.get("requires_unscoped_write_opt_in")
    )


def safe_evidence_ref(value):
    """只接受产物根目录内的相对路径；其他值一律返回 None。"""
    if not isinstance(value, str) or not value or len(value) > MAX_EVIDENCE_REF:
        return None
    if "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    if any(part in ("", ".", "..") for part in value.split("/")):
        return None
    return value


def _plain(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _has_placeholder(value):
    if isinstance(value, dict):
        return any(_has_placeholder(key) or _has_placeholder(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_has_placeholder(item) for item in value)
    return isinstance(value, str) and _REDACTED in value.casefold()


def _identifier(value):
    if type(value) is int:
        parsed = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        parsed = int(value)
    else:
        parsed = 0
    if not 1 <= parsed <= _MAX_ID:
        raise ValueError("caseResultId 必须是正整数")
    return parsed


def _query(query, names):
    if set(query) != set(names) or any(len(values) != 1 for values in query.values()):
        raise ValueError("请求参数须且仅须包含：" + "、".join(names))
    return [query[name][0] for name in names]


def _record(host, identifier):
    record = host.read_case_result(identifier)
    if record is None:
        raise RerunRejected(404, "找不到这条案例记录")
    return record


def _environment(fields):
    name = fields.get("environment")
    if not isinstance(name, str) or not name:
        return None
    target = fields.get("environmentTarget")
    return {"name": name, "target": target if isinstance(target, str) else ""}


def _environment_text(value):
    if value is None:
        return "没有环境标记"
    return value["name"] + ("（%s）" % value["target"] if value["target"] else "")


def environment_text(fields):
    """把历史或当前的环境字段写成页面文字；各接口共用同一格式。"""
    return _environment_text(_environment(fields))


def _restore_options(host, case_id, metadata):
    """把历史参数还原成执行请求字段，并经当前 Pack 重新校验；有些参数的规则取决于是哪个案例。"""
    stored = metadata.get("executionOptions")
    if not isinstance(stored, dict):
        raise RerunRejected(409, "这次运行没有记录执行参数，无法用同样的参数重跑")
    if metadata.get("executionOptionsRedacted") or _has_placeholder(stored):
        raise RerunRejected(409, "历史参数含已遮盖的敏感内容，无法还原，请到案例页重新填写后执行")
    data = {}
    for options in stored.values():
        if not isinstance(options, dict) or set(options) & (_CONTROL_FIELDS | set(data)):
            raise RerunRejected(409, "这次运行记录的不是面板执行参数，无法用同样的参数重跑")
        data.update(options)
    try:
        rebuilt = host.build_options({**data, "id": case_id})
    except Exception as exc:
        raise RerunRejected(409, "历史参数没有通过当前校验：" + str(host.redact(str(exc)))) from exc
    if _plain(rebuilt) != stored:
        raise RerunRejected(409, "历史参数与当前执行参数格式不一致，无法用同样的参数重跑")
    return data


def _code_changed(host, metadata):
    before, now = metadata.get("codeFingerprint"), host.code_fingerprint()
    return before != now if before and now else None


def never_executed(row):
    """确定没有执行过：跳过的，或每一步都带 executed=false。"""
    subs = [sub for sub in row.get("subs") or [] if isinstance(sub, dict)]
    return row["status"] == "skipped" or bool(subs) and all(sub.get("executed") is False for sub in subs)


def _outcome_unknown(row):
    """这次运行是否可能留下结果不明的写入。确定没有执行过的不算；步骤未知但总状态失败的也算。"""
    subs = [sub for sub in row.get("subs") or [] if isinstance(sub, dict)]
    if row["status"] == "passed" or never_executed(row):
        return False
    return (
        row["status"] == "incomplete"
        or (row.get("executionMetadata") or {}).get("executionStatus") in _STOPPED
        or any(sub.get("status") == "incomplete" and sub.get("executed") is not False for sub in subs)
    )


def settles_nothing(row):
    """这次运行说明不了别的执行结果：没执行过；在准备步骤（kind=setup）就明确失败、业务步骤一步没走；

    或者是事后补写的明确结果，它可能早于历史里排在它前面的记录。
    """
    if (row.get("executionMetadata") or {}).get("recordedLate") and not _outcome_unknown(row):
        return True
    subs = [sub for sub in row.get("subs") or [] if isinstance(sub, dict)]
    return never_executed(row) or (
        bool(subs)
        and not _outcome_unknown(row)
        and all(sub.get("kind") == "setup" or sub.get("executed") is False for sub in subs)
    )


def _unknown_records(host, record, current):
    """所选记录、当前环境内最近一次、以及相同参数的最近一次记录中，结果不明的那些；只看写数据的案例。

    相同参数单独看：换一套参数跑通，不能说明原来那套参数留下的操作已有结果。
    """
    found = [("所选记录", record)]
    options = (record.get("executionMetadata") or {}).get("executionOptions")
    for name, wanted in (("最近一次", None), ("相同参数的最近一次", options)):
        if current is None or (name != "最近一次" and not isinstance(wanted, dict)):
            continue
        latest = host.read_latest_result(record["caseId"], current["name"], current["target"], wanted)
        if latest is not None and all(latest["caseResultId"] != row["caseResultId"] for _name, row in found):
            found.append((name, latest))
    return [(name, row) for name, row in found if _outcome_unknown(row)]


def _unknown_text(rows):
    return "、".join(
        "%s（记录 %s，%s）"
        % (name, row["caseResultId"], datetime.fromtimestamp(row["ts"]).strftime("%Y-%m-%d %H:%M:%S"))
        for name, row in rows
    )


def _evaluate(host, record, *, accepted=(), received=False):
    """返回 (判断结果, 拒绝或 None, 结果不明的记录编号)。每次都重新读取环境、案例与参数。

    accepted 是使用人已确认核对过的记录编号；None 表示全部确认。received 表示同一请求已经受理过，只会取回原结果。
    """
    metadata = record.get("executionMetadata") or {}
    case = host.find_case(record["caseId"])
    history, current = _environment(metadata), _environment(host.current_environment())
    needs_live = bool(case) and writes_data(case)
    # 先看有没有没写进历史的执行，再读历史；它可能会顺便补写。
    unsettled = host.unsettled(record["caseId"]) if needs_live and not received else None
    unknown = _unknown_records(host, record, current) if needs_live else []
    blocking = [] if accepted is None else [item for item in unknown if item[1]["caseResultId"] not in accepted]
    changed = _code_changed(host, metadata)
    result = {
        "allowed": True,
        "code": None,
        "caseId": record["caseId"],
        "requiresLive": needs_live,
        "needsAcknowledge": bool(unknown),
        "options": {},
        "codeChanged": changed,
        "environment": _environment_text(current),
        "reason": (
            "代码在这次运行之后改过，重跑使用现在的版本"
            if changed
            else "无法确认代码是否改过，重跑使用现在的版本"
            if changed is None
            else ""
        ),
    }
    rejection = None
    if case is None:
        rejection = RerunRejected(409, "案例 %s 已不存在，不能重跑" % record["caseId"], CASE_MISSING)
    elif current is None:
        rejection = RerunRejected(409, "当前项目没有环境标记，不能确认历史来自同一环境，不能重跑", ENVIRONMENT_MISMATCH)
    elif history != current:
        rejection = RerunRejected(
            409,
            "历史环境与当前环境不一致，不能重跑。历史：%s；当前：%s"
            % (_environment_text(history), _environment_text(current)),
            ENVIRONMENT_MISMATCH,
        )
    elif unsettled:
        rejection = RerunRejected(409, unsettled)
    else:
        try:
            result["options"] = _restore_options(host, record["caseId"], metadata)
        except RerunRejected as exc:
            rejection = exc
    if rejection is None and blocking:
        rejection = RerunRejected(
            409,
            "这个写数据的案例有运行没有跑完，操作结果不明：%s。请先核对原操作，确认后再重跑" % _unknown_text(blocking),
            UNKNOWN_OUTCOME,
        )
    return result, rejection, {item[1]["caseResultId"] for item in unknown}


def rerun_check(host, query):
    """只判断，不执行。只读环境与 LIVE 开关关闭也如实显示为不能重跑。"""
    identifier = _identifier(*_query(query, ("caseResultId",)))
    result, rejection, _unknown = _evaluate(host, _record(host, identifier))
    if rejection is None or rejection.code == UNKNOWN_OUTCOME:
        if host.is_readonly():
            rejection = RerunRejected(403, "只读环境不执行案例")
        elif result["requiresLive"] and not host.live_enabled():
            rejection = RerunRejected(409, "写数据的案例未开启执行：需要设置 PLATFORM_ALLOW_LIVE=1")
    if rejection is not None:
        result.update(allowed=False, code=rejection.code, reason=rejection.reason)
    return result


def rerun(host, body):
    """用历史参数经现有执行入口从头执行；LIVE、只读、互斥与去重都由该入口把关。"""
    if set(body) - _RERUN_FIELDS:
        raise ValueError("重跑只接受 caseResultId、requestId、confirmLive、acknowledgeUnknown")
    identifier = _identifier(body.get("caseResultId"))
    if not isinstance(body.get("requestId"), str) or not body["requestId"].strip():
        raise ValueError("重跑必须携带 requestId")
    acknowledged = body.get("acknowledgeUnknown", False)
    if type(acknowledged) is not bool:
        raise ValueError("acknowledgeUnknown 必须是布尔值")
    record = _record(host, identifier)
    # 同一 requestId 已受理过时只会取回原结果，不会再执行；不能让它自己留下的未完成记录挡住查询。
    received = host.has_receipt(body["requestId"])
    result, rejection, unknown = _evaluate(
        host, record, accepted=None if acknowledged or received else (), received=received
    )
    if rejection is not None:
        raise rejection
    # 确认只对当时已有的记录有效；排队期间新出现的不明结果仍要重新确认。
    accepted = unknown if acknowledged else ()

    def precheck():
        # 排队期间目录、环境或 Pack 可能变化；以真正执行前的这次判断为准。
        _result, late, _unknown = _evaluate(host, _record(host, identifier), accepted=accepted)
        if late is None:
            return None
        return {
            "id": record["caseId"],
            "ok": None,
            "status": "incomplete",
            "code": late.code,
            "error": late.reason + "（执行前重新判断，未执行）",
        }

    data = {**result["options"], "id": record["caseId"], "requestId": body["requestId"], "background": True}
    if "confirmLive" in body:
        data["confirmLive"] = body["confirmLive"]
    return host.run_case(data, metadata_extra={"rerunOf": identifier}, precheck=precheck)


def resolve_evidence(root, reference):
    """定位证据目录；解析符号链接后仍须位于产物根目录之内。"""
    reference = safe_evidence_ref(reference)
    if reference is None:
        raise RerunRejected(404, "这次运行没有留存步骤报文")
    if root is None:
        raise RerunRejected(404, "当前项目没有配置产物目录")
    try:
        base = Path(root).resolve()
        directory = (base / reference).resolve()
        inside = directory != base and directory.is_relative_to(base)
        present = inside and directory.is_dir()
    except (OSError, RuntimeError, ValueError):
        inside, present = True, False
    if not inside:
        raise RerunRejected(404, "步骤报文不在产物目录内，已拒绝读取")
    if not present:
        raise RerunRejected(404, "步骤报文所在目录已清理")
    return directory


def _limit(items, encode):
    """最多 50 条、合计 512 KiB。单条过大时保留请求概要，不让其余条目消失。"""
    kept, used, truncated = [], 2, len(items) > MAX_EVIDENCE_ITEMS
    for item in items[:MAX_EVIDENCE_ITEMS]:
        size = len(encode(item)) + 2
        if used + size > MAX_EVIDENCE_BYTES:
            truncated = True
            item = {
                key: _OMITTED if key in _BODY_FIELDS and len(encode(value)) > 256 else value
                for key, value in item.items()
            }
            size = len(encode(item)) + 2
            if used + size > MAX_EVIDENCE_BYTES:
                break
        kept.append(item)
        used += size
    return kept, truncated


def _step_id(step):
    if not isinstance(step, str) or not _STEP.fullmatch(step):
        raise ValueError("step 必须是 S01 这样的步骤编号")
    return step


def step_evidence(host, query):
    identifier, step = _query(query, ("caseResultId", "step"))
    identifier, step = _identifier(identifier), _step_id(step)
    return read_step_evidence(host, _record(host, identifier).get("evidenceRef"), step)


def read_step_evidence(host, directory_ref, step):
    """按报文目录引用读一步的报文；历史记录和执行中的任务共用，路径校验、脱敏和截断都在这里。"""
    _step_id(step)
    if not directory_ref:
        raise RerunRejected(404, "这次运行没有留存步骤报文")
    directory = resolve_evidence(host.artifact_root(), directory_ref)
    reader = next(
        (
            method
            for _pack, extension in host.extensions()
            for method in [getattr(extension, "step_evidence", None)]
            if callable(method)
        ),
        None,
    )
    if reader is None:
        raise RerunRejected(404, "当前项目没有提供步骤报文读取能力")
    try:
        payload = reader(directory, step)
    except FileNotFoundError as exc:
        raise RerunRejected(404, "步骤报文所在目录已清理") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise TypeError("step_evidence() 必须返回带 items 数组的对象")
    items = [host.redact({key: item.get(key) for key in _ITEM_FIELDS}) for item in payload["items"]]
    items, truncated = _limit(items, host.encode)
    return {"step": step, "items": items, "truncated": truncated, "skippedLines": int(payload.get("skippedLines") or 0)}
