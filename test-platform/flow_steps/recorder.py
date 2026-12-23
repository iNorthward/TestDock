"""步骤记录器：把一段执行拆成有编号、有耗时、有结果的步骤。

只依赖标准库，不含任何业务词，可整份移到别的平台。哪些异常算“未完成”由调用方传入。

- recorder.step(title)：一步。嵌套只记最外层；异常记下后原样抛出。
- recorder.section(rows, title, plan)：一次完整执行。有 plan 时，rows 先按名单排好“未执行”，
  走到哪步就更新哪步；没有 plan 时整段算一步。
- recorder.attribution()：当前应归属的步骤编号，任何线程都可调用。
- subs(rows, ...) / not_reached(...)：组装成展示用的结果列表。

有名单时，编号就是名单里的位置，所以中途失败后收尾步骤的编号仍与成功时一致。
"""

import threading
import time

NOT_REACHED = "前面的步骤未通过，本步未执行"
NOT_WALKED = "步骤已声明，但本次没有执行到"
INTERRUPTED = "执行中断，本步结果未知"
OUTSIDE = "步骤之外的操作"


def step_id(number):
    return "S%02d" % number


def _row(number, title, kind, detail):
    return {
        "stepId": step_id(number),
        "title": title,
        "kind": kind,
        "status": "incomplete",
        "ok": None,
        "detail": detail,
    }


def not_reached(titles, kind="step", start=1):
    """executed=False 只表示确定没有开始；执行过但结果未知的步骤没有这个标记。"""
    return [
        {**_row(start + offset, title, kind, NOT_REACHED), "executed": False} for offset, title in enumerate(titles)
    ]


def subs(rows, passed_detail="", label=None):
    """label(title) 可改写显示名；未执行的步骤没有 durationMs。"""
    result = []
    for row in rows:
        item = {
            "label": label(row["title"]) if label else row["title"],
            "ok": row["ok"],
            "status": row["status"],
            "detail": row.get("detail") or passed_detail,
            "kind": row["kind"],
            "stepId": row["stepId"],
        }
        if "durationMs" in row:
            item["durationMs"] = row["durationMs"]
        if row.get("executed") is False:
            item["executed"] = False
        result.append(item)
    return result


class StepRecorder:
    def __init__(self, unfinished, on_change=None):
        """unfinished(error) 为真表示结果未知或被中止，记 incomplete；否则记 failed。"""
        self.unfinished, self.on_change = unfinished, on_change
        self.lock = threading.RLock()
        self.count = 0  # 已分配的最大编号
        self.current = None  # 正在执行的最外层步骤；放在对象上，工作线程才看得到
        self.loose = []  # 不在 section 里直接调用 step 时的记录
        self.rows = None  # 当前 section 的记录
        self._plan = None  # 还没走到的名单行
        self._outside = None
        self._errors = []

    def step(self, title, kind="step"):
        return _Step(self, title, kind)

    def section(self, rows, title, plan=None, kind="step"):
        return _Section(self, rows, title, plan, kind)

    def attribution(self):
        with self.lock:
            if self.current is not None:
                return self.current["stepId"]
            return self._outside_id() if self._plan is not None else None

    # ---- 内部 ----
    def _next(self):
        self.count += 1
        return self.count

    def _outside_id(self):
        if self._outside is None:
            self._outside = self._next()
        return step_id(self._outside)

    def _claim(self, title, kind):
        for index, row in enumerate(self._plan or ()):
            if row["title"] == title:
                # 跳过的行留在名单结果里；同名步骤按先后逐个对应。
                del self._plan[index]
                return row
        row = _row(self._next(), title, kind, INTERRUPTED)
        self._insert(row)
        return row

    def _insert(self, row):
        """名单外的行放在第一条没走到的步骤之前，让人一眼看到断在哪。"""
        rows = self.loose if self.rows is None else self.rows
        waiting = {id(item) for item in self._plan or ()}
        at = next((index for index, item in enumerate(rows) if id(item) in waiting), len(rows))
        rows.insert(at, row)

    def _settle(self, row, error):
        if error is None:
            row.update(status="passed", ok=True)
            row.pop("detail", None)
            return
        self._errors.append(error)
        if not isinstance(error, Exception) or self.unfinished(error):
            row.update(status="incomplete", ok=None, detail=str(error) or type(error).__name__)
        else:
            row.update(status="failed", ok=False, detail=type(error).__name__ + ": " + str(error))

    def _changed(self):
        if self.on_change is not None and self.rows is not None:
            self.on_change()


class _Step:
    def __init__(self, recorder, title, kind):
        self.recorder, self.title, self.kind, self.row = recorder, title, kind, None

    def __enter__(self):
        recorder = self.recorder
        with recorder.lock:
            if recorder.current is not None:
                return self  # 嵌套：归最外层
            self.row = recorder._claim(self.title, self.kind)
            self.row["detail"] = INTERRUPTED
            self.row.pop("executed", None)
            recorder.current = self.row
        self.started = time.monotonic()
        try:
            recorder._changed()
        except BaseException as error:
            self.__exit__(type(error), error, None)
            raise
        return self

    def __exit__(self, kind, error, trace):
        recorder, row = self.recorder, self.row
        if row is None:
            return False
        with recorder.lock:
            row["durationMs"] = int(round((time.monotonic() - self.started) * 1000))
            recorder._settle(row, error)
            recorder.current = None
        if error is None:
            recorder._changed()
        return False


class _Section:
    def __init__(self, recorder, rows, title, plan, kind):
        self.recorder, self.rows, self.title, self.plan, self.kind = recorder, rows, title, plan, kind
        self.inner = None

    def __enter__(self):
        recorder = self.recorder
        with recorder.lock:
            self.owner = recorder.rows is None and recorder.current is None
            if self.owner:
                recorder.rows, recorder._errors, recorder._outside = self.rows, [], None
                if self.plan is not None:
                    self.rows.extend(not_reached(self.plan, self.kind, recorder.count + 1))
                    recorder.count += len(self.plan)
                    recorder._plan = list(self.rows)
        if not self.owner or self.plan is None:
            self.inner = recorder.step(self.title, self.kind)
            try:
                self.inner.__enter__()
            except BaseException:
                self._close()
                raise
        return self

    def __exit__(self, kind, error, trace):
        recorder = self.recorder
        try:
            if self.inner is not None:
                self.inner.__exit__(kind, error, trace)
            elif error is None:
                for row in recorder._plan:
                    row["detail"] = NOT_WALKED
            elif not any(seen is error for seen in recorder._errors):
                with recorder.lock:
                    recorder._outside_id()
                    row = _row(recorder._outside, OUTSIDE, self.kind, "")
                    recorder._settle(row, error)
                    recorder._insert(row)
        finally:
            self._close()
        return False

    def _close(self):
        recorder = self.recorder
        if self.owner:
            with recorder.lock:
                recorder.rows = recorder._plan = None
                recorder._errors = []
