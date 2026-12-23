"""/api/flows 下的接口。平台能力由宿主传入；没有登记流程的项目，这里的接口都不存在。"""
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import records, stepping

PREPARE_JOB = "flow-prepare"
_MOVING = {"start": ("starting", "running"), "stop": ("stopping", "stopped")}
_ENVIRONMENT_LOCK = threading.Lock()


class Refused(RuntimeError):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


@dataclass(frozen=True)
class Host:
    registry: Any
    find_case: Callable[[str], Optional[dict]]
    writes_data: Callable[[dict], bool]
    write_refusal: Callable[[], Optional[str]]  # 现在不允许写数据的原因：只读环境、没有打开写入开关
    get_job: Callable[[str], Optional[dict]]
    start_job: Callable[..., str]  # (kind, request_id, payload, operation)，operation(任务编号, 任务库)
    writing: Callable[[Optional[list]], Any]  # 占用资源的上下文管理器；没有资源名单时由宿主决定
    checkpoint: Callable[[], None]
    read_evidence: Callable[[str, str], dict]  # (报文目录, 步骤编号)
    redact: Callable[[Any], Any]
    # (流程编号名单, 执行编号或 None) 返回历史行，写法见 records；没有提供时页面不显示运行记录。
    history: Optional[Callable[[list, Optional[str]], list]] = None


def dispatch(host, handler, method, path, query, body=None):
    """处理了请求就返回 True。POST 的参数错误和请求编号冲突由宿主统一答复。"""
    action, names = _ROUTES.get((method, path), (None, ()))
    if action is None or host is None:
        return False
    try:
        data = action(host, body) if method == "POST" else action(host, query) if names is None else action(host, *_values(query, names))
    except Refused as error:
        handler._json(error.status, {"ok": False, "error": host.redact(error.reason)})
    except ValueError as error:
        if method == "POST":
            raise
        handler._json(400, {"ok": False, "error": host.redact(str(error))})
    else:
        handler._json(200, {"ok": True, "data": host.redact(data)})
    return True


def job_view(job):
    """准备任务的逐项进度存在任务的 subs 里，对外统一放在 progress.items。"""
    if not job or job.get("kind") != PREPARE_JOB:
        return job
    return {**job, "progress": {"items": (job.get("subs") or {}).get("items", [])}}


def _values(query, names):
    if set(query) != set(names) or any(len(values) != 1 for values in query.values()):
        raise ValueError("请求参数须且仅须包含：" + "、".join(names) if names else "这个接口不接受参数")
    return [query[name][0] for name in names]


def _fields(body, required, optional=()):
    if not set(required) <= set(body) <= {*required, *optional, "requestId"}:
        raise ValueError("请求须包含 %s，且只接受这些字段" % "、".join([*required, *("%s（可省）" % name for name in optional)]))


def _require_writable(host):
    reason = host.write_refusal()
    if reason:
        raise Refused(403, reason)


# ---- 目录与数据 ----
def _overview(host):
    view = host.registry.overview(host.find_case, host.writes_data)
    refusal = host.write_refusal()
    if refusal:
        for group in view["groups"]:
            for flow in group["flows"]:
                if flow["writes"] and not flow["blocked"]:
                    flow["blocked"] = refusal
    view["environment"] = _environment_view(host, view["environment"])
    return view


def _data(host, subject):
    return host.registry.data_status(subject)


def _prepare(host, body):
    _fields(body, ("subject", "confirmLive", "requestId"), ("items",))
    registry, subject, items = host.registry, body["subject"], body.get("items")
    if "items" in body:
        registry.selected(items)
    registry.subjects.require(subject)
    if body["confirmLive"] != subject:
        raise ValueError("准备数据会写入，须以 confirmLive 确认所选对象")

    def allowed():
        _require_writable(host)
        reason = registry.preparing_blocked()
        if reason:
            raise Refused(409, reason)

    def operation(job_id, store):
        allowed()  # 排队期间开关和环境可能变了
        with host.writing(registry.locks(subject)):
            return registry.prepare(subject, items, host.checkpoint, lambda rows: store.progress(
                job_id, lambda progress: progress.update(subs={"items": rows})))

    allowed()
    payload = {key: value for key, value in body.items() if key != "requestId"}
    return {"executionId": host.start_job(kind=PREPARE_JOB, request_id=body["requestId"], payload=payload,
                                          operation=operation)}


