# -*- coding: utf-8 -*-
"""测试执行面板后端（标准库）。提供通用 catalog / runner API，并挂载所选 pack 扩展。
启动：python3 test-platform/server.py  （PLATFORM_ENV_FILE 选择环境文件，缺省 .env.local）
按所选 pack 的用例与适配器配置补充外部依赖。

改 *_cases.py / catalog.py 后 server 会自动热重载；浏览器轮询 /api/catalog/revision 同步目录。
"""

import json
import argparse
import mimetypes
import subprocess
import sys
import threading
import logging
import math
import time
import os
import secrets
import signal
import socket
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, unquote
import _platform_paths
import platform_paths
from timezone_config import configure_timezone
from platform_config import panel_port

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent

configure_timezone()

import catalog as cat  # noqa: E402
from pack_registry import (  # noqa: E402
    dispatch_panel_extensions,
    flow_steps_enabled,
    load_panel_extensions,
    load_panel_services,
    panel_html_path,
    panel_pack_summaries,
)
from project_paths import artifact_path, business_knowledge_subpath, pack_data_path  # noqa: E402

PACK_SERVICES = load_panel_services(cat.PACKS)
PANEL_EXTENSIONS = ()
PANEL_HTML = panel_html_path(cat.PACKS)

import run_history as rh  # noqa: E402
import execution_jobs as jobs  # noqa: E402
from execution_provenance import (  # noqa: E402
    binds_source_version,
    case_reload_pending,
    execution_metadata,
    stale_code_reason,
)
from case_result_status import declared_incomplete, incomplete_sub, normalize_case_result, summarize_cases  # noqa: E402
from identity_pool import redact_secrets  # noqa: E402

from http_security import authorize, RequestRejected  # noqa: E402

PORT = panel_port()
DEFAULT_EXECUTION_TIMEOUT = 1200
STEPWISE_EXECUTION_TIMEOUT = 7200  # 逐步执行要等人点，默认时限更长
CATALOG_REVISION = 0
_CATALOG_WATCH_INTERVAL = 1.0
_CATALOG_LOCK = cat.REGISTRY_LOCK
INSPECT_REPORT_DIR = business_knowledge_subpath("PLATFORM_APIFOX_REPORT_SUBDIR")
SCHEMA_REPORT_DIR = business_knowledge_subpath("PLATFORM_SCHEMA_REPORT_SUBDIR")
PACK_DATA_DIR = pack_data_path()
UI_SCENE_PAGES = {
    "/ui-scenes": "ui-scenes.html",
    "/ui-scenes/demo": "ui-scenes-demo.html",
}


def _path_label(path: Path) -> str:
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def _list_inspect_reports():
    if INSPECT_REPORT_DIR is None or not INSPECT_REPORT_DIR.is_dir():
        return []
    items = []
    for path in sorted(INSPECT_REPORT_DIR.glob("*.md"), reverse=True):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(
            {
                "file": path.name,
                "path": _path_label(path),
                "mtime": int(stat.st_mtime),
            }
        )
    return items


def _read_inspect_report(name):
    if INSPECT_REPORT_DIR is None or not name or ".." in name or "/" in name or "\\" in name:
        return None
    if not name.endswith(".md"):
        return None
    path = (INSPECT_REPORT_DIR / name).resolve()
    try:
        path.relative_to(INSPECT_REPORT_DIR.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    stat = path.stat()
    return {
        "file": name,
        "path": _path_label(path),
        "mtime": int(stat.st_mtime),
        "content": path.read_text(encoding="utf-8"),
    }


def _list_schema_reports():
    if SCHEMA_REPORT_DIR is None or not SCHEMA_REPORT_DIR.is_dir():
        return []
    items = []
    for path in sorted(SCHEMA_REPORT_DIR.glob("*.md"), reverse=True):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append(
            {
                "file": path.name,
                "path": _path_label(path),
                "mtime": int(stat.st_mtime),
            }
        )
    return items


def _read_schema_report(name):
    if SCHEMA_REPORT_DIR is None or not name or ".." in name or "/" in name or "\\" in name:
        return None
    if not name.endswith(".md"):
        return None
    path = (SCHEMA_REPORT_DIR / name).resolve()
    try:
        path.relative_to(SCHEMA_REPORT_DIR.resolve())
    except ValueError:
        return None
    if not path.is_file():
        return None
    stat = path.stat()
    return {
        "file": name,
        "path": _path_label(path),
        "mtime": int(stat.st_mtime),
        "content": path.read_text(encoding="utf-8"),
    }


def _enrich_schema_patrol_result(result, *, write_report=False):
    """补全 Schema 巡检的影响分析与 Agent 提示。"""
    if not isinstance(result, dict):
        return result
    platform_paths.install(REPO)
    try:
        import db_schema_impact_audit as dsia

        impact_out = dsia.run_audit(result, write_report=write_report and bool(result.get("has_changes")))
        result["impact"] = impact_out.get("impact")
        result["diffDigest"] = impact_out.get("diffDigest")
        result["undigested"] = impact_out.get("undigested", False)
        result["agentPrompt"] = impact_out.get("agentPrompt") or ""
        if impact_out.get("reportPath"):
            result["impactReportPath"] = impact_out["reportPath"]
        result.pop("impactError", None)
    except Exception as e:
        result["impactError"] = str(e)
    return result


def sync_case_module_aliases():
    """catalog.reload_registry 后刷新 pack services 与可选面板扩展。"""
    global PACK_SERVICES, PANEL_EXTENSIONS
    PACK_SERVICES = load_panel_services(cat.PACKS)
    PANEL_EXTENSIONS = _build_panel_extensions()


def _case_source_files():
    yield from cat.case_source_files(cat.PACKS)
    catalog_py = ROOT / "catalog.py"
    if catalog_py.is_file():
        yield catalog_py


def _catalog_fingerprints():
    fingerprints = {}
    for path in _case_source_files():
        try:
            fingerprints[str(path)] = path.stat().st_mtime_ns
        except OSError:
            pass
    return fingerprints


_CATALOG_LOADED_FINGERPRINTS = _catalog_fingerprints()


class CatalogReloadBusy(RuntimeError):
    pass


@contextmanager
def _catalog_writer(wait):
    if wait:
        # Blocks until running executions release their leases; the wait loop
        # honours job cancellation and timeout via checkpoint().
        with _CATALOG_LOCK:
            yield True
    else:
        with _CATALOG_LOCK.try_write() as acquired:
            yield acquired


def reload_catalog_registry(reason="manual", *, wait=False):
    """热重载用例模块并 bump revision（供 HTTP / 文件监听 / 执行前同步共用）。"""
    global CATALOG_REVISION, _CATALOG_LOADED_FINGERPRINTS
    with _catalog_writer(wait) as acquired:
        if not acquired:
            raise CatalogReloadBusy("执行中或目录正在重载，请稍后重试")
        fingerprints = _catalog_fingerprints()
        info = cat.reload_registry()
        sync_case_module_aliases()
        CATALOG_REVISION += 1
        _CATALOG_LOADED_FINGERPRINTS = fingerprints
        info["revision"] = CATALOG_REVISION
        info["reason"] = reason
        return info


def reload_catalog_if_idle():
    """Return None while execution is active; the watcher retries next poll."""
    with _CATALOG_LOCK.try_write() as acquired:
        if not acquired:
            return None
        return reload_catalog_registry(reason="watch")


def catalog_revision_payload():
    return {
        "revision": CATALOG_REVISION,
        "cases": len(cat._ALL),
        "suites": len(cat.SUITES),
        "reloadPending": _catalog_fingerprints() != _CATALOG_LOADED_FINGERPRINTS,
    }


def run_catalog_validation():
    """调用 scripts/validate_catalog.py 的静态体检（不执行用例）。"""
    platform_paths.install(REPO)
    import validate_catalog as vc

    errors, warnings, stats = vc.check_structure()
    source_errors, source_warnings = vc.check_source_antipatterns()
    errors.extend(source_errors)
    warnings.extend(source_warnings)
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "stats": stats,
        "revision": CATALOG_REVISION,
    }


