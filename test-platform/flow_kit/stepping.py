"""逐步执行与实时显示。

宿主执行任务时用 ``session(...)`` 建立会话，执行代码用 ``current()`` 取得；页面的请求按任务编号
用 ``find(...)`` 找到同一个会话。任务结束后会话即移除。
"""
import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar

_CURRENT = ContextVar("flow_stepping_session", default=None)
_SESSIONS = {}
_LOCK = threading.Lock()
_POLL_SECONDS = 0.25


class NotWaiting(RuntimeError):
    """没有步骤在等，或者等的已经不是页面上看到的那一步。"""


class Session:
    def __init__(self, stepwise=False, checkpoint=lambda: None, controlled=lambda: True):
        """checkpoint() 在取消或超时时抛异常；controlled() 为假表示正在收尾，此时不停。"""
        self._checkpoint, self._controlled = checkpoint, controlled
        self._condition = threading.Condition()
        self._stepwise, self._waiting, self._turn = stepwise, None, 0
        self._rows, self._evidence = [], None

    # ---- 执行线程调用 ----
    def before_step(self, title, kind="step"):
        if kind != "step" or not self._controlled():
            return
        with self._condition:
            if not self._stepwise:
                return
            self._turn += 1
            turn = self._turn
            self._waiting = {"title": title, "turn": turn}
        try:
            while True:
                self._checkpoint()
                with self._condition:
                    if self._waiting is None:
                        return
                    self._condition.wait(_POLL_SECONDS)
        finally:
            with self._condition:
                self._waiting = None

    def changed(self, rows):
        """按 stepId 合并。只影响显示，出错只记日志，不能让流程失败。"""
        try:
            rows = [dict(row) for row in rows]
            for row in rows:
                row.setdefault("label", row.pop("title", ""))
            fresh = {row["stepId"] for row in rows}
            with self._condition:
                at = next((index for index, row in enumerate(self._rows) if row["stepId"] in fresh), len(self._rows))
                kept = [row for row in self._rows[at:] if row["stepId"] not in fresh]
                self._rows = self._rows[:at] + rows + kept
        except Exception:
            logging.getLogger(__name__).exception("实时步骤没有更新")

    def evidence(self, ref):
        self._evidence = ref

    # ---- 页面请求调用 ----
    @property
    def evidence_ref(self):
        return self._evidence

    def advance(self, action, turn=None):
        """next 放行当前这一步；rest 连后面的也不再停。同一步只能放行一次。"""
        with self._condition:
            if self._waiting is None:
                raise NotWaiting("现在没有步骤在等")
            if turn is not None and turn != self._waiting["turn"]:
                raise NotWaiting("这一步已经放行，页面显示的不是最新状态")
            if action == "rest":
                self._stepwise = False
            self._waiting = None
            self._condition.notify_all()

    def view(self):
        with self._condition:
            return {"steps": [_live(row) for row in self._rows], "waiting": dict(self._waiting) if self._waiting else None,
                    "stepwise": self._stepwise, "hasEvidence": bool(self._evidence)}


def _live(row):
    """记录里“结果未知”“未执行”的说明是给中断后的历史看的，执行途中不显示。"""
    row = dict(row)
    running = row.get("status") == "incomplete" and row.get("executed") is not False and "durationMs" not in row
    if running:
        row["running"] = True
    if running or row.get("executed") is False:
        row["detail"] = ""
    return row


def current():
    return _CURRENT.get()


def find(job_id):
    with _LOCK:
        return _SESSIONS.get(job_id)


@contextmanager
def session(job_id, **options):
    created = Session(**options)
    with _LOCK:
        if job_id in _SESSIONS:
            raise RuntimeError("任务 %s 已经有会话" % job_id)
        _SESSIONS[job_id] = created
    token = _CURRENT.set(created)
    try:
        yield created
    finally:
        _CURRENT.reset(token)
        with _LOCK:
            _SESSIONS.pop(job_id, None)