# ---- 逐步执行 ----
def _session(host, job):
    if not isinstance(job, str) or not job:
        raise ValueError("job 必须是任务编号")
    session = stepping.find(job)
    if session is None:
        raise Refused(404, "这个任务不存在、没有步骤，或已经结束")
    return session


def _live(host, job):
    if stepping.find(job) is None:
        record = host.get_job(job)
        if record and record["status"] == "queued":
            # 还在排队，会话没有建立；不能让页面以为已经结束。
            stepwise = (record["meta"].get("executionTarget") or {}).get("stepwise") is True
            return {"steps": [], "waiting": None, "stepwise": stepwise, "hasEvidence": False}
    return _session(host, job).view()


def _live_evidence(host, job, step):
    reference = _session(host, job).evidence_ref
    if not reference:
        raise Refused(404, "这次运行还没有留存步骤报文")
    return host.read_evidence(reference, step)


def _step(host, body):
    _fields(body, ("job", "action"), ("turn",))
    if body["action"] not in ("next", "rest"):
        raise ValueError("action 必须是 next 或 rest")
    session = _session(host, body["job"])
    try:
        session.advance(body["action"], body.get("turn"))
    except stepping.NotWaiting as error:
        raise Refused(409, str(error)) from error
    return session.view()


# ---- 运行记录 ----
def _records(host, query):
    if host.history is None:
        raise Refused(404, "没有提供运行记录")
    flows = list(host.registry.flows)
    if not query:
        return records.listing(host.registry, host.history(flows, None))
    number, = _values(query, ("id",))
    row = next(iter(host.history(flows, number)), None)
    if row is None:
        raise Refused(404, "没有这次执行的记录")
    return records.detail(host.registry, row)


# ---- 环境 ----
def _environment_view(host, view):
    """不允许写数据时，启停按钮也不可用。"""
    if view is not None and (view["canStart"] or view["canStop"]):
        reason = host.write_refusal()
        if reason:
            view = {**view, "canStart": False, "canStop": False,
                    "detail": "；".join(part for part in (view["detail"], reason) if part)}
    return view


def _environment(host):
    if host.registry.environment is None:
        raise Refused(404, "没有登记测试环境")
    return _environment_view(host, host.registry.environment_status())


def _switch(host, body):
    _fields(body, ("action", "confirm"))
    action, registry = body["action"], host.registry
    if action not in _MOVING:
        raise ValueError("action 必须是 start 或 stop")
    if body["confirm"] != action:
        raise ValueError("须以 confirm 确认同一个操作")
    if registry.environment is None:
        raise Refused(404, "没有登记测试环境")
    _require_writable(host)
    # 重复点只会看到当前状态，不会再启停一次。
    with _ENVIRONMENT_LOCK:
        view = registry.environment_status()
        if view["state"] in _MOVING[action]:
            return view
        if not view["canStart" if action == "start" else "canStop"]:
            raise Refused(409, "现在不能%s：%s" % ("启动" if action == "start" else "停止", view["detail"] or view["state"]))
        try:
            getattr(registry.environment, action)()
        except Exception as error:
            raise Refused(409, "%s没有成功：%s" % ("启动" if action == "start" else "停止", error)) from error
        return registry.environment_status()


_ROUTES = {  # (方法, 路径): (处理函数, GET 的参数名；None 表示自己检查)
    ("GET", "/api/flows"): (_overview, ()),
    ("GET", "/api/flows/data"): (_data, ("subject",)),
    ("POST", "/api/flows/prepare"): (_prepare, ()),
    ("GET", "/api/flows/live"): (_live, ("job",)),
    ("GET", "/api/flows/live-evidence"): (_live_evidence, ("job", "step")),
    ("POST", "/api/flows/step"): (_step, ()),
    ("GET", "/api/flows/records"): (_records, None),
    ("GET", "/api/flows/environment"): (_environment, ()),
    ("POST", "/api/flows/environment"): (_switch, ()),
}