def _poll_catalog_reload(state):
    new_fp = _catalog_fingerprints()
    if new_fp == state["fingerprints"]:
        return None
    info = reload_catalog_if_idle()
    if info is not None:
        state["fingerprints"] = new_fp
    return info


def _start_catalog_watcher():
    """后台轮询 *_cases.py mtime，变更时自动 reload（无需手点刷新）。"""
    state = {"fingerprints": _catalog_fingerprints()}

    def loop():
        while True:
            time.sleep(_CATALOG_WATCH_INTERVAL)
            try:
                info = _poll_catalog_reload(state)
                if info is not None:
                    print("[catalog] auto-reload revision=%s cases=%s" % (info.get("revision"), info.get("cases")))
            except Exception as exception:
                logging.getLogger(__name__).error("目录监听失败：%s", redact_secrets(str(exception)))

    threading.Thread(target=loop, name="catalog-watcher", daemon=True).start()


_MAX_JSON_INT = 9007199254740991  # JS Number.MAX_SAFE_INTEGER


def _json_safe(obj):
    """将超过 JS 安全整数范围的 int 序列化为 str，避免前端 ID 精度丢失。"""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, int) and abs(obj) > _MAX_JSON_INT:
        return str(obj)
    return obj


def jdump(o):
    return json.dumps(_json_safe(o), ensure_ascii=False, default=str).encode("utf-8")


def _save_schema_patrol_result(result):
    """持久化 schema 巡检（diff）结果。"""
    if not isinstance(result, dict) or not result.get("database"):
        return
    try:
        cache_file = PACK_DATA_DIR / "db_schema_patrol_cache.json" if PACK_DATA_DIR else None
        if cache_file is None:
            return
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(result, ensure_ascii=False, default=str), encoding="utf-8")
    except Exception as e:
        logging.getLogger(__name__).error("数据库巡检缓存失败：%s", redact_secrets(str(e)))


def _schema_patrol_sse(handler, max_workers=16):
    """SSE 流式 schema 巡检：读库结构并与本地缓存 diff。"""
    platform_paths.install(REPO)
    import sync_db_schema as sds

    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "keep-alive")
    handler.end_headers()

    def progress_callback(current, total, table_name):
        msg = json.dumps(
            {
                "type": "progress",
                "current": current,
                "total": total,
                "table": table_name,
                "percent": round(current / total * 100) if total else 0,
            },
            ensure_ascii=False,
        )
        handler.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
        handler.wfile.flush()

    result = sds.patrol_schema_with_progress(
        progress_callback=progress_callback,
        max_workers=max_workers,
    )
    result["timestamp"] = int(time.time())
    _enrich_schema_patrol_result(result, write_report=True)
    _save_schema_patrol_result(result)
    msg = json.dumps({"type": "complete", "result": result}, ensure_ascii=False, default=str)
    handler.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
    handler.wfile.flush()


def _schema_sync_sse(handler, max_workers=16):
    """SSE 流式更新 schema 本地缓存。"""
    platform_paths.install(REPO)
    import sync_db_schema as sds

    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "keep-alive")
    handler.end_headers()

    def progress_callback(current, total, table_name):
        msg = json.dumps(
            {
                "type": "progress",
                "current": current,
                "total": total,
                "table": table_name,
                "percent": round(current / total * 100) if total else 0,
            },
            ensure_ascii=False,
        )
        handler.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
        handler.wfile.flush()

    result = sds.sync_schema_with_progress(
        progress_callback=progress_callback,
        max_workers=max_workers,
    )
    result["timestamp"] = int(time.time())
    _save_schema_patrol_result(
        {
            "ok": True,
            "database": result.get("database"),
            "total_tables": result.get("total_tables", 0),
            "cached_tables": result.get("total_tables", 0),
            "cache_exists": True,
            "cache_file": result.get("cache_file", "PLATFORM_SCHEMA_JSON"),
            "has_changes": False,
            "diff": {
                "new_tables": [],
                "removed_tables": [],
                "modified_tables": [],
                "unchanged_tables": [],
            },
            "timestamp": result["timestamp"],
            "synced_at": result["timestamp"],
        }
    )
    msg = json.dumps({"type": "complete", "result": result}, ensure_ascii=False, default=str)
    handler.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
    handler.wfile.flush()


def _build_panel_extensions():
    """Build optional pack routers with a bounded core capability map."""
    core = {
        "catalog_revision": lambda: CATALOG_REVISION,
        "catalog_section": cat.catalog_section,
        "reload_catalog_registry": reload_catalog_registry,
        "repo_root": REPO,
    }
    return load_panel_extensions(cat.PACKS, services=PACK_SERVICES, core=core)


PANEL_EXTENSIONS = _build_panel_extensions()


def _panel_execution_options(data):
    """Collect optional pack execution settings under their owning pack IDs."""
    options = {}
    for pack_id, extension in PANEL_EXTENSIONS:
        provider = getattr(extension, "execution_options", None)
        if not callable(provider):
            continue
        pack_options = provider(data)
        if pack_options is None:
            continue
        if not isinstance(pack_options, dict):
            raise TypeError(f"pack {pack_id} execution_options() 必须返回对象")
        options[pack_id] = pack_options
    pack_id, registry = _flow_registry()
    flow = registry.options(data) if registry is not None else None
    if flow is not None:
        options[pack_id] = {**options.get(pack_id, {}), "flow": flow}
    return options


def _flow_registry():
    """Pack 面板扩展登记的通用流程；模块没有启用或没有登记时是 (None, None)。"""
    if flow_steps_enabled(cat.PACKS[0]):
        for pack_id, extension in PANEL_EXTENSIONS:
            provider = getattr(extension, "flow_registry", None)
            registry = provider() if callable(provider) else None
            if registry is not None:
                return pack_id, registry
    return None, None


class PanelHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler):
        self.session_token = secrets.token_urlsafe(32)
        self._lifecycle_condition = threading.Condition()
        self._active_mutations = 0
        self._stopping = False
        self._shutdown_thread = None
        self._shutdown_error = None
        super().__init__(address, handler)

    @contextmanager
    def mutation_slot(self):
        with self._lifecycle_condition:
            allowed = not self._stopping
            if allowed:
                self._active_mutations += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self._lifecycle_condition:
                    self._active_mutations -= 1
                    self._lifecycle_condition.notify_all()

    def request_shutdown(self):
        with self._lifecycle_condition:
            if self._shutdown_thread is not None and self._shutdown_thread.is_alive():
                return
            self._stopping = True
            self._shutdown_error = None
            self._shutdown_thread = threading.Thread(target=self._drain_shutdown, name="panel-shutdown", daemon=False)
            self._shutdown_thread.start()

    def _drain_shutdown(self):
        try:
            jobs.begin_shutdown()
            with self._lifecycle_condition:
                while self._active_mutations:
                    self._lifecycle_condition.wait(0.1)
            jobs.wait_for_shutdown()
        except Exception as exc:
            # A shutdown failure must not pretend that business cleanup finished.
            self._shutdown_error = redact_secrets(str(exc))
            logging.getLogger(__name__).error("停止清理失败，服务保留运行以便核验：%s", self._shutdown_error)
            return
        self.shutdown()

    def wait_for_shutdown(self):
        if self._shutdown_thread is not None:
            self._shutdown_thread.join()


def _document_path(path):
    return path == "/whitepaper" or (
        unquote(path).endswith(".md") and path.startswith(("/docs/", "/examples/adapter_recipes/"))
    )


def _panel_navigation(handler, path):
    return (
        handler.command == "GET"
        and handler.headers.get("Sec-Fetch-Dest") == "document"
        and handler.headers.get("Sec-Fetch-Mode") == "navigate"
        and (
            path in ("/", "/index.html", "/insights", "/insights.html")
            or path in UI_SCENE_PAGES
            or _document_path(path)
        )
    )


