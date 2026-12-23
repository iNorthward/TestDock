# -*- coding: utf-8 -*-
"""测试结果落库（SQLite）：run history + flaky 检测。

- 库文件：当前 Pack 的数据目录/run_history.db（gitignore）
- 表结构：
    runs(id, ts, mode, suite, source, passed, failed, skipped, incomplete, total, status, duration_ms)
    case_results(id, run_id, case_id, ok, status, subs_json, ts)
- 入口：
    record_run(result, source, duration_ms)  # result 为 catalog.run_all 的返回
    record_case(case_result, source)         # 单条用例（面板"运行"按钮）
    recent_runs(limit) / run_detail(run_id)
    flaky_cases(window) / flaky_report(window) / case_history(case_id, limit)
"""

import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import _platform_paths
from case_result_status import declared_incomplete, normalize_case_result, summarize_cases
from pack_registry import flow_steps_enabled
from project_paths import runtime_data_path
from identity_pool import redact_secrets
from trust_kit import stability

DB_PATH = runtime_data_path("run_history.db")
_LOCK = threading.Lock()
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_FILES = set()
MAX_HISTORY_LIMIT = 500
MAX_HISTORY_WINDOW = 500
MAX_SUMMARY_DAYS = 3650

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    mode TEXT NOT NULL,
    suite TEXT,
    source TEXT NOT NULL,
    passed INTEGER NOT NULL,
    failed INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    incomplete INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'failed',
    duration_ms INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS case_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    case_id TEXT NOT NULL,
    ok INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'failed',
    subs_json TEXT,
    ts INTEGER NOT NULL,
    duration_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_case_results_case ON case_results(case_id, ts);
