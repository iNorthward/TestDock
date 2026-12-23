"""把一个项目的登记收在一起：校验、目录、参数、数据准备和执行。"""
import importlib
import logging
import pkgutil
from contextlib import ExitStack

from . import data as preparation
from . import host, stepping
from .model import Adopted, DataItem, Flow, Review, Subjects
from .recorder import StepRecorder, not_reached, subs

log = logging.getLogger(__name__)


def discover(package):
    """导入包下所有模块，按文件名顺序收集各自的 FLOWS 列表。"""
    root = importlib.import_module(package)
    flows, owners = [], {}
    for name in sorted(info.name for info in pkgutil.iter_modules(root.__path__)):
        for flow in getattr(importlib.import_module(package + "." + name), "FLOWS", ()):
            if flow.id in owners:
                raise ValueError("流程编号重复：%s（%s 和 %s）" % (flow.id, owners[flow.id], name))
            owners[flow.id] = name
            flows.append(flow)
    return flows


def _index(rows, kinds, label):
    result = {}
    for row in rows:
        if not isinstance(row, kinds):
            raise ValueError("%s登记的类型不对：%r" % (label, row))
        if row.id in result:
            raise ValueError("%s编号重复：%s" % (label, row.id))
        result[row.id] = row
    return result


class Registry:
    def __init__(self, flows, data, subjects, environment=None, open_context=None, prepare_locks=None, isolated=None):
        self.flows, self.data = _index(flows, (Flow, Adopted), "流程"), _index(data, DataItem, "数据项")
        if not isinstance(subjects, Subjects):
            raise ValueError("subjects 必须是 Subjects")
        if open_context is None and any(isinstance(flow, Flow) for flow in self.flows.values()):
            raise ValueError("登记了 Flow 就必须提供 open_context")
        self.subjects, self.environment = subjects, environment
        self.open_context, self.prepare_locks, self.isolated = open_context, prepare_locks, isolated
        preparation.in_order(self.data, self.data)
        for flow in self.flows.values():
            preparation.in_order(self.data, flow.needs, "流程 " + flow.id)

    # ---- 参数 ----
    def options(self, body):
        """body 含案例编号 id 和 flow；返回写进历史的规范参数。"""
        if "flow" not in body:
            return None
        flow, given = self.flows.get(body.get("id")), body["flow"]
        if flow is None:
            raise ValueError("这个案例没有登记为流程，不接受 flow 参数")
        if not isinstance(given, dict) or not {"subject"} <= set(given) <= {"subject", "params"}:
            raise ValueError("flow 只接受 subject 和 params")
        params = given.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("flow.params 必须是对象")
        extra = set(params) - {param.key for param in flow.params}
        if extra:
            raise ValueError("流程没有这些参数：" + "、".join(sorted(map(str, extra))))
        parsed = {param.key: param.parse(params.get(param.key, param.default)) for param in flow.params}
        return {"subject": self.subjects.require(given["subject"]), "params": parsed}

    # ---- 目录 ----
    def catalog(self, suite):
        """Flow 对应的案例目录行；接入的已有案例本来就在目录里，不重复生成。"""
        rows = []
        for flow in self.flows.values():
            if isinstance(flow, Flow):
                row = {"id": flow.id, "suite": suite, "group": flow.group, "desc": flow.name, "flow": True,
                       "mode": "live" if flow.writes else "safe",
                       "expected": flow.summary or "依次通过：" + "、".join(flow.titles)}
                if flow.timeout is not None:
                    row["timeoutSeconds"] = flow.timeout
                rows.append(row)
        return rows

    def _isolation_gap(self):
        """登记了 isolated 就只在它确认时写数据；查不出来按没有确认处理。"""
        if self.isolated is None:
            return None
        try:
            confirmed = self.isolated() is True
        except Exception as error:
            if host.is_signal(error):
                raise
            return "确认不了当前是不是一次性隔离环境：%s" % error
        return None if confirmed else "会写数据，只能在一次性隔离环境里执行"

    def _capabilities(self):
        if self.environment is None:
            return {}, "没有登记测试环境"
        try:
            return dict(self.environment.capabilities()), None
        except Exception as error:
            if host.is_signal(error):
                raise
            return {}, "查不到测试环境的能力：%s" % error

    def _blocked(self, flow, capabilities, trouble, isolation):
        reasons = [isolation] if isolation and isinstance(flow, Flow) and flow.writes else []
        for need in flow.requires:
            reason = trouble or capabilities.get(need, "当前环境没有提供“%s”" % need)
            if reason and reason not in reasons:
                reasons.append(reason)
        return "；".join(reasons) or None

    def blocked(self, case_id):
        """现在不能执行的原因，可以执行时为 None。"""
        flow = self.flows[case_id]
        return self._blocked(flow, *(self._capabilities() if flow.requires else ({}, None)), self._isolation_gap())

    def preparing_blocked(self):
        return self._isolation_gap()

    def overview(self, find_case=lambda _case_id: None, writes=lambda _case: True):
        """find_case 和 writes 用来补上已有案例的名称和是否写数据。"""
        capabilities, trouble = self._capabilities()
        isolation = self._isolation_gap()
        groups = {}
        for flow in self.flows.values():
            view = {"id": flow.id, "name": flow.name, "summary": flow.summary, "group": flow.group,
                    "needs": [{"id": need, "name": self.data[need].name} for need in flow.needs],
                    "params": [param.view() for param in flow.params], "steps": flow.titles,
                    "blocked": self._blocked(flow, capabilities, trouble, isolation)}
            if isinstance(flow, Flow):
                view["writes"] = flow.writes
            else:
                case = find_case(flow.id)
                view.update(name=flow.name or (case or {}).get("desc") or flow.id, writes=writes(case) if case else True)
                if case is None:
                    view["blocked"] = "案例 %s 不在当前目录里" % flow.id
            groups.setdefault(flow.group, []).append(view)
        return {"subject": self._subject_view(),
                "groups": [{"name": name, "flows": flows} for name, flows in groups.items()],
                "environment": self.environment_status()}

    def _subject_view(self):
        view = {"label": self.subjects.label, "default": None, "items": []}
        try:
            view["items"] = self.subjects.rows()
            default = self.subjects.default() if self.subjects.default else None
            if any(row["id"] == default for row in view["items"]):
                view["default"] = default
        except Exception as error:
            view["error"] = "查不到%s：%s" % (self.subjects.label, error)
        return view

    def environment_status(self):
        if self.environment is None:
            return None
        base = {"name": "测试环境", "state": "failed", "detail": "", "url": None, "here": False,
                "canStart": False, "canStop": False, "log": []}
        try:
            return {**base, **self.environment.status()}
        except Exception as error:
            return {**base, "detail": "查不到环境状态：%s" % error}

    # ---- 数据 ----
    def data_status(self, subject):
        self.subjects.require(subject)
        rows = []
        for item in preparation.in_order(self.data, self.data):
            status, detail = preparation.inspect(item, subject)
            rows.append({"id": item.id, "name": item.name, "status": status, "detail": detail,
                         "needs": list(item.needs), "preparable": item.prepare is not None, "help": item.help})
        return {"subject": subject, "items": rows}

    def selected(self, items=None):
        """要准备的数据项，含它们依赖的。"""
        if items is not None and (not isinstance(items, list) or not items
                                  or any(not isinstance(item, str) for item in items)):
            raise ValueError("items 必须是数据项编号的非空数组")
        return preparation.in_order(self.data, self.data if items is None else items, "本次准备")

    def prepare(self, subject, items=None, checkpoint=None, on_change=lambda rows: None):
        self.subjects.require(subject)
        return preparation.prepare_all(self.selected(items), subject, checkpoint or host.checkpoint, on_change)

    def locks(self, subject):
        """准备数据和执行流程占用的资源；没有登记时返回 None，由宿主决定。"""
        return None if self.prepare_locks is None else list(self.prepare_locks(subject))

    # ---- 执行 ----
    def run(self, case_id, options):
        """执行一条 Flow；options 是 self.options() 的返回值。"""
        flow = self.flows.get(case_id)
        if not isinstance(flow, Flow):
            raise ValueError("流程不存在：%s" % case_id)
        with ExitStack() as held:
            # 取得资源之前什么都没有发生，停在这里的一律是“未执行”。
            try:
                if options is None:
                    raise ValueError("没有选择%s，请从流程页执行" % self.subjects.label)
                options = self.options({"id": case_id, "flow": options})
                reason = self.blocked(case_id)
                if reason:
                    raise ValueError(reason)
                held.enter_context(host.lock(self.locks(options["subject"]) or []))
            except Exception as error:
                if host.is_signal(error):
                    raise
                return _Run(self, flow, None).refused(str(error))
            return _Run(self, flow, options).execute()


