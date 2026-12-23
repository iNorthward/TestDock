# -*- coding: utf-8 -*-
"""Pack-discovered case registry: suite aggregation, execution, and navigation."""

import importlib
import json
import logging
import os
from contextlib import ExitStack, contextmanager
import importlib.util
import sys
import time
import threading
from functools import wraps
from collections import Counter
from pathlib import Path
import _platform_paths
from pack_registry import (
    case_module_name,
    case_source_files,
    flow_steps_enabled,
    load_catalog_extensions,
    load_packs,
)
from execution_guard import ExecutionBusy, resource_guard
from execution_jobs import JobCancelled, JobTimedOut, checkpoint, stopped_result

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent


class RegistryLock:
    """Concurrent executions hold read leases; reload waits for every lease."""

    def __init__(self):
        self.condition = threading.Condition(threading.RLock())
        self.readers = {}
        self.writer = None
        self.depth = 0
        self.waiting_writers = 0

    @contextmanager
    def read(self, *, wait_for_writers=True):
        owner = threading.get_ident()
        with self.condition:
            while (self.writer is not None and self.writer != owner) or (
                wait_for_writers and self.waiting_writers and owner not in self.readers and self.writer != owner
            ):
                self.condition.wait(0.1)
                checkpoint()
            self.readers[owner] = self.readers.get(owner, 0) + 1
        try:
            yield
        finally:
            with self.condition:
                self.readers[owner] -= 1
                if not self.readers[owner]:
                    del self.readers[owner]
                self.condition.notify_all()

    @contextmanager
    def try_write(self):
        """Watchers defer reload until idle, without queuing a blocking writer."""
        owner = threading.get_ident()
        with self.condition:
            acquired = not self.readers and (self.writer is None or self.writer == owner)
            if acquired:
                self.writer = owner
                self.depth += 1
        try:
            yield acquired
        finally:
            if acquired:
                self.__exit__()

    def __enter__(self):
        owner = threading.get_ident()
        with self.condition:
            if owner in self.readers and self.writer != owner:
                raise RuntimeError("执行期间不能重载目录")
            self.waiting_writers += 1
            try:
                while (self.writer is not None and self.writer != owner) or self.readers:
                    self.condition.wait(0.1)
                    checkpoint()
                self.writer = owner
                self.depth += 1
            finally:
                self.waiting_writers -= 1
        return self

    def __exit__(self, *_):
        with self.condition:
            self.depth -= 1
            if not self.depth:
                self.writer = None
            self.condition.notify_all()


REGISTRY_LOCK = RegistryLock()