CREATE INDEX IF NOT EXISTS idx_case_results_run ON case_results(run_id);
"""


def _migrate(conn):
    run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)")}
    case_cols = {r["name"] for r in conn.execute("PRAGMA table_info(case_results)")}
    if case_cols and "duration_ms" not in case_cols:
        conn.execute("ALTER TABLE case_results ADD COLUMN duration_ms INTEGER")
    if run_cols:
        for name, definition in (
            ("failed", "INTEGER NOT NULL DEFAULT 0"),
            ("skipped", "INTEGER NOT NULL DEFAULT 0"),
            ("incomplete", "INTEGER NOT NULL DEFAULT 0"),
            ("status", "TEXT NOT NULL DEFAULT 'legacy'"),
            ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
        ):
            if name not in run_cols:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {definition}")
    if case_cols and "status" not in case_cols:
        conn.execute("ALTER TABLE case_results ADD COLUMN status TEXT NOT NULL DEFAULT 'legacy'")

    # Reclassify old binary history using the assertion details already stored.
    legacy_cases = conn.execute("SELECT id, case_id, ok, subs_json FROM case_results WHERE status='legacy'").fetchall()
    for row in legacy_cases:
        try:
            subs = json.loads(row["subs_json"] or "[]")
        except (TypeError, ValueError):
            subs = []
        normalized = normalize_case_result(
            {
                "id": row["case_id"],
                "ok": bool(row["ok"]),
                "subs": subs,
            }
        )
        status = normalized["status"]
        conn.execute(
            "UPDATE case_results SET status=?, ok=? WHERE id=?",
            (status, 1 if status == "passed" else 0, row["id"]),
        )

    legacy_runs = conn.execute("SELECT id, passed, total FROM runs WHERE status='legacy'").fetchall()
    for row in legacy_runs:
        statuses = [
            r["status"] for r in conn.execute("SELECT status FROM case_results WHERE run_id=?", (row["id"],)).fetchall()
        ]
        counts = {status: statuses.count(status) for status in ("passed", "failed", "skipped", "incomplete")}
        missing = max(0, int(row["total"]) - len(statuses))
        counts["incomplete"] += missing
        total = max(int(row["total"]), len(statuses))
        run_status = (
            "failed"
            if counts["failed"]
            else "incomplete"
            if counts["skipped"] or counts["incomplete"] or not total
            else "passed"
        )
        conn.execute(
            """UPDATE runs SET passed=?, failed=?, skipped=?, incomplete=?, total=?, status=?
               WHERE id=?""",
            (counts["passed"], counts["failed"], counts["skipped"], counts["incomplete"], total, run_status, row["id"]),
        )


@contextmanager
def _conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with _SCHEMA_LOCK:
            stat = DB_PATH.stat()
            identity = (str(DB_PATH.resolve()), stat.st_dev, stat.st_ino)
            if identity not in _SCHEMA_FILES or stat.st_size == 0:
                conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                _migrate(conn)
                conn.commit()
                _SCHEMA_FILES.add(identity)
        with conn:
            yield conn
    finally:
        conn.close()


connection = _conn  # 可选模块在同一个库里读写自己的表


def _notify_saved(run_id, cases):
    """历史保存后通知可选模块。历史此时已经写好，模块出错只记日志。"""
    if not flow_steps_enabled():
        return
    try:
        from flow_steps.store import EvidenceStore

        with _conn() as conn:
            rows = conn.execute("SELECT id FROM case_results WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        EvidenceStore(connection, redact_secrets).save([(row["id"], case) for row, case in zip(rows, cases)])
    except Exception as exc:
        logging.getLogger(__name__).error("运行 %s 的步骤报文位置保存失败：%s", run_id, redact_secrets(str(exc)))


def validate_history_parameter(value, *, name, maximum):
    """Validate bounded positive history query parameters before constructing SQL."""
    if type(value) is int:
        parsed = value
    elif isinstance(value, str) and 1 <= len(value) <= len(str(maximum)) and value.isascii() and value.isdecimal():
        parsed = int(value)
    else:
        raise ValueError(f"{name} 必须是 1 到 {maximum} 的十进制整数")
    if not 1 <= parsed <= maximum:
        raise ValueError(f"{name} 必须是 1 到 {maximum} 的十进制整数")
    return parsed


def _stored_case(case_result):
    """规范化持久化结果，确保执行异常不会变成通过或丢失详情。

    明确声明未完成的结果保持未完成：写成失败会让人以为业务断言没过，而不是操作结果不明。
    """
    case_result = dict(case_result) if isinstance(case_result, dict) else case_result
    if not isinstance(case_result, dict):
        return normalize_case_result(case_result)
    error = case_result.get("error")
    if error:
        incomplete = declared_incomplete(case_result)
        if not incomplete:
            case_result["ok"] = False
        raw_subs = case_result.get("subs")
        subs = list(raw_subs) if isinstance(raw_subs, list) else []
        if not any(
            isinstance(sub, dict) and sub.get("detail") == str(error) and (incomplete or sub.get("label") == "执行异常")
            for sub in subs
        ):
            entry = (
                {"label": "未完成原因", "ok": None, "status": "incomplete"}
                if incomplete
                else {"label": "执行异常", "ok": False}
            )
            if subs and all(isinstance(sub, dict) and sub.get("executed") is False for sub in subs):
                entry["executed"] = False
            subs.append({**entry, "detail": str(error)})
        case_result["subs"] = subs
    return normalize_case_result(case_result)


def record_run(result, source="panel", duration_ms=None, metadata=None, ts=None, live=True):
    """落库一次批量执行（result 为 catalog.run_all 返回结构）。返回 run_id。live 为 False 表示事后补写。"""
    cases = [_stored_case(case_result) for case_result in (result.get("cases") or [])]
    execution_metadata = metadata if metadata is not None else result.get("executionMetadata")
    if execution_metadata is None:
        from execution_provenance import execution_metadata as capture_metadata

        execution_metadata = capture_metadata(
            {"mode": result.get("mode", "safe"), "suite": result.get("suite"), "source": source}
        )
    if not isinstance(execution_metadata, dict):
        raise ValueError("执行元数据须为对象")
    from execution_provenance import settle_source_version

    execution_metadata = settle_source_version(execution_metadata, [case.get("id") for case in cases], live=live)
    encoded_metadata = json.dumps(redact_secrets(execution_metadata), ensure_ascii=False, allow_nan=False)
    now = int(time.time()) if ts is None else ts  # 补写时用当时结束的时间
    counts = summarize_cases(cases)
    if result.get("executionStatus") in ("cancelled", "timed_out", "interrupted") and not counts["failed"]:
        counts["status"] = "incomplete"
    if result.get("executionStatus"):
        execution_metadata = {**execution_metadata, "executionStatus": result["executionStatus"]}
        encoded_metadata = json.dumps(redact_secrets(execution_metadata), ensure_ascii=False, allow_nan=False)
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            """INSERT INTO runs(ts, mode, suite, source, passed, failed, skipped,
               incomplete, total, status, duration_ms, metadata_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                now,
                result.get("mode", "safe"),
                result.get("suite"),
                source,
                counts["passed"],
                counts["failed"],
                counts["skipped"],
                counts["incomplete"],
                counts["total"],
                counts["status"],
                duration_ms,
                encoded_metadata,
            ),
        )
        run_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO case_results(run_id, case_id, ok, status, subs_json, ts, duration_ms)
               VALUES (?,?,?,?,?,?,?)""",
            [
                (
                    run_id,
                    c.get("id", "?"),
                    1 if c.get("status") == "passed" else 0,
                    c.get("status", "failed"),
                    json.dumps(redact_secrets(c.get("subs") or []), ensure_ascii=False),
                    now,
                    c.get("durationMs"),
                )
                for c in cases
            ],
        )
    _notify_saved(run_id, cases)
    return run_id


def record_case(case_result, source="panel", mode="safe", duration_ms=None, metadata=None):
    """落库单条用例执行，包装成 total=1 的 run。"""
    normalized = _stored_case(case_result)
    ok = 1 if normalized.get("status") == "passed" else 0
    return record_run(
        {
            "mode": mode,
            "suite": normalized.get("suite"),
            "cases": [normalized],
            "executionStatus": case_result.get("executionStatus"),
            "passed": ok,
            "total": 1,
        },
        source=source,
        duration_ms=duration_ms,
        metadata=metadata if metadata is not None else case_result.get("executionMetadata"),
    )


def run_of_execution(execution_id):
    """某个任务已经写入的运行编号；没有则为 None。"""
    with _conn() as conn:
        row = conn.execute(
            "SELECT id FROM runs WHERE json_extract(metadata_json, '$.executionId')=?", (execution_id,)
        ).fetchone()
    return row["id"] if row else None


def record_interrupted(result, metadata):
    """补写进程退出时正在执行的任务；同一 executionId 已有历史时不重复写。

    环境等元数据以任务开始时记下的为准：重启后的面板可能已经连到别的环境。
    """
    if run_of_execution(metadata["executionId"]) is not None:
        return None
    return record_run({**result, "executionStatus": "interrupted"}, metadata=metadata, live=False)


def recent_runs(limit=50):
    limit = validate_history_parameter(limit, name="limit", maximum=MAX_HISTORY_LIMIT)
    with _conn() as conn:
        rows = conn.execute("SELECT * FROM runs ORDER BY ts DESC, id DESC LIMIT ?", (limit,)).fetchall()
    return [_run_row(r) for r in rows]


def _run_row(row):
    out = dict(row)
    out["executionMetadata"] = redact_secrets(json.loads(out.pop("metadata_json", "{}")))
    return out


def run_detail(run_id):
    run_id = validate_history_parameter(run_id, name="id", maximum=9223372036854775807)
    with _conn() as conn:
        run = conn.execute("SELECT * FROM runs WHERE id=?", (int(run_id),)).fetchone()
        if not run:
            return None
        cases = conn.execute(
            "SELECT id, case_id, ok, status, subs_json, duration_ms FROM case_results WHERE run_id=? ORDER BY id",
            (int(run_id),),
        ).fetchall()
    out = _run_row(run)
    out["cases"] = [
        {
            "id": c["case_id"],
            "caseResultId": c["id"],
            "ok": True if c["status"] == "passed" else False if c["status"] == "failed" else None,
            "status": c["status"],
            "subs": redact_secrets(json.loads(c["subs_json"] or "[]")),
            "durationMs": c["duration_ms"],
        }
        for c in cases
    ]
    return out


def read_run_evidence(run_id):
    """Read the selected Pack's saved case status and fingerprints without migration."""
    run_id = validate_history_parameter(run_id, name="id", maximum=9223372036854775807)
    if not DB_PATH.is_file():
        return None
    uri = DB_PATH.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
        if not run_columns:
            return None
        metadata_column = "metadata_json" if "metadata_json" in run_columns else "NULL AS metadata_json"
        run = conn.execute(f"SELECT {metadata_column} FROM runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            return None
        case_columns = {row["name"] for row in conn.execute("PRAGMA table_info(case_results)")}
        status_column = "status" if "status" in case_columns else "NULL AS status"
        cases = conn.execute(
            f"SELECT case_id, {status_column} FROM case_results WHERE run_id=? ORDER BY id",
            (run_id,),
        ).fetchall()
    metadata = json.loads(run["metadata_json"] or "{}")
    if not isinstance(metadata, dict):
        raise ValueError("历史执行元数据须为对象")
    fingerprints = metadata.get("contractFingerprints", {})
    if not isinstance(fingerprints, dict):
        raise ValueError("历史契约指纹须为对象")
    return {
        "id": run_id,
        "packId": metadata.get("packId"),
        "contractFingerprints": fingerprints,
        "cases": {row["case_id"]: row["status"] for row in cases},
    }


def case_history(case_id, limit=20):
    limit = validate_history_parameter(limit, name="limit", maximum=MAX_HISTORY_LIMIT)
    with _conn() as conn:
        rows = conn.execute(
            """SELECT cr.id, cr.ts, cr.ok, cr.status, cr.subs_json, cr.duration_ms, r.source, r.mode, r.metadata_json
               FROM case_results cr JOIN runs r ON r.id = cr.run_id
               WHERE cr.case_id=? ORDER BY cr.ts DESC, cr.id DESC LIMIT ?""",
            (case_id, limit),
        ).fetchall()
    return [
        {
            "caseResultId": r["id"],
            "ts": r["ts"],
            "ok": True if r["status"] == "passed" else False if r["status"] == "failed" else None,
            "status": r["status"],
            "source": r["source"],
            "mode": r["mode"],
            "durationMs": r["duration_ms"],
            "subs": redact_secrets(json.loads(r["subs_json"] or "[]")),
            "executionMetadata": redact_secrets(json.loads(r["metadata_json"] or "{}")),
        }
        for r in rows
    ]


def case_badges(window=10):
    """每个 case_id 的最近一次结果 + 近 window 次通过率（面板用例表徽标用）。"""
    window = validate_history_parameter(window, name="window", maximum=MAX_HISTORY_WINDOW)
    with _conn() as conn:
        rows = conn.execute(
            """SELECT case_id, ok, status, ts, duration_ms, rn FROM (
                   SELECT case_id, ok, status, ts, duration_ms,
                          ROW_NUMBER() OVER (PARTITION BY case_id ORDER BY ts DESC, id DESC) AS rn
                   FROM case_results
               ) WHERE rn <= ?""",
            (window,),
        ).fetchall()
    out = {}
    for r in rows:
        b = out.setdefault(
            r["case_id"],
            {
                "ok": None,
                "status": None,
                "ts": None,
                "durationMs": None,
                "passed": 0,
                "failed": 0,
                "skipped": 0,
                "incomplete": 0,
                "total": 0,
                "evaluated": 0,
            },
        )
        if r["rn"] == 1:
            b["ok"] = True if r["status"] == "passed" else False if r["status"] == "failed" else None
            b["status"] = r["status"]
            b["ts"] = r["ts"]
            b["durationMs"] = r["duration_ms"]
        b["total"] += 1
        b[r["status"]] += 1
        b["evaluated"] += r["status"] in ("passed", "failed")
    return out


def flaky_cases(window=10, min_samples=3):
    """近 window 次执行内既有通过又有失败的用例 → flaky 候选。"""
    window = validate_history_parameter(window, name="window", maximum=MAX_HISTORY_WINDOW)
    min_samples = validate_history_parameter(
        min_samples,
        name="min_samples",
        maximum=MAX_HISTORY_WINDOW,
    )
    with _conn() as conn:
        rows = conn.execute(
            """SELECT case_id, status FROM (
                   SELECT case_id, status,
                          ROW_NUMBER() OVER (PARTITION BY case_id ORDER BY ts DESC, id DESC) AS rn
                   FROM case_results
               ) WHERE rn <= ? AND status IN ('passed', 'failed')""",
            (window,),
        ).fetchall()
    stats = {}
    for r in rows:
        s = stats.setdefault(r["case_id"], {"total": 0, "passed": 0})
        s["total"] += 1
        s["passed"] += r["status"] == "passed"
    out = []
    for cid, s in stats.items():
        if s["total"] >= min_samples and 0 < s["passed"] < s["total"]:
            out.append(
                {
                    "case_id": cid,
                    "samples": s["total"],
                    "passed": s["passed"],
                    "pass_rate": round(s["passed"] / s["total"], 3),
                }
            )
    out.sort(key=lambda x: x["pass_rate"])
    return out


def flaky_report(window=10, min_samples=2):
    """近 window 次执行里的不稳定案例，以及参与统计、因缺版本没有参与的记录数。口径见 trust_kit/stability.py。

    只用于登记了 trust_kit.source_version 的项目；min_samples 是同一版本下至少要有的样本数。
    """
    window = validate_history_parameter(window, name="window", maximum=MAX_HISTORY_WINDOW)
    min_samples = validate_history_parameter(
        min_samples,
        name="min_samples",
        maximum=MAX_HISTORY_WINDOW,
    )
    with _conn() as conn:
        rows = conn.execute(
            """SELECT recent.case_id, recent.status,
                      CASE WHEN json_valid(r.metadata_json)
                           THEN json_extract(r.metadata_json, '$.sourceCommit') END AS sourceCommit,
                      CASE WHEN json_valid(r.metadata_json)
                           THEN json_extract(r.metadata_json, '$.codeFingerprint') END AS codeFingerprint
               FROM (
                   SELECT id, run_id, case_id, status, ts,
                          ROW_NUMBER() OVER (PARTITION BY case_id ORDER BY ts DESC, id DESC) AS rn
                   FROM case_results
               ) recent JOIN runs r ON r.id = recent.run_id
               WHERE rn <= ? ORDER BY recent.ts DESC, recent.id DESC""",
            (window,),
        ).fetchall()
    return stability.analyse([dict(row) for row in rows], min_samples)


def _summary_timezone_offset():
    from timezone_config import mysql_session_time_zone

    offset = mysql_session_time_zone()
    if not isinstance(offset, str) or re.fullmatch(r"[+-]\d{2}:\d{2}", offset) is None:
        raise ValueError("项目时区偏移必须是 ±HH:MM")
    return offset


def summary(days=30):
    """近 N 天每日汇总（趋势图数据源）。"""
    days = validate_history_parameter(days, name="days", maximum=MAX_SUMMARY_DAYS)
    since = int(time.time()) - days * 86400
    offset = _summary_timezone_offset()
    with _conn() as conn:
        rows = conn.execute(
            """SELECT date(ts, 'unixepoch', ?) AS day,
                      COUNT(*) AS runs, SUM(passed) AS passed, SUM(failed) AS failed,
                      SUM(skipped) AS skipped, SUM(incomplete) AS incomplete, SUM(total) AS total
               FROM runs WHERE ts >= ? GROUP BY day ORDER BY day""",
            (offset, since),
        ).fetchall()
    return [dict(r) for r in rows]