# Routes are tried in registration order, so each table reads like the chain it replaced.
_GET_OPEN_ROUTES, _GET_CORE_ROUTES, _GET_ROUTES, _POST_ROUTES = [], [], [], []


def _route(table, *paths, prefix=None, when=None):
    """Register a handler for exact paths, a path prefix, or a path predicate."""

    def register(function):
        table.append((paths, prefix, when, function))
        return function

    return register


def _find_route(table, path):
    for paths, prefix, when, function in table:
        if path in paths or (prefix is not None and path.startswith(prefix)) or (when is not None and when(path)):
            return function
    return None


@_route(_GET_OPEN_ROUTES, "/api/session")
def _get_session(handler, p, qs):
    handler._json(200, {"ok": True, "token": handler.server.session_token})
    return


@_route(_GET_CORE_ROUTES, "/api/document")
def _get_document(handler, p, qs):
    relative = (qs.get("path") or [""])[0]
    document = (REPO / relative).resolve()
    roots = [REPO / "docs", REPO / "examples" / "adapter_recipes"]
    if document.suffix != ".md" or not any(document.is_relative_to(root.resolve()) for root in roots):
        handler._json(403, {"ok": False, "error": "文档路径不允许访问"})
        return
    try:
        handler._json(200, {"ok": True, "data": {"content": document.read_text(encoding="utf-8")}})
    except OSError:
        handler._json(404, {"ok": False, "error": "文档不存在或不可读"})
    return


@_route(_GET_CORE_ROUTES, when=_document_path)
def _get_document_page(handler, p, qs):
    handler._html((ROOT / "document.html"))
    return


@_route(_GET_CORE_ROUTES, when=UI_SCENE_PAGES.__contains__)
def _get_ui_scene_page(handler, p, qs):
    handler._html(ROOT / UI_SCENE_PAGES[p.path])
    return


@_route(_GET_CORE_ROUTES, "/api/whitepaper")
def _get_whitepaper(handler, p, qs):
    document = REPO / "docs" / "architecture" / "TEST_PLATFORM_ARCHITECTURE.md"
    try:
        handler._json(200, {"ok": True, "data": {"content": document.read_text(encoding="utf-8")}})
    except OSError:
        handler._json(404, {"ok": False, "error": "平台白皮书文件不可读"})
    return


@_route(_GET_CORE_ROUTES, "/api/platform")
def _get_platform(handler, p, qs):
    from resource_pool_config import selected_definition
    from pack_registry import diagnostic_capabilities
    from platform_protocol import API_VERSION, FEATURES, compatibility
    from platform_capabilities import adoption_report
    from execution_provenance import runtime_source_status

    handler._json(
        200,
        {
            "ok": True,
            "data": {
                "pack": cat.PACKS[0]["id"],
                "platformApiVersion": API_VERSION,
                "platformFeatures": sorted(FEATURES),
                "compatibility": compatibility(cat.PACKS[0]),
                "resourcePool": selected_definition(),
                "diagnostics": diagnostic_capabilities(cat.PACKS[0]),
                "flowSteps": flow_steps_enabled(cat.PACKS[0]),
                "runtimeSource": runtime_source_status(),
                "capabilityAdoption": adoption_report(
                    json.loads(cat.PACKS[0]["manifest_path"].read_text(encoding="utf-8")),
                    root=REPO,
                    pack_id=cat.PACKS[0]["id"],
                ),
                "name": cat.PACKS[0].get("display_name", cat.PACKS[0]["id"]),
            },
        },
    )
    return


@_route(_GET_CORE_ROUTES, "/api/execution/queue")
def _get_execution_queue(handler, p, qs):
    handler._json(200, {"ok": True, "data": jobs.get_executor().snapshot()})
    return


@_route(_GET_CORE_ROUTES, "/api/execution/receipt")
def _get_execution_receipt(handler, p, qs):
    try:
        identity = parse_qs(p.query, keep_blank_values=True)
        if set(identity) != {"requestId", "kind"} or any(len(values) != 1 for values in identity.values()):
            raise ValueError("请各提供一个 requestId 和任务 kind")
        receipt = jobs.get_store().request_receipt(identity["requestId"][0], kind=identity["kind"][0])
        if receipt is None:
            handler._json(
                404,
                {
                    "ok": None,
                    "status": "incomplete",
                    "data": {"state": "not_found"},
                    "error": "未找到原请求回执；业务结果仍待确认",
                },
            )
        else:
            handler._json(200, {"ok": True, "data": receipt})
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
    return


@_route(_GET_CORE_ROUTES, "/api/execution/job")
def _get_execution_job(handler, p, qs):
    try:
        job = jobs.get_store().get((qs.get("id") or [None])[0])
        if flow_steps_enabled(cat.PACKS[0]):
            from flow_kit.routes import job_view

            job = job_view(job)
        handler._json(200 if job else 404, {"ok": bool(job), "data": job, "error": None if job else "任务不存在"})
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
    except Exception as exc:
        handler._json(500, {"ok": False, "error": str(exc)})
    return


@_route(_GET_ROUTES, prefix="/assets/")
def _get_asset(handler, p, qs):
    handler._serve_repo_asset(p.path[len("/assets/") :])


@_route(_GET_ROUTES, prefix="/pack-assets/")
def _get_pack_asset(handler, p, qs):
    handler._serve_repo_asset(p.path[len("/pack-assets/") :], asset_root=cat.PACKS[0]["root"] / "assets")


@_route(_GET_ROUTES, "/", "/index.html")
def _get_panel_page(handler, p, qs):
    handler._html(PANEL_HTML)


@_route(_GET_ROUTES, "/api/history")
def _get_history(handler, p, qs):
    try:
        limit = rh.validate_history_parameter(
            (qs.get("limit") or ["50"])[0],
            name="limit",
            maximum=rh.MAX_HISTORY_LIMIT,
        )
        handler._json(200, {"ok": True, "data": rh.recent_runs(limit)})
    except ValueError as e:
        handler._json(400, {"ok": False, "error": str(e)})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/history/compare")
def _get_history_compare(handler, p, qs):
    try:
        from history_compare import compare_runs

        first = (qs.get("before") or [""])[0]
        second = (qs.get("after") or [""])[0]
        if (
            not first.isascii()
            or not first.isdecimal()
            or not second.isascii()
            or not second.isdecimal()
            or not 0 < int(first) < 2**63
            or not 0 < int(second) < 2**63
        ):
            raise ValueError("before/after must be positive run IDs")
        before, after = rh.run_detail(first), rh.run_detail(second)
        if before is None or after is None:
            handler._json(404, {"ok": False, "error": "history run not found"})
        else:
            handler._json(200, {"ok": True, "data": compare_runs(before, after)})
    except ValueError as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
    except Exception as exc:
        handler._json(500, {"ok": False, "error": str(exc)})


@_route(_GET_ROUTES, "/api/history/run")
def _get_history_run(handler, p, qs):
    try:
        detail = rh.run_detail((qs.get("id") or ["0"])[0])
        if detail is None:
            handler._json(404, {"ok": False, "error": "run 不存在"})
        else:
            handler._json(200, {"ok": True, "data": detail})
    except ValueError as e:
        handler._json(400, {"ok": False, "error": str(e)})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/history/case")
def _get_history_case(handler, p, qs):
    try:
        cid = (qs.get("id") or [""])[0]
        limit = rh.validate_history_parameter(
            (qs.get("limit") or ["20"])[0],
            name="limit",
            maximum=rh.MAX_HISTORY_LIMIT,
        )
        handler._json(200, {"ok": True, "data": rh.case_history(cid, limit)})
    except ValueError as e:
        handler._json(400, {"ok": False, "error": str(e)})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/history/summary")
def _get_history_summary(handler, p, qs):
    try:
        days = rh.validate_history_parameter(
            (qs.get("days") or ["30"])[0],
            name="days",
            maximum=rh.MAX_SUMMARY_DAYS,
        )
        handler._json(200, {"ok": True, "data": rh.summary(days)})
    except ValueError as e:
        handler._json(400, {"ok": False, "error": str(e)})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/coverage")
