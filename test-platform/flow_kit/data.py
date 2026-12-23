"""数据准备项：排依赖顺序、逐项检查、缺什么补什么。"""
from . import host
from .model import Missing, Ready


class NotReady(RuntimeError):
    """这项数据没有准备好；status 与准备结果里的状态一致。"""

    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


def in_order(items, wanted, owner="数据项"):
    """返回 wanted 及其全部依赖，被依赖的在前。引用不存在或循环依赖时报错。"""
    result, path = [], []

    def visit(name, asker):
        if name not in items:
            raise ValueError("%s 需要的数据项不存在：%s" % (asker, name))
        if name in path:
            raise ValueError("数据项循环依赖：" + " → ".join(path[path.index(name):] + [name]))
        if name in result:
            return
        path.append(name)
        for need in items[name].needs:
            visit(need, "数据项 " + name)
        path.pop()
        result.append(name)

    for name in wanted:
        visit(name, owner)
    return [items[name] for name in result]


def inspect(item, subject):
    """返回 (状态, 说明)。检查出错是 unknown，不能当成缺少去补。"""
    try:
        found = item.check(subject)
    except BaseException as error:
        if host.is_signal(error):
            raise
        return "unknown", "查不到：%s" % (error or type(error).__name__)
    if isinstance(found, Ready):
        return "ready", found.detail
    if isinstance(found, Missing):
        return "missing", found.detail
    return "unknown", "检查没有返回 Ready 或 Missing"


def ensure(item, subject):
    """已具备就跳过，缺少就准备并再查一次。返回 (状态, 说明)；没准备好时抛 NotReady，准备动作自己的异常原样抛出。"""
    status, detail = inspect(item, subject)
    if status == "ready":
        return "ready", detail or "已具备"
    if status == "unknown":
        raise NotReady("unknown", detail + "；没有自动准备")
    if item.prepare is None:
        raise NotReady("missing", (detail or "缺少") + "；这一项不能自动准备" + ("：" + item.help if item.help else ""))
    said = item.prepare(subject)
    status, detail = inspect(item, subject)
    if status != "ready":
        raise NotReady("unknown" if status == "unknown" else "failed", "已执行准备，再查仍没有具备：" + detail)
    return "done", said if isinstance(said, str) and said else detail or "已准备"


def prepare_all(items, subject, checkpoint, on_change):
    """逐项准备。某项没准备好时，依赖它的不做，其余继续；取消时把已有进度挂在信号上抛出。"""
    rows = [{"id": item.id, "name": item.name, "status": "pending", "detail": ""} for item in items]
    state = {row["id"]: row for row in rows}
    names = {item.id: item.name for item in items}

    def update(row, status, detail=""):
        row.update(status=status, detail=detail)
        on_change([dict(value) for value in rows])

    try:
        for item, row in zip(items, rows):
            checkpoint()
            lacking = [names[need] for need in item.needs if state[need]["status"] not in ("ready", "done")]
            if lacking:
                update(row, "skipped", "没有执行，需要的数据没有准备好：" + "、".join(lacking))
                continue
            update(row, "running")
            try:
                update(row, *ensure(item, subject))
            except NotReady as error:
                update(row, error.status, str(error))
            except Exception as error:
                if host.is_signal(error):
                    raise
                if host.is_incomplete(error):
                    update(row, "incomplete", str(error))
                else:
                    update(row, "failed", "%s: %s" % (type(error).__name__, error))
    except BaseException as error:
        for row in rows:
            if row["status"] == "running":
                row.update(status="unknown", detail="准备途中停止，结果未知")
            elif row["status"] == "pending":
                row.update(status="skipped", detail="已停止，没有执行")
        error.partial_result = {"ok": None, "status": "incomplete", "items": rows}
        raise
    return summary(rows)


def summary(rows):
    statuses = {row["status"] for row in rows}
    if statuses <= {"ready", "done"}:
        return {"ok": True, "status": "passed", "items": rows}
    if "failed" in statuses:
        return {"ok": False, "status": "failed", "items": rows}
    return {"ok": None, "status": "incomplete", "items": rows}