def registry_locked(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with REGISTRY_LOCK:
            return function(*args, **kwargs)

    return locked


def registry_read(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with REGISTRY_LOCK.read():
            return function(*args, **kwargs)

    return locked


def registry_view(function):
    @wraps(function)
    def locked(*args, **kwargs):
        # An active writer still excludes reads; a queued reload does not hide
        # the unchanged catalog from the panel during a long execution.
        with REGISTRY_LOCK.read(wait_for_writers=False):
            return function(*args, **kwargs)

    return locked


PACKS = load_packs()
MODULE_ORDER_HINT = [name for pack in PACKS for name in pack["module_order_hint"]]
NAV_TREE = [node for pack in PACKS for node in pack["navigation"]]
COMMON_ROOT = ROOT / "common"


def _configure_flow_kit():
    """通用流程用平台的停止信号、检查点和资源锁；案例模块可能直接导入它，所以要先配好。"""
    from flow_kit import host

    host.configure(
        signals=(JobCancelled, JobTimedOut),
        checkpoint=checkpoint,
        lock=lambda keys: resource_guard(exclusive=keys),
    )


if flow_steps_enabled(PACKS[0]):
    _configure_flow_kit()

from case_result_status import declared_incomplete, normalize_case_result, summarize_cases  # noqa: E402
from security_helpers import guard_unscoped_write, guard_write_case  # noqa: E402
from execution_provenance import (  # noqa: E402
    capture_code_snapshot,
    initialize_runtime_snapshot,
    refresh_case_runtime_snapshot,
    register_environment_provider,
)


def discover_case_module_names():
    """Scan the active packs' case roots and apply their optional ordering hints."""
    found = [case_module_name(path) for path in case_source_files(PACKS)]
    duplicates = sorted({name for name in found if found.count(name) > 1})
    if duplicates:
        raise RuntimeError("多个 pack 提供同名 case module: " + ", ".join(duplicates))
    rank = {name: i for i, name in enumerate(MODULE_ORDER_HINT)}
    return sorted(found, key=lambda n: (rank.get(n, rank.get(n.rsplit(".", 1)[-1], len(rank))), n))


# ---------------- pack navigation ----------------
# 节点字段：id/name 必填；三选一：
#   suites: [suite_id]   显式挂载（优先声明，先到先得）
#   parents: [parent]    收编 suite.parent 匹配且未被 suites 显式认领的组
#   children: [node]     嵌套子节点
# 未被任何节点收录的 suite 由面板渲染在导航顶层，不会丢失。


def _collect_explicit_suites(nodes, claimed):
    """第一遍：登记所有显式 suites 声明（无论节点顺序，先于 parents 认领）。"""
    for node in nodes:
        for sid in node.get("suites") or []:
            claimed.add(sid)
        if node.get("children"):
            _collect_explicit_suites(node["children"], claimed)


def _resolve_node(node, suites, claimed):
    """把声明式节点解析成面板 GROUPS 结构（叶子含 suites 列表）。"""
    out = {"id": node["id"], "name": node["name"]}
    if node.get("children"):
        out["children"] = [_resolve_node(ch, suites, claimed) for ch in node["children"]]
        return out
    if node.get("suites"):
        out["suites"] = [s["id"] for s in suites if s["id"] in set(node["suites"])]
        return out
    parents = set(node.get("parents") or [])
    matched = [s["id"] for s in suites if s.get("parent") in parents and s["id"] not in claimed]
    claimed.update(matched)
    out["suites"] = matched
    return out


def _build_groups(suites):
    claimed = set()
    _collect_explicit_suites(NAV_TREE, claimed)
    return [_resolve_node(node, suites, claimed) for node in NAV_TREE]


def unclaimed_suites(suites=None, groups=None):
    """未被导航树收录的 suite id（面板会渲染在顶层；lint 用于告警）。"""
    suites = suites if suites is not None else SUITES
    groups = groups if groups is not None else GROUPS

    def walk(nodes, acc):
        for n in nodes:
            acc.update(n.get("suites") or [])
            walk(n.get("children") or [], acc)
        return acc

    grouped = walk(groups, set())
    return [s["id"] for s in suites if s["id"] not in grouped]


def _assign_modules(modules):
    """重建聚合索引（reload 后调用）。"""
    global MODULES, SUITES, GROUPS, _ALL, _CAT, _EXEC
    suites = [s for m in modules for s in m.SUITES]
    cases = [c for m in modules for c in m.CATALOG]
    for label, ids in (
        ("suite", [s["id"] for s in suites]),
        ("case", [c["id"] for c in cases]),
        ("runner case", [cid for mod in modules for cid in mod.CAT]),
    ):
        duplicates = sorted(key for key, count in Counter(ids).items() if count > 1)
        if duplicates:
            raise RuntimeError(f"CATALOG {label} id 重复: " + ", ".join(duplicates))
    for mod in modules:
        catalog_ids = {case["id"] for case in mod.CATALOG}
        cat_ids = set(mod.CAT)
        if catalog_ids == cat_ids:
            continue
        only_catalog = sorted(catalog_ids - cat_ids)
        only_cat = sorted(cat_ids - catalog_ids)
        parts = []
        if only_catalog:
            parts.append("CATALOG 未进入 CAT: " + ", ".join(only_catalog))
        if only_cat:
            parts.append("CAT 不在 CATALOG: " + ", ".join(only_cat))
        raise RuntimeError("案例模块 CAT 必须由当前 CATALOG 构建: " + "; ".join(parts))
    # Build completely before publishing so a rejected reload preserves indexes.
    groups = _build_groups(suites)
    executors = {cid: mod for mod in modules for cid in mod.CAT}
    MODULES, SUITES, GROUPS, _ALL = modules, suites, groups, cases
    _CAT, _EXEC = {c["id"]: c for c in cases}, executors


def _discard_cached_bytecode(source):
    """Force the next import of a case module to compile its current source.

    Timestamp pycs are validated by whole-second mtime and size, so an
    equal-length edit within the same second would otherwise reload old code
    while the source fingerprint claims the new version.
    """
    try:
        os.unlink(importlib.util.cache_from_source(str(source)))
    except FileNotFoundError:
        pass
    except (NotImplementedError, ValueError):
        pass  # No bytecode cache location for this interpreter/path.
    except OSError as exc:
        raise RuntimeError(f"无法清除案例字节码缓存，拒绝装载可能过期的代码: {source}") from exc


def _load_case_modules(reload_modules=False):
    loaded = []
    importlib.invalidate_caches()  # Directory listings may predate newly added case files.
    sources = {case_module_name(path): path.resolve() for path in case_source_files(PACKS)}
    for name in discover_case_module_names():
        existing = sys.modules.get(name)
        origin = getattr(existing, "__file__", None) if existing else None
        if existing is None:
            spec = importlib.util.find_spec(name)
            origin = spec.origin if spec else None
        if not origin or Path(origin).resolve() != sources[name]:
            raise RuntimeError(f"case module {name} 的加载来源不属于当前 Pack")
        if reload_modules or name not in sys.modules:
            _discard_cached_bytecode(sources[name])
        if reload_modules and name in sys.modules:
            loaded.append(importlib.reload(sys.modules[name]))
        else:
            loaded.append(sys.modules[name] if name in sys.modules else importlib.import_module(name))
    return loaded


# 首次 import
_INITIAL_CODE_SNAPSHOT = capture_code_snapshot()
_assign_modules(_load_case_modules(reload_modules=False))
CATALOG_EXTENSIONS = load_catalog_extensions(PACKS)
initialize_runtime_snapshot(_INITIAL_CODE_SNAPSHOT)
del _INITIAL_CODE_SNAPSHOT
_RELOAD_FAILED = False


def _call_catalog_extensions(method, *args, **kwargs):
    """Call an optional pack catalog hook without naming pack-owned behavior."""
    results = []
    for pack_id, extension in CATALOG_EXTENSIONS:
        callback = getattr(extension, method, None)
        if callable(callback):
            results.append((pack_id, callback(*args, **kwargs)))
    return results


def _run_environment():
    """当前 Pack 声明的运行环境（名称与地址）；没有声明时为 None。"""
    return next((value for _pack_id, value in _call_catalog_extensions("run_environment") if value is not None), None)


register_environment_provider(_run_environment)


def catalog_section(section_id, force_refresh=False):
    """Return a pack-owned lazy catalog section, if any selected pack provides it."""
    for _pack_id, payload in _call_catalog_extensions(
        "catalog_section",
        section_id,
        force_refresh=force_refresh,
    ):
        if payload is not None:
            return payload
    return {}


@registry_locked
def reload_registry():
    """热重载所有 *_cases.py 并重建目录（改文件后无需重启 server）。"""
    global _RELOAD_FAILED
    try:
        snapshot = capture_code_snapshot()
        modules = _load_case_modules(reload_modules=True)
        _assign_modules(modules)
        _call_catalog_extensions("after_reload")
        refresh_case_runtime_snapshot(snapshot, case_source_files(PACKS))
    except Exception:
        # importlib.reload mutates module objects even if index validation fails.
        # Block execution until a successful reload instead of using stale indexes.
        _RELOAD_FAILED = True
        raise
    _RELOAD_FAILED = False
    return {"suites": len(SUITES), "cases": len(_ALL), "reloaded": True}


def _case_row(c):
    keys = (
        "id",
        "suite",
        "group",
        "desc",
        "mode",
        "payload",
        "expected",
        "liveRisk",
        "requires_unscoped_write_opt_in",
        "requires_write_opt_in",
        "write_risk_reason",
        "regressionNote",
        "regressionExcluded",
        "flow",
    )
    row = {k: c[k] for k in keys if k in c}
    if "payload" not in row:
        row["payload"] = c.get("payload_kw") or {}
    return row


def case_writes_data(case):
    """案例是否需要 LIVE 开关与确认；执行入口、资源互斥与中断补写共用同一条规则。"""
    return case.get("mode") == "live" or bool(
        case.get("requires_write_opt_in") or case.get("requires_unscoped_write_opt_in")
    )


def _isolated_environment():
    """Pack 明确返回 True 才算一次性隔离环境；出错或返回其他值都不算。"""
    for pack_id, extension in CATALOG_EXTENSIONS:
        probe = getattr(extension, "isolated_environment", None)
        try:
            if callable(probe) and probe() is True:
                return True
        except (JobCancelled, JobTimedOut):
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Pack %s 确认不了是否为隔离环境，写开关保持关闭：%s", pack_id, type(exc).__name__
            )
    return False


def _case_write_guard(case):
    if case.get("requires_unscoped_write_opt_in"):
        return guard_unscoped_write(case["id"])
    if case.get("requires_write_opt_in") and not _isolated_environment():
        return guard_write_case(
            case["id"],
            case.get("write_risk_reason") or "该用例可能产生持久化副作用",
        )
    return None


@registry_view
def catalog(lite=False):
    data = {
        "groups": GROUPS,
        "suites": SUITES,
        "cases": [_case_row(c) for c in _ALL],
        "lite": bool(lite),
    }
    for _pack_id, enriched in _call_catalog_extensions("enrich_catalog", data, lite=bool(lite)):
        if enriched is not None:
            data = enriched
    return data


def _ensure_case_identities(case, mod):
    """Core validates explicit fixture membership; Pack owns login prerequisites."""
    from identity_pool import get_identity

    for required in case.get("fixture_roles") or []:
        if isinstance(required, dict):
            get_identity(str(required.get("category") or ""), str(required.get("role") or "unknown"), required=True)


def _interrupts_execution(exc):
    """取消、超时，以及 SystemExit / KeyboardInterrupt 这类不经过普通错误处理的中断。"""
    return isinstance(exc, (JobCancelled, JobTimedOut)) or not isinstance(exc, Exception)


def _nested_too_deep(value, limit=100):
    """Python 3.15 起 JSON 编解码不再因为嵌套太深报错，这里自己限制层数，免得后面逐层处理时出错。"""
    level = [value]
    for _ in range(limit):
        level = [
            child
            for item in level
            if isinstance(item, (dict, list))
            for child in (item.values() if isinstance(item, dict) else item)
        ]
        if not level:
            return False
    return True


def _stopped_case(case_id, exc, started):
    """已经开始的案例中途停止：优先用 Pack 挂在信号上的部分结果，没有就只留案例编号。"""
    partial = getattr(exc, "partial_result", None)
    try:
        partial = json.loads(json.dumps(partial, ensure_ascii=False, allow_nan=False, default=str))
    except (TypeError, ValueError, RecursionError):
        partial = None
    partial = partial if isinstance(partial, dict) and not _nested_too_deep(partial) else {}
    subs = partial.get("subs")
    subs = list(subs) if isinstance(subs, list) else []
    detail = str(exc) or "执行被中断：" + type(exc).__name__
    # 明确未完成的结果附带的 error 只是原因说明，留着会被当成断言失败。
    reason = partial.pop("error", None) if declared_incomplete(partial) else None
    if reason or not subs:
        subs.append(
            {
                "label": "执行停止",
                "ok": None,
                "status": "incomplete",
                "detail": detail + "；未取得完成结果，不推断业务操作已回滚",
            }
        )
    result = stopped_result({**partial, "id": case_id, "subs": subs}, exc)
    result.setdefault("durationMs", int((time.monotonic() - started) * 1000))
    return normalize_case_result(result)


@registry_read
def exec_case(case_id, execution_options=None, ready=None):
    """ready 在取得案例资源之后、任何前置动作之前调用；返回非空结果时不执行，直接返回它。"""
    checkpoint()
    if _RELOAD_FAILED:
        raise RuntimeError("目录重载失败，已停止案例执行；请修复源码并重新加载目录")
    mod = _EXEC.get(case_id)
    if not mod:
        return {"id": case_id, "error": "未知用例"}
    case = next((c for c in _ALL if c["id"] == case_id), None)
    if case and case.get("regressionExcluded"):
        note = str(case.get("regressionNote") or "本轮回归范围排除")
        return normalize_case_result(
            {
                "id": case_id,
                "ok": True,
                "subs": [{"label": case_id, "ok": True, "status": "skipped", "detail": note}],
            }
        )
    if case:
        guarded = _case_write_guard(case)
        if guarded:
            return normalize_case_result({"id": case_id, "ok": True, "subs": [{**guarded, "executed": False}]})
    policy = PACKS[0].get("execution_policy", {})
    if case_id in policy.get("isolated_case_ids", []) and os.environ.get("PLATFORM_ISOLATED_WORKER") != "1":
        if not case or case.get("mode") != "safe" or case_writes_data(case):
            raise ValueError("hard process isolation is only allowed for explicitly readonly SAFE cases")
        from isolated_runner import run_isolated

        return normalize_case_result(
            run_isolated(case_id, execution_options, policy.get("case_timeout_seconds", 30), pack_id=PACKS[0]["id"])
        )
    t0 = time.monotonic()
    entered = False  # 取得资源之前，案例和 Pack 的前置动作都还没有运行
    called = False  # 案例本身是否已经开始
    try:
        with ExitStack() as contexts:
            policies = [
                value
                for _pack_id, value in _call_catalog_extensions("execution_resources", case, execution_options or {})
                if value is not None
            ]
            if not policies and case and case_writes_data(case):
                policies = [{"exclusive": ["pack:" + pack["id"] + ":write" for pack in PACKS]}]
            contexts.enter_context(
                resource_guard(
                    exclusive=sorted({key for value in policies for key in value.get("exclusive", [])}),
                    shared=sorted({key for value in policies for key in value.get("shared", [])}),
                )
            )
            declined = ready() if ready else None
            if declined is not None:
                return declined
            entered = True
            for _pack_id, extension in CATALOG_EXTENSIONS:
                context = getattr(extension, "case_context", None)
                if callable(context):
                    contexts.enter_context(context(case, mod, execution_options or {}))
            # Pack hooks may resolve account-pool fixtures. Keep those failures
            # inside the same incomplete/error classification as runner setup.
            _call_catalog_extensions("before_case", case, mod, execution_options or {})
            if case:
                _ensure_case_identities(case, mod)
            if case and case.get("fixture_scenario"):
                from identity_pool import ensure_scenario_ready

                ensure_scenario_ready(case["fixture_scenario"])
            called = True
            result = mod.exec_case(case_id)
    except BaseException as exc:
        from identity_pool import IdentityUnavailable

        if _interrupts_execution(exc):
            # 只有真正开始的案例才带部分结果；调用方据此决定是否写入历史。
            exc.partial_result = _stopped_case(case_id, exc, t0) if entered else None
            raise
        infra_incomplete = getattr(exc, "case_status", None) == "incomplete"
        if isinstance(exc, (IdentityUnavailable, ExecutionBusy)) or infra_incomplete:
            if isinstance(exc, ExecutionBusy):
                label = "执行隔离"
            elif isinstance(exc, IdentityUnavailable):
                label = "账号池"
            else:
                label = str(getattr(exc, "case_label", "") or "基础设施")
            return normalize_case_result(
                {
                    "id": case_id,
                    "ok": None,
                    "status": "incomplete",
                    "subs": [
                        {
                            "label": label,
                            "ok": None,
                            "status": "incomplete",
                            "detail": str(exc),
                            **({} if entered else {"executed": False}),
                        }
                    ],
                    "durationMs": int((time.monotonic() - t0) * 1000),
                }
            )
        error = f"{type(exc).__name__}: {exc}"
        # 停在前置动作的失败标为准备步骤：它说明不了这个案例更早一次执行的结果。
        setup = [{"label": "执行异常", "ok": False, "status": "failed", "kind": "setup", "detail": error}]
        return normalize_case_result(
            {
                "id": case_id,
                "error": error,
                **({} if called else {"subs": setup}),
                "durationMs": int((time.monotonic() - t0) * 1000),
            }
        )
    if isinstance(result, dict) and "durationMs" not in result:
        result = dict(result)
        result["durationMs"] = int((time.monotonic() - t0) * 1000)
    normalized = normalize_case_result(result)
    normalized.setdefault("id", case_id)
    return normalized


@registry_read
def selected_cases(mode="safe", suite=None):
    """Use one selection rule for execution and its preflight write checks."""
    if mode not in ("safe", "live"):
        raise ValueError("mode 必须是 safe 或 live")
    return [
        case
        for case in _ALL
        if (not suite or case.get("suite") == suite) and (mode != "safe" or case["mode"] == "safe")
    ]


@registry_read
def run_all(mode="safe", suite=None, execution_options=None):
    if mode not in ("safe", "live"):
        raise ValueError("mode 必须是 safe 或 live")
    if _RELOAD_FAILED:
        raise RuntimeError("目录重载失败，已停止案例执行；请修复源码并重新加载目录")
    try:
        _call_catalog_extensions("before_suite", suite, execution_options or {})
    except Exception as exc:
        from identity_pool import IdentityUnavailable

        if not isinstance(exc, IdentityUnavailable):
            raise
        # Let individual cases report the missing pool prerequisite instead
        # of aborting the whole suite before a per-case result can be recorded.
    selected = selected_cases(mode, suite)
    blocked = {}
    for case in selected:
        if case.get("regressionExcluded"):
            guarded = {
                "label": case["id"],
                "ok": True,
                "status": "skipped",
                "detail": str(case.get("regressionNote") or "本轮回归范围排除"),
            }
        else:
            guarded = _case_write_guard(case)
        if guarded:
            blocked[case["id"]] = guarded
    active_modules = {_EXEC[c["id"]] for c in selected if c["id"] not in blocked}
    for mod in MODULES:
        if mod not in active_modules:
            continue
        try:
            if hasattr(mod, "ensure_token"):
                mod.ensure_token()
            elif hasattr(mod, "ensure_tokens"):
                mod.ensure_tokens()
        except Exception as exc:
            from identity_pool import IdentityUnavailable

            if not isinstance(exc, IdentityUnavailable):
                raise
    out = []
    stopped = interruption = None
    try:
        for c in selected:
            checkpoint()
            if c["id"] in blocked:
                out.append(
                    normalize_case_result(
                        {
                            "id": c["id"],
                            "ok": True,
                            "subs": [{**blocked[c["id"]], "executed": False}],
                        }
                    )
                )
                continue
            out.append(exec_case(c["id"], execution_options=execution_options or {}))
        # Retain every completed result when cancellation arrives at the end.
        checkpoint()
    except BaseException as exc:
        if not _interrupts_execution(exc):
            raise
        interruption = None if isinstance(exc, Exception) else exc
        running = getattr(exc, "partial_result", None)
        if running:
            out.append(running)
        stopped = stopped_result(None, exc)["executionStatus"]
        completed = {row["id"] for row in out}
        for case in selected:
            if case["id"] not in completed:
                out.append(
                    normalize_case_result(
                        {
                            "id": case["id"],
                            "ok": None,
                            "status": "incomplete",
                            "subs": [
                                {
                                    "label": "执行停止",
                                    "ok": None,
                                    "status": "incomplete",
                                    "executed": False,
                                    "detail": (str(exc) or type(exc).__name__) + "；本批已停止，本案例未执行",
                                }
                            ],
                        }
                    )
                )
    summary = summarize_cases(out)
    result = {
        "mode": mode,
        "suite": suite,
        "cases": out,
        **summary,
    }
    if stopped:
        result["executionStatus"] = stopped
        result["ok"] = False if summary["failed"] else None
        if not summary["failed"]:
            result["status"] = "incomplete"
    if interruption is not None:
        interruption.partial_run = result
        raise interruption
    return result