def _get_coverage(handler, p, qs):
    try:
        cov_file = PACK_DATA_DIR / "coverage.json" if PACK_DATA_DIR else None
        if cov_file is None:
            handler._json(404, {"ok": False, "error": "[incomplete] 所选 pack 未配置 PLATFORM_PACK_DATA_DIR"})
            return
        if cov_file.exists():
            handler._json(200, {"ok": True, "data": json.loads(cov_file.read_text(encoding="utf-8"))})
        else:
            handler._json(
                404,
                {"ok": False, "error": "coverage.json 不存在，请先运行 scripts/gen_apifox_coverage_wiki.py"},
            )
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/identity-pool")
def _get_identity_pool(handler, p, qs):
    try:
        from identity_pool import panel_snapshot

        handler._json(200, {"ok": True, "data": panel_snapshot()})
    except Exception as e:
        handler._json(
            500,
            {
                "ok": False,
                "error": f"账号池状态暂不可用（{type(e).__name__}）",
            },
        )


@_route(_GET_ROUTES, "/api/env-preflight")
def _get_env_preflight(handler, p, qs):
    try:
        platform_paths.install(REPO)
        from check_env import build_preflight_report

        handler._json(200, {"ok": True, "data": build_preflight_report()})
    except Exception as e:
        handler._json(
            500,
            {
                "ok": False,
                "error": f"环境预检暂不可用（{type(e).__name__}）",
            },
        )


@_route(_GET_ROUTES, "/api/insights/actions")
def _get_insights_actions(handler, p, qs):
    try:
        from insights_actions import build_action_sections

        warnings = []
        cov_file = PACK_DATA_DIR / "coverage.json" if PACK_DATA_DIR else None
        coverage = json.loads(cov_file.read_text(encoding="utf-8")) if cov_file and cov_file.exists() else {}
        if not coverage:
            warnings.append(
                "覆盖索引不可用；配置 PLATFORM_PACK_DATA_DIR 后运行 python3 scripts/gen_apifox_coverage_wiki.py 生成。"
            )

        scorecard = {}
        platform_paths.install(REPO)
        try:
            from coverage_scorecard import build_scorecard

            scorecard = build_scorecard("", False)
        except Exception as exc:
            warnings.append(
                f"候选评分卡不可用（{type(exc).__name__}）；可运行 python3 scripts/coverage_scorecard.py 排查。"
            )

        issue_runs = []
        run_details = {}
        try:
            recent = rh.recent_runs(50)
            issue_runs = [
                run
                for run in recent
                if run.get("status") in ("failed", "skipped", "incomplete")
                or any(int(run.get(key) or 0) for key in ("failed", "skipped", "incomplete"))
            ]
            for run in issue_runs[:20]:
                detail = rh.run_detail(run.get("id"))
                if detail:
                    run_details[int(run["id"])] = detail
        except Exception as exc:
            warnings.append(f"运行历史暂不可用（{type(exc).__name__}）；请到「回归历史」查看服务状态。")
        data = build_action_sections(coverage, scorecard, issue_runs, run_details)
        data["warnings"] = warnings
        handler._json(200, {"ok": True, "data": data})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/apifox/reports")
def _get_apifox_reports(handler, p, qs):
    try:
        handler._json(200, {"ok": True, "data": _list_inspect_reports()})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/apifox/report")
def _get_apifox_report(handler, p, qs):
    try:
        name = (qs.get("file") or qs.get("name") or [""])[0]
        data = _read_inspect_report(name)
        if data is None:
            handler._json(404, {"ok": False, "error": "报告不存在"})
        else:
            handler._json(200, {"ok": True, "data": data})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/db-schema/reports")
def _get_db_schema_reports(handler, p, qs):
    try:
        handler._json(200, {"ok": True, "data": _list_schema_reports()})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/db-schema/report")
def _get_db_schema_report(handler, p, qs):
    try:
        name = (qs.get("file") or qs.get("name") or [""])[0]
        data = _read_schema_report(name)
        if data is None:
            handler._json(404, {"ok": False, "error": "报告不存在"})
        else:
            handler._json(200, {"ok": True, "data": data})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, prefix="/api/error-log/")
def _get_error_log(handler, p, qs):
    handler._json(
        404,
        {
            "ok": False,
            "error": "[incomplete] 当前 pack 未提供可选异常日志审计",
        },
    )


@_route(_GET_ROUTES, "/insights", "/insights.html")
def _get_insights_page(handler, p, qs):
    handler._html((ROOT / "insights.html"))


@_route(_GET_ROUTES, "/api/flaky")
def _get_flaky(handler, p, qs):
    try:
        window = rh.validate_history_parameter(
            (qs.get("window") or ["10"])[0],
            name="window",
            maximum=rh.MAX_HISTORY_WINDOW,
        )
        if not binds_source_version():
            handler._json(200, {"ok": True, "data": rh.flaky_cases(window)})
            return
        report = rh.flaky_report(window)
        payload = {"data": report["cases"], "compared": report["compared"], "excluded": report["excluded"]}
        handler._json(200, {"ok": True, **payload})
    except ValueError as e:
        handler._json(400, {"ok": False, "error": str(e)})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/case-badges")
def _get_case_badges(handler, p, qs):
    try:
        window = rh.validate_history_parameter(
            (qs.get("window") or ["10"])[0],
            name="window",
            maximum=rh.MAX_HISTORY_WINDOW,
        )
        handler._json(200, {"ok": True, "data": rh.case_badges(window)})
    except ValueError as e:
        handler._json(400, {"ok": False, "error": str(e)})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/validate")
def _get_validate(handler, p, qs):
    try:
        handler._json(200, {"ok": True, "data": run_catalog_validation()})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/db-schema/patrol/cache")
def _get_db_schema_patrol_cache(handler, p, qs):
    try:
        cache_file = PACK_DATA_DIR / "db_schema_patrol_cache.json" if PACK_DATA_DIR else None
        if cache_file and cache_file.exists():
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            handler._json(200, {"ok": True, "data": data})
        else:
            handler._json(200, {"ok": True, "data": None})
    except Exception as e:
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_GET_ROUTES, "/api/catalog/revision")
def _get_catalog_revision(handler, p, qs):
    handler._json(200, {"ok": True, "data": catalog_revision_payload()})


@_route(_GET_ROUTES, "/api/catalog")
def _get_catalog(handler, p, qs):
    lite = handler._qs_flag(qs, "lite")
    payload = cat.catalog(lite=lite)
    payload["packs"] = panel_pack_summaries(cat.PACKS)
    payload["catalogRevision"] = CATALOG_REVISION
    handler._json(200, {"ok": True, "data": payload})


@_route(_POST_ROUTES, "/api/execution/cancel")
def _post_execution_cancel(handler, path, data):
    job = jobs.get_store().cancel(data.get("id"))
    handler._json(200 if job else 404, {"ok": bool(job), "data": job, "error": None if job else "任务不存在"})


@_route(_POST_ROUTES, "/api/catalog/reload")
def _post_catalog_reload(handler, path, data):
    try:
        info = reload_catalog_registry(reason="http-post")
    except CatalogReloadBusy as exc:
        handler._json(409, {"ok": None, "status": "incomplete", "error": str(exc)})
    else:
        handler._json(200, {"ok": True, "data": info})


@_route(_POST_ROUTES, "/api/run")
def _post_run(handler, path, data):
    result = _run_panel_request(data, batch=True)
    handler._json(200, {"ok": True, "data": result})


@_route(_POST_ROUTES, "/api/run-case")
def _post_run_case(handler, path, data):
    result = _run_panel_request(data, batch=False)
    handler._json(200, {"ok": True, "data": result})