class _Run:
    def __init__(self, registry, flow, options):
        self.registry, self.flow, self.options = registry, flow, options
        self.needs = preparation.in_order(registry.data, flow.needs)
        self.setup_titles = ["准备" + item.name for item in self.needs]
        self.session, self.ctx, self.setup, self.steps, self.review = stepping.current(), None, [], [], None
        self.recorder = StepRecorder(self.unfinished, watch=self)

    # 记录器在每一步登记之前和变化之后调用；没有会话时只检查是否已取消。
    def before_step(self, title, kind):
        if kind != "step" and self.ctx is not None:
            return  # 上下文自己的收尾动作，取消后也要做完
        host.checkpoint()
        if self.session is not None:
            self.session.before_step(title, kind)

    def changed(self, rows):
        if self.session is not None:
            self.session.changed(rows)

    def unfinished(self, error):
        """结果未知的异常：停止信号、数据没准备好，以及项目自己认定的那些。"""
        if host.is_signal(error) or host.is_incomplete(error):
            return True
        if isinstance(error, preparation.NotReady):
            return error.status != "failed"
        judge = getattr(self.ctx, "unfinished", None) or getattr(self.registry.open_context, "unfinished", None)
        return bool(judge(error)) if judge else False

    def planned(self):
        steps = not_reached(self.flow.titles, "step", len(self.needs) + 1)
        return not_reached(self.setup_titles, "setup"), steps

    def refused(self, detail):
        rows = [{**row, "detail": detail} for part in self.planned() for row in part]
        return {"id": self.flow.id, "ok": None, "status": "incomplete", "subs": subs(rows)}

    def execute(self):
        self.changed(subs([row for part in self.planned() for row in part]))
        try:
            self._prepare()
            self._walk()
        except BaseException as error:
            if host.is_signal(error):
                error.partial_result = self.result()
                raise
        return self.result()

    def _prepare(self):
        with self.recorder.section(self.setup, "准备数据", self.setup_titles, "setup"):
            for title, item in zip(self.setup_titles, self.needs):
                with self.recorder.step(title, "setup") as row:
                    row.note(preparation.ensure(item, self.options["subject"])[1])

    def _walk(self):
        subject, params = self.options["subject"], dict(self.options["params"])
        with self.recorder.section(self.steps, self.flow.name, self.flow.titles):
            with self.registry.open_context(subject, params, self.recorder) as self.ctx:
                try:
                    for step in self.flow.steps:
                        with self.recorder.step(step.title) as row:
                            said = step.call(self.ctx)
                            if isinstance(said, str) and said:
                                row.note(said)
                finally:
                    self._review()

    def _review(self):
        """失败或取消时也可能已经留下东西，一样提取；提取不出来只写明原因，不改变执行结果。"""
        if self.flow.review is None:
            return
        try:
            review = self.flow.review(self.ctx)
            if not isinstance(review, Review):
                raise ValueError("review 必须返回 Review")
            self.review = review.view()
        except Exception as error:
            if host.is_signal(error):
                raise
            log.warning("流程 %s 的复核信息没有提取成功", self.flow.id, exc_info=True)
            self.review = {**Review().view(), "error": "%s: %s" % (type(error).__name__, error)}

    def result(self):
        rows = self.setup + (self.steps or self.planned()[1])
        statuses = {row["status"] for row in rows}
        status = next((name for name in ("failed", "incomplete") if name in statuses), "passed")
        result = {"id": self.flow.id, "ok": {"passed": True, "failed": False}.get(status), "status": status,
                  "subs": subs(rows)}
        if self.review is not None:
            result["review"] = self.review
        reference = getattr(self.ctx, "evidence_ref", None) or (self.session.evidence_ref if self.session else None)
        return {**result, "evidenceRef": reference} if reference else result