@_route(_POST_ROUTES, "/api/db-schema/sync-stream", "/api/db-schema/patrol-stream")
def _post_db_schema_stream(handler, path, data):
    try:
        (_schema_sync_sse if path.endswith("/sync-stream") else _schema_patrol_sse)(handler)
    except (BrokenPipeError, ConnectionResetError):
        logging.getLogger(__name__).info("schema stream disconnected")
    except Exception:
        logging.getLogger(__name__).exception("schema stream failed")
        handler.wfile.write('data: {"type":"error","error":"巡检失败，请查看服务日志"}\n\n'.encode("utf-8"))
        handler.wfile.flush()
    finally:
        handler.close_connection = True


@_route(_POST_ROUTES, "/api/db-schema/sync")
def _post_db_schema_sync(handler, path, data):
    try:
        platform_paths.install(REPO)
        import sync_db_schema as sds

        result = sds.sync_schema(dry_run=False, json_output=False)
        result["timestamp"] = int(time.time())
        handler._json(200, result)
    except Exception as e:
        logging.getLogger(__name__).error("数据库结构同步失败：%s", redact_secrets(str(e)))
        handler._json(500, {"ok": False, "error": str(e)})


@_route(_POST_ROUTES, "/api/apifox/sync")
def _post_apifox_sync(handler, path, data):
    script = REPO / "scripts" / "run_apifox_inspection.py"
    if not script.is_file():
        script = REPO / "scripts" / "sync_apifox_integrated.py"
    if not script.is_file():
        handler._json(500, {"ok": False, "error": "缺少 scripts/run_apifox_inspection.py"})
    else:
        cmd = [sys.executable, str(script), "--json"]
        if data.get("skipFetch"):
            cmd.append("--skip-fetch")
        if data.get("skipSafe"):
            cmd.append("--skip-safe")
            cmd.append("--skip-safe-reason=ui")
        p = subprocess.run(
            cmd,
            cwd=str(REPO),
            capture_output=True,
            text=True,
            timeout=900,
        )
        try:
            payload = json.loads(p.stdout or "{}")
        except json.JSONDecodeError:
            payload = {"ok": False, "error": (p.stderr or p.stdout or "sync 脚本无输出")[:500]}
        if p.returncode != 0 and payload.get("ok") is not False:
            payload["ok"] = False
            payload.setdefault("error", (p.stderr or "sync 失败")[:500])
        handler._json(200 if payload.get("ok") else 500, payload)


class H(BaseHTTPRequestHandler):
    io_timeout_seconds = 10

    def setup(self):
        super().setup()
        # An incomplete body or a blocked response must not hold shutdown forever.
        self.connection.settimeout(self.io_timeout_seconds)

    def log_message(self, format_string, *args):
        # Do not log query strings, headers, credentials or request bodies.
        logging.getLogger(__name__).info(
            "request=%s method=%s status=%s",
            getattr(self, "request_id", "-"),
            getattr(self, "command", "-"),
            args[1] if len(args) > 1 else "-",
        )

    def _authorize(self, *, mutation=False):
        self.request_id = uuid.uuid4().hex
        path = urlparse(self.path).path
        try:
            authorize(
                self.headers,
                port=self.server.server_port,
                token=self.server.session_token,
                api=path.startswith("/api/"),
                session=path == "/api/session",
                mutation=mutation,
                panel_navigation=not mutation and _panel_navigation(self, path),
            )
        except RequestRejected as exc:
            self.close_connection = True
            self._json(exc.status, {"ok": False, "error": str(exc)})
            return False
        return True

    def _diagnostic_allowed(self, path):
        from pack_registry import diagnostic_capabilities

        capability = (
            "contract"
            if path.startswith("/api/apifox/") or path == "/api/coverage"
            else "database"
            if path.startswith("/api/db-schema/")
            else None
        )
        if capability and capability not in diagnostic_capabilities(cat.PACKS[0]):
            self._json(404, {"ok": None, "status": "incomplete", "error": "当前 Pack 未声明该诊断能力"})
            return False
        return True

    def _html(self, path):
        page = path.read_text(encoding="utf-8")
        # Load before inline scripts and any other fetch wrappers.
        page = page.replace("<head>", '<head><script src="/assets/security-client.js"></script>', 1)
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, payload, no_cache=True):
        known_stop = code == 503 and payload.get("status") == "incomplete" and payload.get("ok") is None
        if code >= 500 and not known_stop:
            request_id = getattr(self, "request_id", uuid.uuid4().hex)
            logging.getLogger(__name__).error(
                "request=%s internal_error=%r", request_id, redact_secrets(payload.get("error"))
            )
            payload = {"ok": False, "error": "服务内部错误，请查看服务日志", "requestId": request_id}
        b = jdump(payload)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if no_cache:
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _qs_flag(self, qs, key):
        return (qs.get(key) or ["0"])[0].lower() in ("1", "true", "yes")

    def _body(self):
        n = int(self.headers.get("Content-Length", 0))
        if not n:
            return {}
        try:
            raw = self.rfile.read(n)
        except (TimeoutError, socket.timeout) as exc:
            self.close_connection = True
            raise RequestRejected(408, "请求体读取超时，操作未开始") from exc
        if len(raw) != n:
            raise ValueError("请求体不完整")

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("请求 JSON 不允许重复键")
                result[key] = value
            return result

        def finite_number(text):
            value = float(text)
            if not math.isfinite(value):
                raise ValueError("请求 JSON 数字须为有限值")
            return value

        def reject_constant(text):
            raise ValueError("请求 JSON 不允许非有限数字")

        return json.loads(
            raw.decode("utf-8"), object_pairs_hook=pairs, parse_float=finite_number, parse_constant=reject_constant
        )

    def _serve_repo_asset(self, rel, *, asset_root=None):
        rel = rel.lstrip("/")
        if not rel or ".." in rel.split("/"):
            self.send_error(403)
            return
        asset_root = Path(asset_root or REPO / "assets").resolve()
        fp = (asset_root / rel).resolve()
        if not fp.is_relative_to(asset_root):
            self.send_error(403)
            return
        if not fp.is_file():
            self.send_error(404)
            return
        suffix = fp.suffix.lower()
        ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        if suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif suffix == ".svg":
            ctype = "image/svg+xml"
        b = fp.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._authorize():
            return
        try:
            target = urlparse(self.path)
            port = self.server.server_port
            if (
                not (target.scheme or target.netloc or target.fragment)
                and _panel_navigation(self, target.path)
                and self.headers.get("Host", "").lower() == f"127.0.0.1:{port}"
            ):
                self.send_response(307)
                self.send_header("Location", f"http://localhost:{port}{self.path}")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._dispatch_GET()
        except (BrokenPipeError, ConnectionResetError):
            logging.getLogger(__name__).info("request=%s disconnected", self.request_id)
        except Exception:
            logging.getLogger(__name__).exception("request=%s GET failed", self.request_id)
            self._json(500, {"error": "GET handler failed"})

    def _dispatch_GET(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        route = _find_route(_GET_OPEN_ROUTES, p.path)
        if route:
            return route(self, p, qs)
        if p.path in ("/api/catalog/reload", "/api/db-schema/sync-stream", "/api/db-schema/patrol-stream") or (
            p.path == "/api/catalog" and self._qs_flag(qs, "reload")
        ):
            self._json(405, {"ok": False, "error": "此操作须使用 POST"})
            return
        if not self._diagnostic_allowed(p.path):
            return
        # Core routes cannot be replaced by a Pack; the remaining ones are tried after its extensions.
        route = _find_route(_GET_CORE_ROUTES, p.path)
        if route:
            return route(self, p, qs)
        if dispatch_panel_extensions(PANEL_EXTENSIONS, "GET", self, p.path, qs):
            return
        route = _find_route(_GET_ROUTES, p.path)
        if route:
            return route(self, p, qs)
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if not self._authorize(mutation=True):
            return
        try:
            with self.server.mutation_slot() as allowed:
                if not allowed:
                    self._json(503, {"ok": None, "status": "incomplete", "error": "服务正在等待任务清理，请稍后重试"})
                    return
                self._dispatch_POST()
        except (BrokenPipeError, ConnectionResetError):
            logging.getLogger(__name__).info("request=%s disconnected", self.request_id)

    def _dispatch_POST(self):
        try:
            path = urlparse(self.path).path
            if not self._diagnostic_allowed(path):
                return
            data = self._body()
            if not isinstance(data, dict):
                self._json(400, {"ok": False, "error": "请求 JSON 须为对象"})
                return
            if dispatch_panel_extensions(PANEL_EXTENSIONS, "POST", self, path, {}, data):
                return
            route = _find_route(_POST_ROUTES, path)
            if route:
                route(self, path, data)
            else:
                self._json(404, {"ok": False, "error": "not found"})
        except jobs.RequestConflict as e:
            self._json(409, {"ok": False, "error": str(e)})
        except RequestRejected as e:
            self._json(e.status, {"ok": None, "status": "incomplete", "error": str(e)})
        except ValueError as e:
            self._json(400, {"ok": False, "error": str(e)})
        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)})


@cat.registry_read
def _validate_panel_execution(data, *, batch):
    mode = data.get("mode", "safe")
    if mode not in ("safe", "live"):
        raise ValueError("mode 必须是 safe 或 live")
    if batch:
        suite = data.get("suite")
        if suite is not None and (not isinstance(suite, str) or suite not in {s["id"] for s in cat.SUITES}):
            raise ValueError("suite 不存在")
        live = mode == "live" or any(cat.case_writes_data(case) for case in cat.selected_cases(mode, suite))
        confirmation = suite or "all"
    else:
        case_id = data.get("id")
        if not isinstance(case_id, str) or case_id not in cat._CAT:
            raise ValueError("case id 不存在")
        live = cat.case_writes_data(cat._CAT[case_id])
        confirmation = case_id
    if live and (os.environ.get("PLATFORM_ALLOW_LIVE") != "1" or data.get("confirmLive") != confirmation):
        raise ValueError("LIVE 须设置 PLATFORM_ALLOW_LIVE=1 并以 confirmLive 确认 case ID / suite（全量为 all）")


_CASE_SYNC_ATTEMPTS = 3
_CODE_GATE_LABEL = "运行源码"


def _sync_case_sources_before_run():
    """Reload drifted case sources before execution; return a block reason on failure.

    Only case modules can be refreshed in-process. Core/helper/Adapter drift is
    left to the post-run gate, which never lets such a run count as passed.
    """
    pending = case_reload_pending()
    if not pending and not cat._RELOAD_FAILED:
        return [], None
    try:
        reload_catalog_registry(reason="pre-run", wait=True)
    except (jobs.JobCancelled, jobs.JobTimedOut):
        raise
    except Exception as exc:
        detail = redact_secrets(f"{type(exc).__name__}: {exc}")
        return pending, f"执行前重载案例源码失败（{detail}），未执行旧代码；修复案例源码后重试"
    return pending, None


def _gate_case_result(case_result, reason):
    normalized = normalize_case_result(case_result)
    if normalized.get("status") != "passed":
        return case_result
    gated = dict(normalized)
    gated["subs"] = list(normalized.get("subs") or []) + [incomplete_sub(_CODE_GATE_LABEL, reason)]
    return normalize_case_result(gated)


def _apply_code_gate(result, reason, *, batch):
    """Downgrade passes produced by stale Core/helper/Adapter code to incomplete."""
    if not batch:
        return {**_gate_case_result(result, reason), "codeGate": reason}
    cases = [_gate_case_result(case, reason) for case in result.get("cases") or []]
    gated = {**result, "cases": cases, **summarize_cases(cases), "codeGate": reason}
    if result.get("executionStatus") and gated["status"] != "failed":
        gated["status"] = "incomplete"
    return gated


def _blocked_panel_result(data, reason, *, batch):
    """Record an unexecuted request whose case sources could not be brought current."""

    def blocked(case_id):
        return normalize_case_result(
            {
                "id": case_id,
                "ok": None,
                "status": "incomplete",
                "subs": [{**incomplete_sub("案例重载", reason), "executed": False}],
            }
        )

    if batch:
        cases = [blocked(case["id"]) for case in cat.selected_cases(data.get("mode", "safe"), data.get("suite"))]
        return {
            "mode": data.get("mode", "safe"),
            "suite": data.get("suite"),
            "cases": cases,
            **summarize_cases(cases),
            "ok": None,
            "status": "incomplete",
        }
    return blocked(data.get("id"))


@cat.registry_read
def _execution_target(data, *, batch):
    """任务涉及的案例。只存进任务库，供进程意外退出后补写历史。"""
    if not batch:
        case = cat._CAT[data["id"]]
        return {"mode": case.get("mode", "safe"), "suite": case.get("suite"), "caseIds": [data["id"]]}
    mode, suite = data.get("mode", "safe"), data.get("suite")
    return {
        "mode": mode,
        "suite": suite,
        "caseIds": [case["id"] for case in cat.selected_cases(mode, suite) if cat.case_writes_data(case)],
    }


def _record_interrupted_job(job):
    """面板启动时为上次进程退出时正在执行的案例补一条未完成历史。

    批量任务不知道停在哪一条，已完成的结果也没有落库，所以本批所有写数据的案例都记为结果不明；
    只读案例没有待查的写入，不补，避免把没跑过的显示成跑过。
    """
    if job["kind"] not in ("catalog-case", "catalog-batch"):
        return
    metadata = dict(job["meta"])
    target = metadata.pop("executionTarget", None)
    if not isinstance(target, dict):
        logging.getLogger(__name__).warning("中断任务 %s 没有记录案例编号，无法补写历史", job["id"])
        return
    identifiers = list(target["caseIds"])
    detail = "面板进程在执行中退出，未取得完成结果，不推断业务操作已回滚"
    if job["kind"] == "catalog-batch":
        # 排队期间目录可能重载过，合并当前目录里符合条件的案例。
        identifiers += [
            case["id"]
            for case in cat.selected_cases(target["mode"], target["suite"])
            if cat.case_writes_data(case) and case["id"] not in identifiers
        ]
        detail = "面板进程在批量执行中退出，无法确认本案例是否已执行，不推断业务操作已回滚"
    if identifiers:
        cases = [
            {"id": identifier, "ok": None, "status": "incomplete", "subs": [incomplete_sub("执行中断", detail)]}
            for identifier in identifiers
        ]
        rh.record_interrupted(
            {"mode": target["mode"], "suite": target["suite"], "cases": cases}, {**metadata, "executionId": job["id"]}
        )


_CASE_JOBS = ("catalog-case", "catalog-batch")
# 结果本身存不进历史时的错误，重试也不会成功；锁超时等可以重试的错误不在内。
_UNSTORABLE = (sqlite3.InterfaceError, sqlite3.ProgrammingError, sqlite3.IntegrityError, sqlite3.DataError)
# 补写历史、以及重跑取得资源后的最后一次判断，同一时间只由一个线程做。
_HISTORY_GATE = threading.RLock()
# 已经开始、但还没有取得案例资源的重跑；它们互相不算“正在执行”，否则同时开始的两个会都不执行。
_WAITING_RERUNS = set()


@contextmanager
def _waiting_rerun(is_rerun):
    identifier = jobs.current_job_id()
    if is_rerun:
        _WAITING_RERUNS.add(identifier)
    try:
        yield
    finally:
        _WAITING_RERUNS.discard(identifier)


def _record_late(job, target, cases):
    """补写一次执行。环境与参数以任务开始时记下的为准；recordedLate 表示它在历史里的先后不代表执行先后。"""
    result = job["result"]
    started = {key: value for key, value in job["meta"].items() if key != "executionTarget"}
    late = {"executionId": job["id"], "recordedLate": True}
    run = {"mode": target["mode"], "suite": target["suite"], "executionStatus": result.get("executionStatus")}
    saved = {
        "duration_ms": int((job["updated_at"] - job["created_at"]) * 1000),
        "ts": int(job["updated_at"]),
        "live": False,
    }
    try:
        metadata = {**started, **(result.get("executionMetadata") or {}), **late}
        return rh.record_run({**run, "cases": cases}, metadata=metadata, **saved)
    except (TypeError, ValueError, OverflowError, *_UNSTORABLE) as exc:
        # 结果里有历史库存不了的内容，重试也不会成功：只留一条未完成记录，提醒使用人核对。
        logging.getLogger(__name__).error("任务 %s 的结果存不进历史：%s", job["id"], redact_secrets(str(exc)))
        detail = "执行结果的格式存不进历史，无法确认是否成功，请查看任务 %s" % job["id"]
        step = {"label": "执行结果", "ok": None, "status": "incomplete", "detail": detail}
        rows = [{"id": name, "ok": None, "status": "incomplete", "subs": [step]} for name in _case_ids(target, cases)]
        return rh.record_run({**run, "cases": rows}, metadata={**started, **late}, **saved)


def _case_ids(target, cases):
    return [case["id"] for case in cases if isinstance(case.get("id"), str)] or target["caseIds"]


def _save_missing_history():
    """补写已经结束、但当时没有写进历史的执行；返回仍然写不进去的案例编号。"""
    store = jobs.get_store()
    unsaved = set()
    with _HISTORY_GATE:
        for job in store.missing_history():
            target = job["meta"].get("executionTarget")
            if job["kind"] not in _CASE_JOBS or not isinstance(target, dict):
                continue
            result = job["result"]
            cases = result.get("cases") if job["kind"] == "catalog-batch" else [{**result, "id": target["caseIds"][0]}]
            cases = [case for case in cases or [] if isinstance(case, dict)]
            try:
                run_id = rh.run_of_execution(job["id"]) or _record_late(job, target, cases)
                store.history_saved(job["id"], run_id)
            except Exception as exc:
                logging.getLogger(__name__).error("任务 %s 补写历史失败：%s", job["id"], redact_secrets(str(exc)))
                unsaved.update(target["caseIds"], _case_ids(target, cases))
    return unsaved


def _unsettled_execution(case_id):
    """本案例还有没写进历史的执行时返回原因：这时看历史判断不出最近一次的结果。"""
    current = jobs.current_job_id()
    for job in jobs.get_store().executing(_CASE_JOBS):
        if job["id"] == current or (current is not None and job["id"] in _WAITING_RERUNS):
            continue
        if case_id in (job["meta"].get("executionTarget") or {}).get("caseIds", []):
            return "这个案例正在执行（任务 %s），请等它结束后再重跑" % job["id"]
    if case_id in _save_missing_history():
        return "之前的执行结果没有写进历史，暂时判断不出操作结果，请查看服务日志"
    return None


def _flow_execution(data, *, batch):
    """返回 (是否要建立步骤会话, 是否逐步执行)。Pack 没有登记流程时不看这些字段，行为不变。"""
    _pack_id, registry = _flow_registry()
    if registry is None:
        return False, False
    stepwise, known = data.get("stepwise", False), not batch and data["id"] in registry.flows
    if type(stepwise) is not bool:
        raise ValueError("stepwise 必须是布尔值")
    if (batch and "flow" in data) or (stepwise and not known):
        raise ValueError("只有登记过的单条流程可以带 flow 或逐步执行")
    if stepwise and data.get("background") is not True:
        raise ValueError("逐步执行必须在后台运行")
    if known and "flow" in data:
        reason = registry.blocked(data["id"])
        if reason:
            raise ValueError("现在不能执行：" + reason)
    return known, stepwise


@cat.registry_read
def _execution_timeout(data, *, is_flow, stepwise):
    """请求写明的时限优先；流程可以自己声明，逐步执行时不低于逐步执行的默认值。"""
    if "timeoutSeconds" in data:
        return data["timeoutSeconds"]
    declared = cat._CAT[data["id"]].get("timeoutSeconds") if is_flow else None
    timeout = DEFAULT_EXECUTION_TIMEOUT if declared is None else declared
    return max(timeout, STEPWISE_EXECUTION_TIMEOUT) if stepwise else timeout


def _flow_session(is_flow, stepwise):
    if not is_flow:
        return nullcontext()
    from flow_kit import stepping

    # 收尾动作在 cleanup_context 里执行，那时没有当前任务，不再停下来等人。
    return stepping.session(
        jobs.current_job_id(),
        stepwise=stepwise,
        checkpoint=jobs.checkpoint,
        controlled=lambda: jobs.current_job_id() is not None,
    )


def _run_panel_request(data, *, batch, metadata_extra=None, precheck=None):
    """唯一执行入口。metadata_extra 写入历史；precheck 返回非空结果时不执行，取得案例资源后还会再判断一次。"""
    _validate_panel_execution(data, batch=batch)
    is_flow, stepwise = _flow_execution(data, batch=batch)
    timeout_seconds = _execution_timeout(data, is_flow=is_flow, stepwise=stepwise)
    options = _panel_execution_options(data)
    extra = dict(metadata_extra or {})
    payload = {**{key: value for key, value in data.items() if key != "requestId"}, **extra}
    with cat.REGISTRY_LOCK.read():
        metadata = {**execution_metadata(options), **extra, "executionTarget": _execution_target(data, batch=batch)}
    if stepwise:
        metadata["executionTarget"]["stepwise"] = True  # 只存进任务库，不进历史

    @_waiting_rerun(precheck is not None)
    def execute():
        with _flow_session(is_flow, stepwise):
            return execute_current()

    def execute_current():
        reloaded = set()
        reason = None
        for _attempt in range(_CASE_SYNC_ATTEMPTS):
            pending, reason = _sync_case_sources_before_run()
            reloaded.update(pending)
            if reason:
                break
            with cat.REGISTRY_LOCK.read():
                if not cat._RELOAD_FAILED and not case_reload_pending():
                    return execute_locked(sorted(reloaded))
            reason = "案例源码在执行前持续变化，重载 %d 次后仍与磁盘不一致；未执行旧代码，请保存完成后重试" % (
                _CASE_SYNC_ATTEMPTS
            )
        with cat.REGISTRY_LOCK.read():
            return execute_locked(sorted(reloaded), blocked_reason=reason)

    def execute_locked(reloaded, blocked_reason=None):
        stopped = precheck() if precheck else None
        if stopped is not None:
            return stopped
        _validate_panel_execution(data, batch=batch)
        captured_metadata = {**execution_metadata(options), **extra}
        stale_reason = None if blocked_reason else stale_code_reason(captured_metadata)
        captured_metadata["codeGate"] = {
            "outcome": "blocked" if blocked_reason else "downgraded" if stale_reason else "current",
            "reason": blocked_reason or stale_reason,
            "reloadedCaseSources": reloaded,
        }
        if jobs.current_job_id() is not None:
            captured_metadata["executionId"] = jobs.current_job_id()
        t0 = time.monotonic()
        declined = []

        def ready():
            with _HISTORY_GATE:
                declined.extend(value for value in [precheck()] if value is not None)
                if not declined:
                    _WAITING_RERUNS.discard(jobs.current_job_id())
            return declined[0] if declined else None

        if blocked_reason:
            result = _blocked_panel_result(data, blocked_reason, batch=batch)
        else:
            try:
                result = (
                    cat.run_all(data.get("mode", "safe"), data.get("suite"), execution_options=options)
                    if batch
                    else cat.exec_case(
                        data.get("id"), execution_options=options, **({"ready": ready} if precheck else {})
                    )
                )
            except BaseException as exc:
                # 已开始的案例被取消、超时或中断：先留下未完成记录，再原样抛出信号。
                name = "partial_run" if batch else "partial_result"
                partial = getattr(exc, name, None)
                if isinstance(partial, dict):
                    setattr(exc, name, finish(partial, captured_metadata, t0, stale_reason=stale_reason))
                raise
        if declined:
            return declined[0]
        result = dict(result)
        try:
            # 明确未完成并写了原因的结果已经是“结果不明”，保持原样，不能因为同时被停止就变成失败。
            if not (declared_incomplete(result) and result.get("error")):
                jobs.checkpoint()
        except (jobs.JobCancelled, jobs.JobTimedOut) as exc:
            # 已失败的仍是失败，但要写明期间被停止：案例可能把停止信号当成普通错误处理了。
            result = jobs.stopped_result(result, exc)
        return finish(result, captured_metadata, t0, stale_reason=stale_reason, blocked_reason=blocked_reason)

    def finish(result, captured_metadata, t0, *, stale_reason=None, blocked_reason=None):
        """按代码版本门禁定级并写入历史；写入失败如实标出，不影响执行结果。"""
        if stale_reason and not result.get("error"):
            result = _apply_code_gate(result, stale_reason, batch=batch)
        elif blocked_reason:
            result["codeGate"] = blocked_reason
        result["executionMetadata"] = captured_metadata
        try:
            case_meta = None
            if not batch:
                case_meta = cat._CAT.get(data.get("id"))
                if not case_meta:
                    return result
                if result.get("error") and not declared_incomplete(result):
                    result["ok"] = False
                result.setdefault("suite", case_meta.get("suite"))
            duration_ms = int((time.monotonic() - t0) * 1000)
            result["runId"] = (
                rh.record_run(result, source="panel", duration_ms=duration_ms)
                if batch
                else rh.record_case(result, source="panel", mode=case_meta.get("mode", "safe"), duration_ms=duration_ms)
            )
            result["historySaved"] = True
        except Exception as exc:
            result["historySaved"] = False
            result["historyError"] = "历史保存失败，请查看服务日志"
            logging.getLogger(__name__).error(
                "案例/批次 %s 历史保存失败：%s", data.get("id") or data.get("suite"), redact_secrets(str(exc))
            )
        return result

    if data.get("background") is True:
        identifier = jobs.start_background_job(
            kind="catalog-batch" if batch else "catalog-case",
            request_id=data.get("requestId"),
            payload=payload,
            operation=lambda _id, _store: execute(),
            metadata=metadata,
            timeout_seconds=timeout_seconds,
        )
        job = jobs.get_store().get(identifier)
        return {
            "ok": None,
            "status": "incomplete",
            "pending": job["status"] in jobs.ACTIVE,
            "executionId": identifier,
            "executionStatus": job["status"],
            "result": job.get("result"),
        }
    return jobs.run_idempotent(
        kind="catalog-batch" if batch else "catalog-case",
        request_id=data.get("requestId"),
        payload=payload,
        operation=execute,
        metadata=metadata,
        timeout_seconds=timeout_seconds,
    )


@cat.registry_view
def _find_case(case_id):
    return cat._CAT.get(case_id)


def _write_refusal():
    if os.environ.get("PLATFORM_ALLOW_LIVE") != "1":
        return "写数据没有开启：需要设置 PLATFORM_ALLOW_LIVE=1"
    return None


@contextmanager
def _flow_writing(keys):
    """准备数据时占用的资源；Pack 没有指定时与写数据的案例共用整个 Pack 的写锁。"""
    exclusive = keys if keys is not None else ["pack:" + pack["id"] + ":write" for pack in cat.PACKS]
    with cat.REGISTRY_LOCK.read(), cat.resource_guard(exclusive=exclusive):
        yield


def _install_flow_kit(read_evidence, flow_history):
    """挂上通用流程的接口；Pack 没有登记流程时，这些路径照旧不存在。"""
    from flow_kit import routes

    def serves(path):
        return (path == "/api/flows" or path.startswith("/api/flows/")) and _flow_registry()[1] is not None

    def answer(handler, method, path, query, body=None):
        pack_id, registry = _flow_registry()

        def history(case_ids, number):
            rows = flow_history(case_ids, number, pack_id)
            return [{**row, "caseName": (_find_case(row["caseId"]) or {}).get("desc")} for row in rows]

        host = routes.Host(
            registry=registry,
            find_case=_find_case,
            writes_data=cat.case_writes_data,
            write_refusal=_write_refusal,
            get_job=lambda job_id: jobs.get_store().get(job_id),
            start_job=jobs.start_background_job,
            writing=_flow_writing,
            checkpoint=jobs.checkpoint,
            read_evidence=read_evidence,
            redact=redact_secrets,
            history=history,
        )
        if not routes.dispatch(host, handler, method, path, query, body):
            handler._json(404, {"ok": False, "error": "not found"})

    @_route(_GET_CORE_ROUTES, when=serves)
    def _get_flows(handler, p, qs):
        answer(handler, "GET", p.path, parse_qs(p.query, keep_blank_values=True))

    @_route(_POST_ROUTES, when=serves)
    def _post_flows(handler, path, data):
        answer(handler, "POST", path, {}, data)


def _install_flow_steps():
    """把平台能力交给可选的流程步骤模块；模块本身不导入 server。"""
    from execution_provenance import environment_fields
    from flow_steps import rerun, routes
    from flow_steps.store import EvidenceStore

    store = EvidenceStore(rh.connection, redact_secrets)
    host = rerun.Host(
        read_case_result=store.case_result,
        read_latest_result=store.latest_case_result,
        has_receipt=lambda request_id: jobs.get_store().request_receipt(request_id, kind="catalog-case") is not None,
        current_environment=environment_fields,
        is_readonly=lambda: False,
        live_enabled=lambda: os.environ.get("PLATFORM_ALLOW_LIVE") == "1",
        find_case=_find_case,
        build_options=_panel_execution_options,
        code_fingerprint=lambda: execution_metadata().get("codeFingerprint"),
        run_case=lambda data, **extra: _run_panel_request(data, batch=False, **extra),
        unsettled=_unsettled_execution,
        extensions=lambda: PANEL_EXTENSIONS,
        artifact_root=artifact_path,
        redact=redact_secrets,
        encode=jdump,
    )
    routes.install(
        lambda path: _route(_GET_CORE_ROUTES, path),
        lambda path: _route(_POST_ROUTES, path),
        host,
        rh.run_detail,
        store.with_evidence,
    )

    def live_evidence(reference, step):
        from flow_kit.routes import Refused

        try:
            return rerun.read_step_evidence(host, reference, step)
        except rerun.RerunRejected as exc:
            raise Refused(exc.status, exc.reason) from exc

    _install_flow_kit(live_evidence, store.flow_history)


if flow_steps_enabled(cat.PACKS[0]):
    _install_flow_steps()


class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return redact_secrets(super().format(record))


def main():
    parser = argparse.ArgumentParser(description="TestDock 当前项目面板")
    parser.add_argument("--pack", default=cat.PACKS[0]["id"])
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    if args.pack != cat.PACKS[0]["id"] or args.port != PORT:
        parser.error("启动标签与所选项目 / PLATFORM_PANEL_PORT 不一致")
    logging.basicConfig(level=logging.INFO)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    store = jobs.get_store()
    recovered = store.recover(_record_interrupted_job)
    try:
        _save_missing_history()
    except Exception as exc:
        logging.getLogger(__name__).error("补写历史失败，重跑写数据案例前会再试：%s", redact_secrets(str(exc)))
    pruned = store.prune()  # 补写之后再清理，否则停用较久的面板会先丢掉还没写进历史的结果
    logging.getLogger(__name__).info("任务存储就绪：中断 %d，清理 %d", recovered, pruned)
    _start_catalog_watcher()
    for _pack_id, extension in PANEL_EXTENSIONS:
        startup = getattr(extension, "startup", None)
        if callable(startup):
            startup()
    httpd = PanelHTTPServer(("127.0.0.1", PORT), H)
    httpd.daemon_threads = True
    previous_handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    for number in previous_handlers:
        signal.signal(number, lambda _number, _frame: httpd.request_shutdown())
    print("测试面板已启动: http://localhost:%d" % PORT)
    print("用例目录: 监听 *_cases.py 变更并自动热重载 (revision 轮询 /api/catalog/revision)")
    try:
        httpd.serve_forever(poll_interval=0.1)
    finally:
        httpd.request_shutdown()
        httpd.wait_for_shutdown()
        httpd.server_close()
        for number, handler in previous_handlers.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    main()
