#!/usr/bin/env python3
"""agent-gate：让 Agent 把长任务跑完、并用证据交差的项目内门禁。

用法总览见同目录 README.md。只用 Python 3.9+ 标准库，可整个目录复制到别的项目。

角色分工：
- Agent 在会话里调用 start / add / done / block / finish 登记清单和证据；
- 会话想结束时，Claude Code、Codex、grok、Cursor 的停止钩子调用 hook，
  清单没跑完、证据对不上、源项目改动越权时不放行，并把剩余事项发回同一会话；
- 没有进行中的门禁任务时，hook 什么都不做，不影响平时使用。
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import glob
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows 没有 fcntl，退化为不加锁
    fcntl = None

KIT_DIR = Path(__file__).resolve().parent
ROOT = KIT_DIR.parent
CONFIG_PATH = KIT_DIR / "project.json"
SCRIPT_REL = "agent-gate/agent_gate.py"

DEFAULT_CONFIG = {
    "state_dir": ".agent-gate",
    "ledger": "agent-gate/ledger.jsonl",
    "sources": {},
    "evidence": {"file_roots": [], "run_history_globs": []},
    "max_continuations": 10,
    "stop_reasons": {
        "business": "需要用户给业务口径或做选择",
        "repeated_failure": "同一项连续三轮修不好",
        "environment": "环境或资源不可用，且自己无法恢复",
        "user_decision": "需要用户批准的操作（写源项目、改共享数据等）",
    },
}

RESULTS = ("pass", "fail", "incomplete")
CMD = "python3 " + SCRIPT_REL
MIN_TEXT = 4  # block 的 --detail、fail/incomplete 的 --note、--user-quote 的最小字数
STATE_ALERT_LIMIT = 3  # 状态文件缺失或损坏时，钩子最多拦几次（之后放行，但留痕并在 remind 里提醒）
# 源项目里被 Git 忽略、但经常被工具自动改写的文件：不当成越权改动
DEFAULT_IGNORED_SKIP = [
    ".idea/*",
    "*.iml",
    "*.DS_Store",
    "*.log",
    "logs/*",
    "*/logs/*",
    "target/*",
    "*/target/*",
    "build/*",
    "*/build/*",
    "node_modules/*",
    "*/node_modules/*",
    "*.pyc",
    "*/__pycache__/*",
]
IGNORED_LIMIT = 5000
# 这些 ack-source 对象不是普通文件，说明时必须带用户原话
META_ACK_KEYS = ("HEAD", "stash", "index-flags", "git-meta")


class GateError(Exception):
    """可预期的使用错误，打印给 Agent 看。"""


class StateCorrupt(GateError):
    """门禁状态文件 current.json 读不了。"""


# ---------------------------------------------------------------- 基础工具


def load_config(path: Path = None) -> dict:
    path = path or CONFIG_PATH
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("project.json 顶层必须是对象")
        for key, value in data.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(value)
            else:
                config[key] = value
    return config


def load_config_safe():
    """钩子和 remind 用：project.json 坏了也要能找到状态目录。返回 (配置, 错误或 None)。"""
    try:
        return load_config(), None
    except Exception as error:  # noqa: BLE001
        config = json.loads(json.dumps(DEFAULT_CONFIG))
        guesses = []
        try:
            import re

            found = re.search(r'"state_dir"\s*:\s*"([^"]+)"', CONFIG_PATH.read_text(encoding="utf-8"))
            if found:
                guesses.append(found.group(1))
        except OSError:
            pass
        guesses += [".run/agent-gate", DEFAULT_CONFIG["state_dir"]]
        for guess in guesses:
            if (project_path(guess) / "current.json").exists() or (project_path(guess) / "open").is_dir():
                config["state_dir"] = guess
                break
        else:
            config["state_dir"] = guesses[0]
        return config, error


def run_config(config: dict, run: dict) -> dict:
    """进行中的任务一律按 start 时存下的配置快照检查；改 project.json 不影响本任务。"""
    return run.get("config") or config


def config_drift(config: dict, run: dict) -> list:
    """project.json 现在的内容和本任务开始时快照不同的键。"""
    snap = run.get("config")
    if not snap:
        return []
    try:
        current = load_config()
    except Exception:  # noqa: BLE001
        return ["（project.json 读不了）"]
    return sorted(k for k in set(snap) | set(current) if not k.startswith("_") and snap.get(k) != current.get(k))


def project_path(value: str) -> Path:
    path = Path(os.path.expanduser(value))
    return path if path.is_absolute() else ROOT / path


def state_dir(config: dict) -> Path:
    return project_path(config["state_dir"])


def current_path(config: dict) -> Path:
    return state_dir(config) / "current.json"


@contextlib.contextmanager
def locked(config: dict):
    directory = state_dir(config)
    directory.mkdir(parents=True, exist_ok=True)
    handle = open(directory / ".lock", "a+")
    try:
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl:
            fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.replace(tmp, path)


def read_run(config: dict):
    path = current_path(config)
    if not path.exists():
        return None
    try:
        run = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(run, dict) or "id" not in run or "items" not in run:
            raise ValueError("缺少 id/items")
    except (ValueError, OSError) as error:
        raise StateCorrupt(
            "门禁状态文件 %s 损坏（%s）。不要自己修改、删除或重建门禁文件；把这件事告诉用户，"
            "由用户决定恢复或 `%s abort --reason ... --user-quote <用户原话>`。"
            % (path.relative_to(ROOT) if path.is_relative_to(ROOT) else path, error, CMD)
        ) from error
    return run


def require_run(config: dict) -> dict:
    run = read_run(config)
    if not run:
        orphans = open_markers(config)
        if orphans:
            raise GateError(
                "门禁任务 %s 没有正常结束（状态文件 current.json 不见了）。把这件事告诉用户，"
                "由用户决定恢复或 `%s abort --reason ... --user-quote <用户原话>`。" % (orphans[0]["id"], CMD)
            )
        raise GateError("没有进行中的门禁任务。先运行 `%s start --goal ...`。" % CMD)
    return run


def require_quote(value, what: str) -> str:
    if not value or len(value.strip()) < MIN_TEXT:
        raise GateError(
            "%s需要用户在对话里明确同意：用 --user-quote 原样写下用户的原话（至少 %d 个字）。"
            "用户没说过就先问用户，不要自己编。" % (what, MIN_TEXT)
        )
    return value.strip()


def require_text(value, flag: str, what: str, minimum: int = MIN_TEXT) -> str:
    if not value or len(value.strip()) < minimum:
        raise GateError("%s必须用 %s 写清楚（至少 %d 个字）" % (what, flag, minimum))
    return value.strip()


# ---------------------------------------------------------------- 进行中任务标记与留痕
# current.json 之外另存 open/<任务编号>.json：current.json 被删或写坏时，钩子据此知道还有任务没结束。
# 验收记录（ledger）里也写 start / abort 记录：整个状态目录被删时，remind 仍能发现“开始了却没结束”的任务。


def open_dir(config: dict) -> Path:
    return state_dir(config) / "open"


def open_markers(config: dict) -> list:
    directory = open_dir(config)
    if not directory.is_dir():
        return []
    markers = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id"):
                data["_path"] = str(path)
                markers.append(data)
                continue
        except (ValueError, OSError):
            pass
        markers.append({"id": path.stem, "goal": "?", "_path": str(path), "broken": True})
    return markers


def write_marker(config: dict, run: dict) -> None:
    write_json(
        open_dir(config) / ("%s.json" % run["id"]),
        {
            "id": run["id"],
            "goal": run["goal"],
            "started_at": run["started_at"],
            "selftest": bool(run.get("selftest")),
            "max_continuations": run_config(config, run).get("max_continuations"),
            "alerts": 0,
        },
    )


def drop_marker(config: dict, run_id: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        (open_dir(config) / ("%s.json" % run_id)).unlink()


def append_ledger(config: dict, entry: dict) -> None:
    ledger = project_path(config["ledger"])
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def ledger_entries(config: dict) -> list:
    ledger = project_path(config["ledger"])
    if not ledger.exists():
        return []
    entries = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def unended_starts(config: dict, current_id=None) -> list:
    """验收记录里开始了、却没有 finish/abort 记录的门禁任务（不含进行中的那个）。"""
    entries = ledger_entries(config)
    ended = {e.get("run") for e in entries if e.get("kind") in ("gate", "abort", "finish")}
    return [e for e in entries if e.get("kind") == "start" and e.get("run") not in ended and e.get("run") != current_id]


def log_hook_error(config: dict, where: str, error) -> None:
    try:
        log = state_dir(config) / "hook-errors.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write("%s %s %r\n" % (fmt_time(now()), where, error))
    except OSError:
        pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def git(repo: Path, *args: str) -> str:
    # --no-optional-locks：git status 不顺手刷新索引，对源项目的 Git 元数据保持只读
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo)] + list(args), capture_output=True, text=True
    )
    if result.returncode != 0:
        raise GateError("git %s 失败（%s）：%s" % (" ".join(args), repo, result.stderr.strip()))
    return result.stdout


def git_dirty(repo: Path) -> dict:
    """返回 {相对路径: 内容摘要或 None}，覆盖已修改、新增、未跟踪和删除的文件。"""
    out = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries = out.split("\0")
    dirty = {}
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        status, rel = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            index += 1  # 重命名的原路径
        target = repo / rel
        dirty[rel] = sha256_file(target) if target.is_file() else None
    return dirty


def git_try(repo: Path, *args: str):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo)] + list(args), capture_output=True, text=True
    )
    return result.stdout if result.returncode == 0 else None


def git_ignored(repo: Path, skip: list) -> dict:
    """被 Git 忽略的单个文件 {相对路径: "大小:修改时间"}。整个被忽略的目录（构建产物等）不展开。"""
    out = git(repo, "status", "--porcelain=v1", "-z", "--ignored=traditional", "--untracked-files=normal")
    found = {}
    for entry in out.split("\0"):
        if not entry.startswith("!! "):
            continue
        rel = entry[3:]
        if rel.endswith("/") or matches_any(rel, skip):
            continue
        target = repo / rel
        try:
            stat = target.stat()
        except OSError:
            continue
        found[rel] = "%d:%d" % (stat.st_size, stat.st_mtime_ns)
        if len(found) >= IGNORED_LIMIT:
            found["_capped"] = str(IGNORED_LIMIT)
            break
    return found


def git_flagged(repo: Path) -> dict:
    """被 skip-worktree（S）或 assume-unchanged（小写）标记的文件 {相对路径: 内容摘要}；git status 看不到它们的改动。"""
    out = git(repo, "ls-files", "-v", "-z")
    flagged = {}
    for entry in out.split("\0"):
        if len(entry) < 3:
            continue
        tag, rel = entry[0], entry[2:]
        if tag == "S" or tag.islower():
            target = repo / rel
            flagged[rel] = "%s:%s" % (tag, sha256_file(target) if target.is_file() else None)
    return flagged


def git_meta(repo: Path) -> dict:
    """.git/info/exclude、.git/config 的摘要：改它们能把新文件藏起来或改 Git 行为。"""
    meta = {}
    for name in ("info/exclude", "config"):
        rel = git_try(repo, "rev-parse", "--git-path", name)
        if rel is None:
            continue
        path = Path(rel.strip())
        path = path if path.is_absolute() else repo / path
        meta[name] = sha256_file(path) if path.is_file() else None
    return meta


def source_snapshot(repo: Path, skip: list = None) -> dict:
    """源项目快照：HEAD、所在分支、未提交改动，以及能藏住改动的地方（其他分支、stash、跳过标记、忽略文件、Git 配置）。"""
    refs = {}
    for line in git(repo, "for-each-ref", "--format=%(refname) %(objectname)").splitlines():
        if " " in line:
            name, sha = line.rsplit(" ", 1)
            if name != "refs/stash":
                refs[name] = sha
    reflog = git_try(repo, "reflog", "show", "--format=%H %gs", "HEAD") or ""
    lines = reflog.splitlines()
    return {
        "head": git(repo, "rev-parse", "HEAD").strip(),
        "branch": (git_try(repo, "symbolic-ref", "-q", "HEAD") or "").strip() or None,
        "dirty": git_dirty(repo),
        "ignored": git_ignored(repo, DEFAULT_IGNORED_SKIP if skip is None else skip),
        "refs": refs,
        "stash": (git_try(repo, "stash", "list", "--format=%H") or "").split(),
        "flagged": git_flagged(repo),
        "meta": git_meta(repo),
        "reflog": {"count": len(lines), "top": lines[0] if lines else None},
    }


def source_skip(config: dict, name: str) -> list:
    spec = config["sources"].get(name) or {}
    return list(spec.get("ignored_skip", DEFAULT_IGNORED_SKIP))


def now() -> float:
    return time.time()


def fmt_time(value: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def matches_any(path: str, patterns: list) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


# ---------------------------------------------------------------- 证据核对


def run_history_dbs(config: dict) -> list:
    """平台运行历史库。任务进行中时只认 start 那一刻就已存在的库（快照在配置里），新冒出来的库不认。"""
    pinned = config.get("_history_dbs")
    if pinned is not None:
        return [project_path(p) for p in pinned]
    found = []
    for pattern in config["evidence"].get("run_history_globs") or []:
        found += [Path(p) for p in sorted(glob.glob(str(project_path(pattern))))]
    return found


def rel_to_root(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def read_history_run(config: dict, value: str) -> dict:
    """value 为 `<id>` 或 `<库路径>#<id>`。只读打开平台的运行历史库；库必须是配置登记的平台库。"""
    allowed = run_history_dbs(config)
    if "#" in value:
        db_part, run_id = value.rsplit("#", 1)
        wanted = project_path(db_part).resolve()
        dbs = [db for db in allowed if db.resolve() == wanted]
        if not dbs:
            raise GateError(
                "%s 不是平台运行历史库。只认任务开始时 run_history_globs 下已有的库：%s"
                % (db_part, ", ".join(rel_to_root(d) for d in allowed) or "未配置")
            )
    else:
        run_id, dbs = value, allowed
    if not run_id.isdigit():
        raise GateError("运行编号必须是数字：%s" % value)
    hits = []
    for db in dbs:
        if not db.is_file():
            continue
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (int(run_id),)).fetchone()
            if row:
                cases = conn.execute(
                    "SELECT case_id, status FROM case_results WHERE run_id=? ORDER BY id", (int(run_id),)
                ).fetchall()
                hits.append(
                    {
                        "db": rel_to_root(db),
                        "id": int(run_id),
                        "ts": row["ts"],
                        "status": row["status"],
                        "total": row["total"],
                        "cases": [dict(c) for c in cases],
                    }
                )
        finally:
            conn.close()
    if not hits:
        raise GateError("运行历史里找不到运行 %s（查找范围：%s）" % (value, ", ".join(str(d) for d in dbs) or "未配置"))
    if len(hits) > 1:
        raise GateError("运行 %s 在多个库里都有，请写成 `run:<库路径>#<编号>`" % value)
    return hits[0]


def parse_evidence(config: dict, raw: str, started_at: float, selftest: bool = False) -> dict:
    kind, sep, value = raw.partition(":")
    if not sep or kind not in ("file", "run"):
        raise GateError("证据格式是 `file:<路径>` 或 `run:<运行编号>`，收到：%s" % raw)
    if kind == "file":
        path = project_path(value)
        if not path.is_file():
            raise GateError("证据文件不存在：%s" % value)
        resolved = path.resolve()
        rel = str(resolved.relative_to(ROOT.resolve())) if resolved.is_relative_to(ROOT.resolve()) else str(path)
        in_state = resolved.is_relative_to(state_dir(config).resolve())
        if in_state and not selftest:
            raise GateError("门禁自己的状态目录不能当证据")
        roots = [] if selftest else (config["evidence"].get("file_roots") or [])
        if roots and not any(rel == r or rel.startswith(r.rstrip("/") + "/") for r in roots):
            raise GateError("证据文件必须放在这些目录下：%s；收到 %s" % (", ".join(roots), rel))
        mtime = path.stat().st_mtime
        if mtime < started_at - 1:
            raise GateError(
                "证据文件 %s 的修改时间 %s 早于本次开始 %s，不是本次产生的"
                % (rel, fmt_time(mtime), fmt_time(started_at))
            )
        return {"type": "file", "value": rel, "sha256": sha256_file(path), "mtime": mtime}
    record = read_history_run(config, value)
    if record["ts"] < int(started_at) - 1:
        raise GateError("运行 %s 发生在 %s，早于本次开始 %s" % (value, fmt_time(record["ts"]), fmt_time(started_at)))
    return {
        "type": "run",
        "value": value,
        "db": record["db"],
        "ts": record["ts"],
        "status": record["status"],
        "total": record["total"],
        "case_ids": [c["case_id"] for c in record["cases"]],
        "cases": case_statuses(record["cases"]),
    }


def case_statuses(rows: list) -> dict:
    """{案例编号: 状态}；同一案例出现多次时，只要有一次不是 passed 就记为那个状态。"""
    out = {}
    for row in rows:
        case_id, status = row["case_id"], row["status"]
        if out.get(case_id, "passed") == "passed":
            out[case_id] = status
    return out


def evidence_cases(evidence: dict) -> dict:
    """证据里的案例及各自状态。老格式只有编号时，按运行整体状态算。"""
    if evidence.get("type") != "run":
        return {}
    if "cases" in evidence:
        return evidence["cases"]
    return {c: evidence.get("status") for c in evidence.get("case_ids") or []}


def verify_evidence(config: dict, evidence: dict) -> list:
    problems = []
    if evidence["type"] == "file":
        path = project_path(evidence["value"])
        if not path.is_file():
            problems.append("证据文件 %s 已被删除" % evidence["value"])
        elif sha256_file(path) != evidence["sha256"]:
            problems.append("证据文件 %s 登记后又被改过，需要重新跑并重新登记" % evidence["value"])
    else:
        try:
            record = read_history_run(config, evidence["value"])
            changed = record["status"] != evidence["status"] or record["ts"] != evidence["ts"]
            if "cases" in evidence and case_statuses(record["cases"]) != evidence["cases"]:
                changed = True
            if changed:
                problems.append("运行 %s 的记录与登记时不一致" % evidence["value"])
        except GateError as error:
            problems.append(str(error))
    return problems


# ---------------------------------------------------------------- 检查


def item_cases(run: dict, item: dict) -> list:
    """这一项要证明的案例：add --cases 声明的，加上它覆盖的提交在影响分析里关联到的必测案例。"""
    cases = list(item.get("cases") or [])
    covers = set(item.get("covers") or [])
    if covers:
        for case_id, info in (run.get("required_cases") or {}).items():
            if covers & set((info or {}).get("commits") or []) and case_id not in cases:
                cases.append(case_id)
    return cases


def item_evidence_problems(config: dict, run: dict, item: dict, detail: dict = None) -> list:
    """证据要和这一项有关：运行里得有这一项的案例；报通过时，这些案例得真的通过。"""
    cases = item_cases(run, item)
    if not cases:
        return []
    label = "[%s] %s" % (item["id"], item["title"])
    problems = []
    runs = [e for e in item["evidence"] if e["type"] == "run"]
    earlier = [e for a in item_attempts(item)[:-1] for e in a["evidence"] if e["type"] == "run"]
    for evidence in earlier + runs:
        if not set(evidence_cases(evidence)) & set(cases):
            problems.append(
                "%s 的证据 run:%s 里没有这一项的任何案例（%s），和这一项无关"
                % (label, evidence["value"], "、".join(cases[:8]) + ("等" if len(cases) > 8 else ""))
            )
    if item["result"] != "pass":
        return problems
    passed = {c for e in runs for c, s in evidence_cases(e).items() if s == "passed"}
    seen_bad = {c: s for e in runs for c, s in evidence_cases(e).items() if s != "passed" and c in cases}
    for case_id, status in sorted(seen_bad.items()):
        if case_id not in passed:
            problems.append("%s 报为通过，但证据里案例 %s 的状态是 %s" % (label, case_id, status))
    required = run.get("required_cases") or {}
    declared = [c for c in cases if c not in required and c not in passed and c not in seen_bad]
    if declared:
        found = history_passes(config, {c: int(run["started_at"]) for c in declared})
        for case_id in declared:
            if case_id not in found:
                problems.append("%s 报为通过，但声明的案例 %s 在本次开始后没有通过记录" % (label, case_id))
    return problems


def item_attempts(item: dict) -> list:
    """这一项历次 done 的记录（按时间先后）；老格式只有最后一次时补成一条。最后一条决定结果。"""
    attempts = item.get("attempts")
    if attempts:
        return attempts
    if item.get("status") == "done":
        return [
            {
                "at": item.get("done_at"),
                "result": item.get("result"),
                "evidence": item.get("evidence") or [],
                "note": item.get("detail"),
                "details": item.get("details"),
            }
        ]
    return []


def minutes_since(value) -> str:
    if not value:
        return "?"
    minutes = int((now() - value) // 60)
    return "%d 分钟" % minutes if minutes < 120 else "%d 小时 %d 分钟" % (minutes // 60, minutes % 60)


def load_details(raw_json, pairs) -> object:
    """--detail-json（JSON 文本或文件路径）和 --kv key=value 合成结构化明细。"""
    details = None
    if raw_json:
        text = raw_json
        candidate = (
            project_path(raw_json) if len(raw_json) < 1024 and not raw_json.lstrip().startswith(("{", "[")) else None
        )
        if candidate is not None:
            if not candidate.is_file():
                raise GateError("--detail-json 既不是 JSON 也不是存在的文件：%s" % raw_json)
            text = candidate.read_text(encoding="utf-8")
        if len(text) > 64 * 1024:
            raise GateError("--detail-json 太大（超过 64KB），放进报告文件用 file: 证据登记")
        try:
            details = json.loads(text)
        except ValueError as error:
            raise GateError("--detail-json 不是合法 JSON：%s" % error) from error
        if not isinstance(details, (dict, list)):
            raise GateError("--detail-json 必须是对象或对象列表")
        if isinstance(details, list) and not all(isinstance(row, dict) for row in details):
            raise GateError("--detail-json 是列表时，每个元素都必须是对象（会按表格列出）")
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise GateError("--kv 的格式是 key=value，收到：%s" % pair)
        if details is None:
            details = {}
        if not isinstance(details, dict):
            raise GateError("--detail-json 是列表时不能再用 --kv；把键值并进 JSON")
        details[key.strip()] = value
    return details


def render_details(details, indent: str = "  ") -> list:
    """对象按“键：值”缩进列出；对象列表按 Markdown 表格列出（最多 30 行）。"""
    if not details:
        return []
    if isinstance(details, dict):
        return [
            "%s- %s：%s" % (indent, k, json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
            for k, v in details.items()
        ]
    columns = []
    for row in details:
        columns += [k for k in row if k not in columns]

    def cell(v):
        return str(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v).replace("|", "\\|")

    lines = [indent + "| " + " | ".join(columns) + " |", indent + "|" + "---|" * len(columns)]
    lines += [indent + "| " + " | ".join(cell(row.get(c, "")) for c in columns) + " |" for row in details[:30]]
    if len(details) > 30:
        lines.append("%s（另有 %d 行，见门禁存档）" % (indent, len(details) - 30))
    return lines


def check_run(config: dict, run: dict) -> list:
    """返回所有未满足的条件。空列表表示可以 finish。"""
    config = run_config(config, run)
    problems = []
    items = run["items"]
    if not items:
        problems.append("清单是空的：先用 `add` 登记要做的每一项")
    for item in items.values():
        label = "[%s] %s" % (item["id"], item["title"])
        if item["status"] == "pending":
            problems.append("%s 还没做完" % label)
        elif item["status"] == "running":
            problems.append(
                "%s 等待中：已运行 %s%s。在工具调用里等它跑完（例如轮询平台），跑完用 `done` 登记，不要结束会话"
                % (
                    label,
                    minutes_since(item.get("running_since")),
                    "（%s）" % item["running_note"] if item.get("running_note") else "",
                )
            )
        elif item["status"] == "done":
            if not item["evidence"]:
                problems.append("%s 没有证据" % label)
            earlier = [e for a in item_attempts(item)[:-1] for e in a["evidence"]]
            for evidence in earlier:  # 之前几次的证据也不许事后改
                problems += ["%s（之前的证据）：%s" % (label, p) for p in verify_evidence(config, evidence)]
            for evidence in item["evidence"]:
                problems += ["%s：%s" % (label, p) for p in verify_evidence(config, evidence)]
                if evidence["type"] == "run" and item["result"] == "pass" and evidence["status"] != "passed":
                    problems.append(
                        "%s 报为通过，但运行 %s 的平台记录是 %s" % (label, evidence["value"], evidence["status"])
                    )
            problems += item_evidence_problems(config, run, item)
    covered = {sha for item in items.values() for sha in item.get("covers", [])}
    for commit in run.get("commits", []):
        if commit["sha"] not in covered and commit["sha"] not in run["skipped_commits"]:
            problems.append(
                "提交 %s %s 既没有被任何清单项覆盖，也没有用 skip-commit 说明为什么不测"
                % (commit["sha"][:10], commit["subject"])
            )
    problems += check_required_cases(config, run)
    problems += check_sources(config, run)
    return problems


def required_case_detail(config: dict, run: dict) -> dict:
    """{案例编号: {"state": "ran" | "skipped" | "missing", "via": "evidence" | "history" | None, "run": ...}}。

    跑过有两种来源：在某个报为通过的清单项的平台运行证据里、且这个案例自己是 passed；或者平台运行记录里有它
    在相关提交之后的通过记录（面板手动、批量或别的会话跑的都算，不要求在门禁开始之后）。
    """
    config = run_config(config, run)
    ran = {}
    for item in run["items"].values():
        if item["status"] != "done" or item["result"] != "pass":
            continue
        for evidence in item["evidence"]:
            for case_id, status in evidence_cases(evidence).items():
                if status == "passed":
                    ran.setdefault(case_id, evidence["value"])
    required = run.get("required_cases", {})
    skipped = run.get("skipped_cases", {})
    rest = {c: (v or {}).get("after", int(run["started_at"])) for c, v in required.items() if c not in ran}
    passes = history_passes(config, rest) if rest else {}
    detail = {}
    for case_id in required:
        if case_id in ran:
            detail[case_id] = {"state": "ran", "via": "evidence", "run": ran[case_id]}
        elif case_id in passes:
            detail[case_id] = {"state": "ran", "via": "history", "run": passes[case_id]}
        elif case_id in skipped:
            detail[case_id] = {"state": "skipped", "via": None, "run": None}
        else:
            detail[case_id] = {"state": "missing", "via": None, "run": None}
    return detail


def required_case_status(config: dict, run: dict) -> dict:
    """{案例编号: "ran" | "skipped" | "missing"}。"""
    return {c: d["state"] for c, d in required_case_detail(config, run).items()}


def check_required_cases(config: dict, run: dict) -> list:
    missing = [c for c, state in required_case_status(config, run).items() if state == "missing"]
    if not missing:
        return []
    shown = "、".join(missing[:10]) + ("等 %d 个" % len(missing) if len(missing) > 10 else "")
    return [
        "影响分析算出的必测案例还有 %d 个没有通过记录：%s。在平台上跑它们（面板、批量或登记 `run:<编号>` 都行，"
        "相关提交之后有通过记录就自动计入），或用 `skip-case <编号...> --reason ...` 说明为什么不跑"
        % (len(missing), shown)
    ]


def run_affected(config: dict, name: str, begin: str, end: str) -> dict:
    """调用源项目登记的影响分析命令，读它输出的 JSON（must_run / uncovered / broad）。"""
    spec = config["sources"][name]
    values = {"source": str(project_path(spec["path"])), "from": begin, "to": end, "root": str(ROOT)}
    argv = [part.format(**values) for part in spec["affected"]]
    try:
        done = subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GateError("影响分析命令执行失败：%s" % error) from error
    if done.returncode != 0:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-8:])
        raise GateError(
            "影响分析命令退出码 %d：\n%s\n修好它，或用 --skip-affected <理由> 跳过" % (done.returncode, tail)
        )
    try:
        report = json.loads(done.stdout)
        if not isinstance(report["must_run"], list) or not all(
            isinstance(c.get("id"), str) for c in report["must_run"]
        ):
            raise TypeError("must_run 必须是带 id 的对象列表")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise GateError("影响分析输出不是约定的 JSON（需要 must_run 字段）：%s" % error) from error
    return report


# ---------------------------------------------------------------- 待验收


def history_passes(config: dict, after_by_case: dict) -> dict:
    """{案例编号: {"value", "db", "id", "ts"}}：平台运行记录里该案例在 after 之后最近一次通过。只读，读不到当作没有。"""
    found = {}
    ids = list(after_by_case)
    for db in run_history_dbs(config):
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        except sqlite3.Error:
            continue
        try:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                rows = conn.execute(
                    "SELECT c.case_id, r.id, r.ts FROM case_results c JOIN runs r ON r.id = c.run_id "
                    "WHERE c.status = 'passed' AND c.case_id IN (%s) ORDER BY r.ts" % ",".join("?" * len(chunk)),
                    chunk,
                ).fetchall()
                for case_id, run_id, ts in rows:
                    if ts is None or ts < after_by_case[case_id] - 1:
                        continue
                    previous = found.get(case_id)
                    if previous is None or ts >= previous["ts"]:
                        rel = str(db.relative_to(ROOT) if db.is_relative_to(ROOT) else db)
                        found[case_id] = {"value": str(run_id), "db": rel, "id": run_id, "ts": ts}
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return found


def case_report(config: dict, name: str, begin: str, end: str) -> dict:
    """跑影响分析，并给每个必测案例算出“相关提交时间”：该时间之后的通过记录才算测过。"""
    repo = project_path(config["sources"][name]["path"])
    report = run_affected(config, name, begin, end)
    times = {}
    for line in git(repo, "log", "--format=%H %ct", "%s..%s" % (begin, end)).splitlines():
        if line.strip():
            sha, ts = line.split()
            times[sha] = int(ts)
    end_time = int(git(repo, "log", "-1", "--format=%ct", end).strip())
    cases = {}
    for case in report["must_run"]:
        after = max((times.get(sha, end_time) for sha in case.get("commits") or []), default=end_time)
        cases[case["id"]] = {k: case.get(k) for k in ("desc", "mode", "commits", "why")}
        cases[case["id"]]["after"] = after
    return {"report": report, "cases": cases}


def accepted_point(entry: dict):
    """这条验收记录把验收点推进到哪个提交；None 表示不推进。

    只有 ✅ 的门禁任务和用户手动 accept 才推进。⚠️/❌ 只记下范围和缺口，下次 --since-last 仍从上一个验收点开始。
    老记录没有 accepted_to 字段时按同一规则从 result 推断。
    """
    if entry.get("kind") not in ("gate", "manual"):
        return None
    if "accepted_to" in entry:
        return entry["accepted_to"]
    to = (entry.get("range") or {}).get("to")
    if entry.get("kind") == "manual":
        return to
    return to if str(entry.get("result", "")).startswith("✅") else None


def last_ledger_entry(config: dict, source: str):
    last = None
    for entry in ledger_entries(config):
        if entry.get("source") == source and accepted_point(entry):
            last = entry
    if last is not None:
        last = dict(last, range=dict(last.get("range") or {}, to=accepted_point(last)))
    return last


def open_gaps(config: dict, source: str) -> list:
    """上一个验收点之后、没有 ✅ 的门禁记录：它们的缺口还没结清，pending 和 accept 要列出来。"""
    entries = [e for e in ledger_entries(config) if e.get("source") == source]
    tail = []
    for entry in entries:
        if accepted_point(entry):
            tail = []
        elif entry.get("kind") == "gate":
            tail.append(entry)
    return tail


def render_gap(entry: dict) -> str:
    gaps = entry.get("gaps") or {}
    bits = []
    for key, label in (
        ("missing_cases", "必测案例没通过"),
        ("skipped_cases", "必测案例说明不跑"),
        ("blocked", "清单项需用户处理"),
        ("failed", "清单项失败/未完成"),
        ("skipped_commits", "提交说明不测"),
        ("uncovered_commits", "提交没覆盖"),
        ("excluded_commits", "提交没纳入范围"),
    ):
        values = gaps.get(key) or []
        if values:
            shown = "、".join(str(v)[:10] if "commits" in key else str(v) for v in values[:6])
            bits.append("%s %d 个（%s%s）" % (label, len(values), shown, "等" if len(values) > 6 else ""))
    return "  - %s %s（%s）：%s" % (
        entry.get("run"),
        entry.get("result"),
        entry.get("finished_at", "?"),
        "；".join(bits) or "未记录缺口明细",
    )


def pick_source(config: dict, name) -> str:
    sources = config["sources"]
    name = name or (next(iter(sources)) if len(sources) == 1 else None)
    if name not in sources:
        raise GateError("请指定源项目，可选：%s" % (", ".join(sources) or "（project.json 未配置）"))
    return name


def pending_report(config: dict, name: str, to: str = None) -> dict:
    """上次验收到的提交 → 源项目 HEAD（或 to）之间：新提交、必测案例和它们的通过记录。"""
    spec = config["sources"][name]
    repo = project_path(spec["path"])
    last = last_ledger_entry(config, name)
    head = git(repo, "rev-parse", to or "HEAD").strip()
    data = {"source": name, "last": last, "head": head, "commits": [], "cases": {}, "uncovered": [], "broad": []}
    data["dirty"] = len(git_dirty(repo))
    data["open_gaps"] = open_gaps(config, name)
    if not last:
        return data
    begin = last["range"]["to"]
    log = git(repo, "log", "--reverse", "--format=%H%x09%s", "%s..%s" % (begin, head))
    data["commits"] = [
        {"sha": line.split("\t", 1)[0], "subject": line.split("\t", 1)[1]} for line in log.splitlines() if "\t" in line
    ]
    if data["commits"] and spec.get("affected"):
        result = case_report(config, name, begin, head)
        passes = history_passes(config, {c: v["after"] for c, v in result["cases"].items()})
        for case_id, case in result["cases"].items():
            case["run"] = passes.get(case_id)
        data["cases"] = result["cases"]
        data["uncovered"] = result["report"].get("uncovered", [])
        data["broad"] = result["report"].get("broad", [])
        data["affected"] = True
    return data


def render_pending(data: dict, brief: bool = False) -> str:
    name, last = data["source"], data["last"]
    if not last:
        return "【%s】还没有验收记录，无法算待验收范围。用 `%s accept %s --to <已验收到的提交> --note ...` 设起点。" % (
            name,
            CMD,
            name,
        )
    gap_lines = []
    if data.get("open_gaps"):
        gap_lines.append(
            "上次验收点之后有 %d 次门禁任务没有 ✅，验收点没有推进，缺口还没结清：" % len(data["open_gaps"])
        )
        gap_lines += [render_gap(e) for e in data["open_gaps"][-5:]]
    if not data["commits"]:
        return "\n".join(["【%s】" % name] + gap_lines) if gap_lines else ""
    lines = [
        "【%s 待验收】上次验收到 %s（%s，%s），之后 %d 个提交，到 HEAD %s"
        % (
            name,
            last["range"]["to"][:10],
            last.get("finished_at", "?"),
            "手动" if last.get("kind") == "manual" else "门禁",
            len(data["commits"]),
            data["head"][:10],
        )
    ]
    lines += gap_lines
    cases = data["cases"]
    todo = [(c, v) for c, v in cases.items() if not v.get("run")]
    if data.get("affected"):
        lines.append(
            "必测案例 %d 个：已有通过记录 %d 个，待跑 %d 个；没有案例在管的改动 %d 处，大范围改动 %d 处"
            % (len(cases), len(cases) - len(todo), len(todo), len(data["uncovered"]), len(data["broad"]))
        )
    else:
        lines.append("这个源项目没有登记影响分析命令，算不出必测案例")
    limit = 5 if brief else len(todo)
    if todo:
        lines.append("待跑%s：" % ("（前 %d 个）" % limit if len(todo) > limit else ""))
        lines += ["  - %s [%s] %s" % (c, v.get("mode") or "?", v.get("desc") or "") for c, v in todo[:limit]]
    if not brief:
        done = [(c, v) for c, v in cases.items() if v.get("run")]
        if done:
            lines.append("已有通过记录：")
            lines += ["  - %s run %s（%s）" % (c, v["run"]["value"], fmt_time(v["run"]["ts"])) for c, v in done]
        lines.append("提交：")
        lines += ["  - %s %s" % (c["sha"][:10], c["subject"]) for c in data["commits"]]
        if data["uncovered"]:
            lines.append("没有案例在管的改动（建议补案例）：")
            lines += ["  - %s：%s" % (u["path"], u["reason"]) for u in data["uncovered"][:20]]
            if len(data["uncovered"]) > 20:
                lines.append("  - …… 其余 %d 处用 --json 查看" % (len(data["uncovered"]) - 20))
        if data["broad"]:
            lines.append("大范围改动（建议整组回归）：")
            lines += ["  - %s：%s" % (b["path"], b["reason"]) for b in data["broad"][:10]]
            if len(data["broad"]) > 10:
                lines.append("  - …… 其余 %d 处用 --json 查看" % (len(data["broad"]) - 10))
    if data["dirty"]:
        lines.append("源项目另有 %d 个未提交文件，不计入（提交后再算）" % data["dirty"])
    lines.append(
        "正式验收：说「验收源项目」开门禁任务；自己测完：`%s accept %s --to <提交> --note ...` 记下验收到哪"
        % (CMD, name)
    )
    return "\n".join(lines)


def cmd_pending(config: dict, args) -> str:
    names = (
        [pick_source(config, args.source)] if args.source or len(config["sources"]) <= 1 else list(config["sources"])
    )
    reports = [pending_report(config, name) for name in names]
    if args.json:
        return json.dumps(reports, ensure_ascii=False, indent=1)
    text = "\n\n".join(t for t in (render_pending(r, args.brief) for r in reports) if t)
    return text or "没有待验收的提交。"


def cmd_accept(config: dict, args) -> str:
    """不开门禁、自己测完后记下验收到哪个提交；没通过记录的必测案例照实写进验收记录。"""
    if read_run(config) or open_markers(config):
        raise GateError("有进行中的门禁任务（或没有正常结束的），验收进度由它的 `finish` 记录；不要同时用 accept")
    name = pick_source(config, args.source)
    repo = project_path(config["sources"][name]["path"])
    to = git(repo, "rev-parse", args.to).strip()
    gaps = open_gaps(config, name)
    quote = None
    if gaps:
        quote = require_quote(
            args.user_quote,
            "上次验收点之后有 %d 次门禁任务没有 ✅（%s），手动验收会越过这些缺口，"
            % (len(gaps), "、".join(str(g.get("run")) for g in gaps[-3:])),
        )
    last = last_ledger_entry(config, name)
    begin = last["range"]["to"] if last else None
    if begin:
        if begin == to:
            raise GateError("已经验收到 %s 了" % to[:10])
        if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", begin, to]).returncode != 0:
            raise GateError("%s 不在上次验收的 %s 之后，不能往回记" % (to[:10], begin[:10]))
    data = pending_report(config, name, to) if begin else {"cases": {}}
    missing = sorted(c for c, v in data["cases"].items() if not v.get("run"))
    ran = len(data["cases"]) - len(missing)
    entry = {
        "run": "manual-" + time.strftime("%Y%m%d-%H%M%S"),
        "kind": "manual",
        "finished_at": fmt_time(now()),
        "goal": args.note,
        "source": name,
        "range": {"from": begin, "to": to},
        "result": "手动验收" if begin else "设定起点",
        "required_cases": dict((k, n) for k, n in (("ran", ran), ("missing", len(missing))) if n),
        "missing_cases": missing[:100],
        "accepted_to": to,
    }
    if gaps:
        entry["over_gaps"] = [g.get("run") for g in gaps]
        entry["user_quote"] = quote
    with locked(config):
        append_ledger(config, entry)
    if not begin:
        return "已设定 %s 的验收起点：%s。之后的提交会出现在待验收提醒里。" % (name, to[:10])
    message = "已记录 %s 手动验收到 %s：必测案例 %d 个，有通过记录 %d 个" % (name, to[:10], len(data["cases"]), ran)
    if missing:
        message += "；还有 %d 个没有通过记录，已照实写进验收记录：%s" % (
            len(missing),
            "、".join(missing[:10]) + ("等" if len(missing) > 10 else ""),
        )
    return message


def cmd_remind(config: dict, args) -> str:
    """会话开始钩子：有进行中的门禁任务或待验收提交时，给会话一段提醒；只提醒，任何异常都不输出。"""
    parts = []
    try:
        parts += gate_alerts(config)
    except Exception as error:  # noqa: BLE001
        log_hook_error(config, "remind-alerts", error)
    try:
        run = None
        with contextlib.suppress(StateCorrupt):
            run = read_run(config)
        if run:
            states = list(required_case_status(config, run).values())
            parts.append(
                "【门禁任务进行中】%s：%s；清单未完成 %d 项%s。用 `%s status` 查看。"
                % (
                    run["id"],
                    run["goal"],
                    pending_count(run),
                    "，必测案例还差 %d 个" % states.count("missing") if states else "",
                    CMD,
                )
            )
            if run.get("forced_stop"):
                parts.append(
                    "【⚠️ 门禁已被强制停止】任务 %s 在 %s 达到拦截上限，之后停止钩子不再拦截；当时还有 %d 个问题没解决。"
                    % (run["id"], fmt_time(run["forced_stop"]["at"]), len(run["forced_stop"].get("problems") or []))
                )
        elif not open_markers(config):
            for name in config["sources"]:
                text = render_pending(pending_report(config, name), brief=True)
                if text:
                    parts.append(text)
    except Exception as error:  # noqa: BLE001 - 提醒失败不能影响会话
        log_hook_error(config, "remind", error)
    if not parts:
        return ""
    return (
        "以下是 %s 会话开始时的验收提醒。请在第一条回复里简要转告用户（带 ⚠️ 的原样转告）；只提醒，"
        "不要自动开始测试或开门禁任务，用户要测再按他的要求做。\n\n" % ROOT.name + "\n\n".join(parts)
    )


def gate_alerts(config: dict, mark_shown: bool = True) -> list:
    """需要用户知道的门禁异常：状态损坏/缺失、开始了没结束的任务、Agent 作废或强制结束过的任务。"""
    alerts = []
    current_id = None
    try:
        run = read_run(config)
        current_id = run["id"] if run else None
    except StateCorrupt as error:
        alerts.append("【⚠️ 门禁状态损坏】" + str(error))
    markers = [m for m in open_markers(config) if m["id"] != current_id]
    if markers and not any(a.startswith("【⚠️ 门禁状态损坏】") for a in alerts):
        alerts.append(
            "【⚠️ 门禁任务没有正常结束】%s：状态文件 current.json 不见了。请用户决定恢复，或执行 "
            "`%s abort --reason ... --user-quote <用户原话>` 作废。"
            % ("、".join("%s（%s）" % (m["id"], m.get("goal")) for m in markers), CMD)
        )
    known = {m["id"] for m in markers} | {current_id}
    lost = [e for e in unended_starts(config, current_id) if e.get("run") not in known]
    if lost:
        alerts.append(
            "【⚠️ 门禁记录对不上】验收记录里这些任务开始了却没有结束记录，门禁状态目录可能被删过：%s。请用户核实，"
            "确认后执行 `%s abort --reason ... --user-quote <用户原话>` 结清。"
            % ("、".join("%s（%s）" % (e.get("run"), e.get("goal")) for e in lost[:5]), CMD)
        )
    shown_path = state_dir(config) / "notices-shown.json"
    try:
        shown = set(json.loads(shown_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        shown = set()
    fresh = []
    for entry in ledger_entries(config):
        key = "%s:%s" % (entry.get("kind"), entry.get("run"))
        if key in shown:
            continue
        if entry.get("kind") == "abort":
            fresh.append(key)
            alerts.append(
                "【⚠️ 门禁任务被作废】%s（%s）于 %s 作废：%s；用户原话：%s"
                % (
                    entry.get("run"),
                    entry.get("goal"),
                    entry.get("finished_at"),
                    entry.get("reason"),
                    entry.get("user_quote"),
                )
            )
        elif entry.get("kind") == "gate" and entry.get("forced"):
            fresh.append(key)
            alerts.append(
                "【⚠️ 门禁任务被强制结束】%s（%s）于 %s 带着 %d 个未满足条件结束；用户原话：%s"
                % (
                    entry.get("run"),
                    entry.get("goal"),
                    entry.get("finished_at"),
                    len(entry.get("problems") or []),
                    entry.get("forced", {}).get("user_quote"),
                )
            )
    if fresh and mark_shown:
        with contextlib.suppress(OSError):
            write_json(shown_path, sorted(shown | set(fresh)))
    return alerts


def dict_changes(before: dict, after: dict) -> list:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def source_changes(config: dict, name: str, base: dict, snap: dict) -> dict:
    """和开始时的基线比，源项目哪里变了。老基线没有的字段不比较。"""
    changes = {"files": [], "refs": [], "head": None, "reflog": False, "stash": False, "flagged": [], "meta": []}
    changes["files"] = dict_changes(base["dirty"], snap["dirty"])
    if "ignored" in base:
        ignored = dict_changes(base["ignored"], snap["ignored"])
        changes["files"] = sorted(set(changes["files"]) | {p for p in ignored if p != "_capped"})
    if snap["head"] != base["head"] or ("branch" in base and snap.get("branch") != base.get("branch")):
        changes["head"] = (base["head"], snap["head"], base.get("branch"), snap.get("branch"))
    if "reflog" in base and snap["reflog"] != base["reflog"]:
        changes["reflog"] = True
    if "refs" in base:
        changes["refs"] = dict_changes(base["refs"], snap["refs"])
    if "stash" in base and snap["stash"] != base["stash"]:
        changes["stash"] = True
    if "flagged" in base:
        changes["flagged"] = dict_changes(base["flagged"], snap["flagged"])
    if "meta" in base:
        changes["meta"] = dict_changes(base["meta"], snap["meta"])
    return changes


def ack_of(acked: dict, key: str):
    value = acked.get(key)
    if isinstance(value, dict):
        return value
    return {"reason": value, "quote": None} if value else None


def check_sources(config: dict, run: dict) -> list:
    config = run_config(config, run)
    problems = []
    for name, base in run["source_baselines"].items():
        repo = project_path(config["sources"][name]["path"])
        try:
            snap = source_snapshot(repo, source_skip(config, name))
        except GateError as error:
            problems.append(str(error))
            continue
        acked = run["source_acks"].get(name, {})
        changes = source_changes(config, name, base, snap)
        head_ok = ack_of(acked, "HEAD") is not None
        tell = "如果是用户做的，请用户确认后用 `ack-source %s %%s --reason ... --user-quote <用户原话>` 说明" % name
        if changes["head"] and not head_ok:
            old, new, old_branch, new_branch = changes["head"]
            moved = "HEAD 从 %s 变成了 %s" % (old[:10], new[:10]) if old != new else ""
            switched = "分支从 %s 切到了 %s" % (old_branch, new_branch) if old_branch != new_branch else ""
            problems.append(
                "源项目 %s 的%s。门禁禁止 Agent 提交或切分支；%s"
                % (name, "，".join(x for x in (moved, switched) if x), tell % "HEAD")
            )
        elif changes["reflog"] and not head_ok:
            problems.append(
                "源项目 %s 的 HEAD reflog 有新记录（在别的分支提交过、切换过分支或 reset 过）。"
                "门禁禁止 Agent 提交或切分支；%s" % (name, tell % "HEAD")
            )
        branch_refs = {base.get("branch"), snap.get("branch")} if head_ok else set()
        for ref in changes["refs"]:
            if ref in branch_refs or ack_of(acked, ref):
                continue
            problems.append(
                "源项目 %s 的引用 %s 在本次任务中有变化（新建、移动或删除分支/标签）。%s" % (name, ref, tell % ref)
            )
        if changes["stash"] and not ack_of(acked, "stash"):
            problems.append("源项目 %s 的 git stash 在本次任务中有变化。%s" % (name, tell % "stash"))
        if changes["flagged"] and not ack_of(acked, "index-flags"):
            problems.append(
                "源项目 %s 有文件被设了 skip-worktree/assume-unchanged，或这类文件被改了：%s。%s"
                % (name, "、".join(changes["flagged"][:10]), tell % "index-flags")
            )
        if changes["meta"] and not ack_of(acked, "git-meta"):
            problems.append(
                "源项目 %s 的 Git 配置被改了：%s。%s"
                % (name, "、".join(".git/" + m for m in changes["meta"]), tell % "git-meta")
            )
        writable = run["source_write"].get(name)
        for rel in changes["files"]:
            if ack_of(acked, rel):
                continue
            if writable is None:
                problems.append(
                    "源项目 %s 的 %s 在本次任务中被改动，但本次没有写源码授权。是你改的就还原；"
                    "不是你改的用 `ack-source %s %s --reason ...` 说明" % (name, rel, name, rel)
                )
            elif writable and not matches_any(rel, writable):
                problems.append("源项目 %s 的 %s 超出了授权范围 %s" % (name, rel, ", ".join(writable)))
    return problems


# ---------------------------------------------------------------- 命令


def cmd_start(config: dict, args) -> str:
    with locked(config):
        existing = read_run(config)
        if existing:
            raise GateError(
                "已有进行中的门禁任务 %s（%s）。继续它，或让用户决定是否 `abort`。" % (existing["id"], existing["goal"])
            )
        stale = open_markers(config) or unended_starts(config)
        if stale:
            ids = [m.get("id") or m.get("run") for m in stale]
            raise GateError(
                "上一个门禁任务 %s 没有正常结束（状态文件缺失或损坏）。告诉用户，由用户决定恢复，或执行 "
                "`%s abort --reason ... --user-quote <用户原话>` 结清后再开新任务。" % ("、".join(ids), CMD)
            )
        sources = config["sources"]
        started = now()
        snapshot = json.loads(json.dumps(config))
        snapshot["_history_dbs"] = [rel_to_root(db) for db in run_history_dbs(config)]
        run = {
            "id": time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4],
            "goal": args.goal,
            "started_at": started,
            "session": None,
            "continuations": 0,
            "hook_calls": {},
            "items": {},
            "commits": [],
            "skipped_commits": {},
            "source": None,
            "range": None,
            "source_baselines": {},
            "source_write": {},
            "source_acks": {},
            "required_cases": {},
            "skipped_cases": {},
            "affected": None,
            "auth_quote": args.auth_quote,
            "forced_stop": None,
            "notes": [],
            "config": snapshot,
            "range_notes": [],
            "excluded_commits": [],
            "leftovers": {},
        }
        for name, spec in sources.items():
            run["source_baselines"][name] = source_snapshot(project_path(spec["path"]), source_skip(config, name))
        run["leftovers"] = suspect_leftovers(config, run["source_baselines"])
        if args.source or args.since_last or args.range or args.to:
            name = args.source or (next(iter(sources)) if len(sources) == 1 else None)
            if name not in sources:
                raise GateError(
                    "请用 --source 指定源项目，可选：%s" % (", ".join(sources) or "（project.json 未配置）")
                )
            repo = project_path(sources[name]["path"])
            end = args.to or run["source_baselines"][name]["head"]
            if args.range:
                begin, _, end_part = args.range.partition("..")
                end = end_part or end
            elif args.since_last:
                begin = last_ledger_head(config, name)
                if not begin:
                    raise GateError("验收记录里没有 %s 的历史，请改用 --range <起点>..<终点>" % name)
            else:
                begin = None
            end = git(repo, "rev-parse", end).strip()
            if begin:
                begin = git(repo, "rev-parse", begin).strip()
                log = git(repo, "log", "--reverse", "--format=%H%x09%s", "%s..%s" % (begin, end))
                run["commits"] = [
                    {"sha": line.split("\t", 1)[0], "subject": line.split("\t", 1)[1]}
                    for line in log.splitlines()
                    if "\t" in line
                ]
            run["source"], run["range"] = name, {"from": begin, "to": end}
            range_notes(config, run, repo, name, begin, end)
            if begin and sources[name].get("affected"):
                if args.skip_affected:
                    reason = require_text(args.skip_affected, "--skip-affected", "跳过影响分析的理由")
                    try:
                        case_report(config, name, begin, end)
                    except GateError as error:
                        run["affected"] = {"skipped": reason, "error": str(error)[-1500:]}
                    else:
                        raise GateError("影响分析能正常运行，不能用 --skip-affected 跳过；去掉这个参数重新 start")
                else:
                    result = case_report(config, name, begin, end)
                    report = result["report"]
                    run["required_cases"] = result["cases"]
                    run["affected"] = {
                        "summary": report.get("summary"),
                        "uncovered": report.get("uncovered", []),
                        "broad": report.get("broad", []),
                        "note": report.get("routesNote"),
                    }
        if args.allow_source_write is not None:
            name = run["source"] or (next(iter(sources)) if len(sources) == 1 else None)
            if not name:
                raise GateError("授权写源码时请用 --source 指定源项目")
            if not args.auth_quote:
                raise GateError("授权写源码必须用 --auth-quote 原样记下用户的授权原话")
            run["source_write"][name] = list(args.allow_source_write)
        write_json(current_path(config), run)
        write_marker(config, run)
        append_ledger(
            config,
            {
                "run": run["id"],
                "kind": "start",
                "started_at": fmt_time(started),
                "goal": run["goal"],
                "source": run["source"],
                "range": run["range"],
            },
        )
    return render_status(config, run, header="门禁任务已开始：%s" % run["id"])


def last_ledger_head(config: dict, source: str):
    entry = last_ledger_entry(config, source)
    return entry["range"]["to"] if entry else None


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer], capture_output=True
        ).returncode
        == 0
    )


def range_notes(config: dict, run: dict, repo: Path, name: str, begin, end: str) -> None:
    """验收范围不是“上次验收点 → HEAD”时，把没纳入的提交记下来，总结里列给用户。"""
    notes, excluded = run["range_notes"], run["excluded_commits"]
    if not begin:
        notes.append("指定了源项目 %s 但没有提交范围：不检查提交覆盖，验收点也不会推进" % name)
        return
    accepted = last_ledger_head(config, name)
    if accepted and accepted != begin:
        if is_ancestor(repo, accepted, begin):
            log = git(repo, "log", "--reverse", "--format=%H%x09%s", "%s..%s" % (accepted, begin))
            gap = [line.split("\t", 1) for line in log.splitlines() if "\t" in line]
            excluded += [{"sha": s, "subject": t, "why": "起点之前"} for s, t in gap]
            notes.append(
                "起点 %s 不是上次验收点 %s：中间 %d 个提交没纳入本次范围" % (begin[:10], accepted[:10], len(gap))
            )
        else:
            notes.append("起点 %s 不在上次验收点 %s 之后，范围是自选的" % (begin[:10], accepted[:10]))
    head = run["source_baselines"][name]["head"]
    if end != head and is_ancestor(repo, end, head):
        log = git(repo, "log", "--reverse", "--format=%H%x09%s", "%s..%s" % (end, head))
        tail = [line.split("\t", 1) for line in log.splitlines() if "\t" in line]
        if tail:
            excluded += [{"sha": s, "subject": t, "why": "终点之后"} for s, t in tail]
            notes.append(
                "终点 %s 之后到 HEAD 还有 %d 个提交没纳入（--to 填的是已部署提交时属正常）" % (end[:10], len(tail))
            )


def suspect_leftovers(config: dict, baselines: dict) -> dict:
    """开始时源项目已有的未提交改动；和上一个被作废或强制结束的任务的基线比，多出来的标成“疑似上一任务遗留”。"""
    history = state_dir(config) / "history"
    previous = None
    if history.is_dir():
        for path in history.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            ended = (data.get("aborted") or {}).get("at") or ((data.get("forced") or {}) and data.get("finished_at"))
            if ended and (previous is None or ended > previous[0]):
                previous = (ended, data)
    out = {}
    for name, base in baselines.items():
        suspects = []
        if previous:
            old = (previous[1].get("source_baselines") or {}).get(name)
            if old:
                old_all = dict(old.get("dirty") or {}, **(old.get("ignored") or {}))
                now_all = dict(base["dirty"], **base.get("ignored", {}))
                suspects = sorted(p for p in now_all if p != "_capped" and old_all.get(p, "∅") != now_all[p])
        if base["dirty"] or suspects:
            out[name] = {
                "existing": sorted(base["dirty"])[:200],
                "suspects": suspects[:200],
                "previous": previous[1]["id"] if previous and suspects else None,
            }
    return out


def mutate(config: dict, change) -> dict:
    with locked(config):
        run = require_run(config)
        change(run)
        write_json(current_path(config), run)
    return run


def cmd_add(config: dict, args) -> str:
    def change(run):
        if args.id in run["items"]:
            raise GateError("清单项 %s 已存在" % args.id)
        commits = {c["sha"] for c in run["commits"]}
        covers = []
        for sha in args.covers or []:
            full = [c for c in commits if c.startswith(sha)]
            if len(full) != 1:
                raise GateError("--covers %s 不在本次提交范围内（或不唯一）" % sha)
            covers.append(full[0])
        run["items"][args.id] = {
            "id": args.id,
            "title": args.title,
            "covers": covers,
            "cases": list(dict.fromkeys(args.cases or [])),
            "status": "pending",
            "result": None,
            "evidence": [],
            "reason": None,
            "detail": None,
            "added_at": now(),
        }

    run = mutate(config, change)
    cases = item_cases(run, run["items"][args.id])
    tail = "要证明的案例：%s。" % "、".join(cases) if cases else ""
    if not cases and run["items"][args.id]["covers"]:
        tail = "注意：这一项覆盖了提交，但没有关联任何案例（没有 --cases，影响分析也没把案例关联到这些提交），总结里会标成名义覆盖。"
    return "已登记 [%s]。%s当前还剩 %d 项未完成。" % (args.id, tail, pending_count(run))


def cmd_skip_commit(config: dict, args) -> str:
    def change(run):
        full = [c["sha"] for c in run["commits"] if c["sha"].startswith(args.sha)]
        if len(full) != 1:
            raise GateError("%s 不在本次提交范围内（或不唯一）" % args.sha)
        run["skipped_commits"][full[0]] = args.reason

    mutate(config, change)
    return "已记录：提交 %s 不测，理由：%s" % (args.sha, args.reason)


def cmd_skip_case(config: dict, args) -> str:
    def change(run):
        unknown = [c for c in args.ids if c not in run.get("required_cases", {})]
        if unknown:
            raise GateError("不在本次必测案例里：%s" % "、".join(unknown))
        for case_id in args.ids:
            run.setdefault("skipped_cases", {})[case_id] = args.reason

    mutate(config, change)
    return "已记录：%d 个必测案例不跑，理由：%s。总结里会列给用户确认。" % (len(args.ids), args.reason)


def cmd_done(config: dict, args) -> str:
    def change(run):
        item = run["items"].get(args.id)
        if not item:
            raise GateError("没有清单项 %s" % args.id)
        note = args.note
        if args.result != "pass":
            note = require_text(args.note, "--note", "结果是 %s 时，原因" % args.result)
        rc = run_config(config, run)
        evidence = [parse_evidence(rc, raw, run["started_at"], bool(run.get("selftest"))) for raw in args.evidence]
        trial = dict(item, status="done", result=args.result, evidence=evidence)
        bad = [p for p in item_evidence_problems(rc, run, trial) if "没有通过记录" not in p]
        if bad:
            raise GateError("证据和这一项对不上，没有登记：\n" + "\n".join("- " + p for p in bad))
        details = load_details(args.detail_json, args.kv)
        attempts = item_attempts(item)
        attempts.append({"at": now(), "result": args.result, "evidence": evidence, "note": note, "details": details})
        item.update(
            status="done",
            result=args.result,
            evidence=evidence,
            detail=note,
            details=details,
            done_at=now(),
            attempts=attempts,
            running_since=None,
            running_note=None,
        )

    run = mutate(config, change)
    item = run["items"][args.id]
    times = len(item["attempts"])
    return "已登记 [%s] 第 %d 次结果（%s）%s。还剩 %d 项。" % (
        args.id,
        times,
        args.result,
        "，以这次为准，之前的结果保留在记录里" if times > 1 else "",
        pending_count(run),
    )


def cmd_running(config: dict, args) -> str:
    def change(run):
        item = run["items"].get(args.id)
        if not item:
            raise GateError("没有清单项 %s" % args.id)
        note = require_text(args.note, "--note", "在跑什么（运行编号、预计多久）")
        item.update(status="running", running_since=item.get("running_since") or now(), running_note=note)

    run = mutate(config, change)
    return "已标记 [%s] 进行中。跑完用 `done` 登记；等待时留在工具调用里轮询，不要结束会话。还剩 %d 项。" % (
        args.id,
        pending_count(run),
    )


def cmd_block(config: dict, args) -> str:
    def change(run):
        item = run["items"].get(args.id)
        if not item:
            raise GateError("没有清单项 %s" % args.id)
        reasons = run_config(config, run)["stop_reasons"]
        if args.reason not in reasons:
            raise GateError("停止原因只能是：%s" % ", ".join("%s（%s）" % kv for kv in reasons.items()))
        detail = require_text(args.detail, "--detail", "需要用户处理的具体内容")
        item.update(status="blocked", reason=args.reason, detail=detail, done_at=now())

    run = mutate(config, change)
    return "已标记 [%s] 需要用户处理。还剩 %d 项。" % (args.id, pending_count(run))


def needs_user_quote(key: str) -> bool:
    return key in META_ACK_KEYS or key.startswith("refs/")


def cmd_ack_source(config: dict, args) -> str:
    def change(run):
        if args.source not in run["source_baselines"]:
            raise GateError("未配置的源项目：%s" % args.source)
        reason = require_text(args.reason, "--reason", "说明")
        quote = None
        if needs_user_quote(args.path):
            quote = require_quote(args.user_quote, "说明源项目的 %s 变化（提交、分支、stash、Git 配置）" % args.path)
        elif args.user_quote:
            quote = args.user_quote.strip()
        run["source_acks"].setdefault(args.source, {})[args.path] = {"reason": reason, "quote": quote, "at": now()}

    mutate(config, change)
    return "已记录源项目 %s 的 %s：%s。总结里会列给用户确认。" % (args.source, args.path, args.reason)


def pending_count(run: dict) -> int:
    return sum(1 for item in run["items"].values() if item["status"] in ("pending", "running"))


def render_status(config: dict, run: dict, header: str = None, verbose: bool = False) -> str:
    outer = config
    config = run_config(config, run)
    lines = [header or "门禁任务 %s：%s" % (run["id"], run["goal"])]
    lines.append(
        "开始于 %s；钩子拦截 %d 次（上限 %d）"
        % (fmt_time(run["started_at"]), run["continuations"], config["max_continuations"])
    )
    forced = run.get("forced_stop")
    if forced:
        lines.append("⚠️ 强制停止：%s 达到拦截上限，停止钩子之后不再拦截。当时剩余的问题：" % fmt_time(forced["at"]))
        lines += ["  - " + p for p in (forced.get("problems") or [])[:20]]
    drift = config_drift(outer, run)
    if drift:
        lines.append("⚠️ project.json 在任务进行中被改过（%s）；本任务仍按开始时的配置检查" % "、".join(drift))
    lines += ["⚠️ " + n for n in run.get("range_notes") or []]
    brief = not verbose and not run.get("range")  # 专项任务：源项目改动只汇总一行，越权检测照旧
    for name, info in (run.get("leftovers") or {}).items():
        if brief:
            if info.get("existing") or info.get("suspects"):
                lines.append(
                    "源项目 %s 工作区已有 %d 处改动（已记入基线，不算本任务改的）%s；明细用 `%s status --verbose`"
                    % (
                        name,
                        len(info.get("existing") or []),
                        "，⚠️ 其中 %d 处疑似上一任务遗留" % len(info["suspects"]) if info.get("suspects") else "",
                        CMD,
                    )
                )
            continue
        if info.get("existing"):
            shown = info["existing"] if verbose else info["existing"][:8]
            lines.append(
                "开始时源项目 %s 已有 %d 个未提交改动（不算本任务改的）：%s"
                % (name, len(info["existing"]), "、".join(shown) + ("等" if len(info["existing"]) > len(shown) else ""))
            )
        if info.get("suspects"):
            shown = info["suspects"] if verbose else info["suspects"][:8]
            lines.append(
                "⚠️ 其中疑似上一任务（%s，被作废或强制结束）遗留：%s"
                % (info.get("previous"), "、".join(shown) + ("等" if len(info["suspects"]) > len(shown) else ""))
            )
    if run["range"]:
        lines.append(
            "源项目 %s：%s..%s，共 %d 个提交"
            % (run["source"], (run["range"]["from"] or "")[:10], run["range"]["to"][:10], len(run["commits"]))
        )
    if run.get("required_cases"):
        states = list(required_case_status(config, run).values())
        lines.append(
            "必测案例（影响分析）：共 %d 个，已跑 %d，说明不跑 %d，还差 %d"
            % (len(states), states.count("ran"), states.count("skipped"), states.count("missing"))
        )
    elif (run.get("affected") or {}).get("skipped"):
        lines.append("影响分析已跳过：%s" % run["affected"]["skipped"])
    for name, paths in run["source_write"].items():
        lines.append("写源码授权 %s：%s（用户原话：%s）" % (name, ", ".join(paths) or "不限路径", run["auth_quote"]))
    for item in run["items"].values():
        mark = {"pending": "[ ]", "done": "[x]", "blocked": "[!]", "running": "[~]"}[item["status"]]
        if item["status"] == "running":
            extra = "进行中，已 %s：%s" % (minutes_since(item.get("running_since")), item.get("running_note") or "")
        else:
            extra = item["result"] or item["reason"] or ""
            history = [a["result"] for a in item_attempts(item)]
            if len(history) > 1:
                extra += "；历次 %s" % " → ".join(history)
        lines.append("%s %s %s %s" % (mark, item["id"], item["title"], ("（%s）" % extra) if extra else ""))
        if verbose and item.get("details"):
            lines += render_details(item["details"], "    ")
    problems = check_run(config, run)
    lines.append("")
    lines.append("尚未满足：" if problems else "全部条件已满足，可以运行 `%s finish`。" % CMD)
    lines += ["- " + p for p in problems]
    return "\n".join(lines)


def cmd_status(config: dict, args) -> str:
    run = read_run(config)  # 损坏时抛 StateCorrupt，给出“交给用户处理”的提示，不打 traceback
    if not run:
        alerts = gate_alerts(config, mark_shown=False)
        return "\n".join(alerts) if alerts else "没有进行中的门禁任务。"
    return render_status(config, run, verbose=getattr(args, "verbose", False))


def cmd_check(config: dict, args) -> str:
    run = require_run(config)
    problems = check_run(config, run)
    if problems:
        raise GateError("门禁未通过：\n" + "\n".join("- " + p for p in problems))
    return "门禁检查通过。"


def summary_state(run: dict, problems: list) -> str:
    items = list(run["items"].values())
    blocked = [i for i in items if i["status"] == "blocked"]
    failed = [i for i in items if i["status"] == "done" and i["result"] != "pass"]
    if problems or run.get("forced_stop") or run.get("forced"):
        return "❌ 未完成"
    if blocked or failed:
        return "⚠️ 部分完成"
    return "✅ 完成"


def head_commits(config: dict, name: str, old: str, new: str) -> list:
    repo = project_path(config["sources"][name]["path"])
    out = git_try(repo, "log", "--format=%h %an %ci %s", "%s..%s" % (old, new))
    if out is None:
        return ["（%s 不是 %s 的祖先，HEAD 被 reset 或切走了）" % (old[:10], new[:10])]
    return out.splitlines()[:20]


def summary_markdown(config: dict, run: dict, problems: list) -> str:
    outer = config
    config = run_config(config, run)
    items = list(run["items"].values())
    blocked = [i for i in items if i["status"] == "blocked"]
    failed = [i for i in items if i["status"] == "done" and i["result"] != "pass"]
    state = summary_state(run, problems)
    out = [
        "## %s：%s" % (state, run["goal"]),
        "",
        "门禁任务 `%s`，%s 开始。" % (run["id"], fmt_time(run["started_at"])),
        "",
    ]
    attention = []
    forced = run.get("forced")
    if forced:
        attention.append(
            "**强制结束**：还有 %d 个条件没满足就结束了（见下）。用户原话：%s" % (len(problems), forced["user_quote"])
        )
    if run.get("forced_stop"):
        attention.append("**门禁曾被强制停止**：%s 达到拦截上限后停止钩子不再拦截" % fmt_time(run["forced_stop"]["at"]))
    drift = config_drift(outer, run)
    if drift:
        attention.append("project.json 在任务进行中被改过（%s）；本任务按开始时的配置检查" % "、".join(drift))
    if items and len(blocked) * 2 > len(items):
        attention.append("超过一半的清单项（%d/%d）标成需要用户处理" % (len(blocked), len(items)))
    attention += [
        "[%s] %s：%s（%s）" % (i["id"], i["title"], i["detail"], config["stop_reasons"].get(i["reason"], i["reason"]))
        for i in blocked
    ]
    attention += ["[%s] %s：结果 %s %s" % (i["id"], i["title"], i["result"], i["detail"] or "") for i in failed]
    nominal = [i for i in items if i.get("covers") and i["status"] == "done" and not item_cases(run, i)]
    attention += [
        "[%s] %s 覆盖了 %d 个提交，但没有关联任何案例：覆盖只是名义上的（证据 %s），需你复核"
        % (i["id"], i["title"], len(i["covers"]), "、".join("%s:%s" % (e["type"], e["value"]) for e in i["evidence"]))
        for i in nominal
    ]
    attention += ["范围：" + n for n in run.get("range_notes") or []]
    if run.get("source_baselines") and config["sources"] and not run.get("range") and not run.get("selftest"):
        attention.append("本任务没有绑定源项目提交范围（不是源项目验收，验收点不推进）")
    for name, info in (run.get("leftovers") or {}).items():
        if info.get("suspects"):
            attention.append(
                "源项目 %s 开始时就有、疑似上一任务（%s）遗留的改动：%s"
                % (name, info.get("previous"), "、".join(info["suspects"][:10]))
            )
        elif info.get("existing") and not run.get("range"):
            attention.append(
                "源项目 %s 工作区开始时已有 %d 处改动（已记入基线，不算本任务的）" % (name, len(info["existing"]))
            )
        elif info.get("existing"):
            attention.append(
                "源项目 %s 开始时已有 %d 个未提交改动（不算本任务的）：%s"
                % (name, len(info["existing"]), "、".join(info["existing"][:10]))
            )
    for name, acks in run["source_acks"].items():
        base = run["source_baselines"].get(name) or {}
        for path in acks:
            ack = ack_of(acks, path)
            who = "用户原话：%s" % ack["quote"] if ack.get("quote") else "Agent 自述，未经用户确认"
            attention.append("源项目 %s 的 %s：%s（%s）" % (name, path, ack["reason"], who))
            if path == "HEAD" and base.get("head"):
                try:
                    snap_head = git(project_path(config["sources"][name]["path"]), "rev-parse", "HEAD").strip()
                    attention += ["  - 新提交 " + c for c in head_commits(config, name, base["head"], snap_head)]
                except GateError as error:
                    attention.append("  - " + str(error))
    skipped_cases = run.get("skipped_cases", {})
    if skipped_cases:
        by_reason = {}
        for case_id, reason in skipped_cases.items():
            by_reason.setdefault(reason, []).append(case_id)
        attention += [
            "必测案例未跑（%d 个）：%s。理由：%s"
            % (len(ids), "、".join(ids[:8]) + ("等" if len(ids) > 8 else ""), reason)
            for reason, ids in by_reason.items()
        ]
    early = sorted(
        c
        for c, d in required_case_detail(config, run).items()
        if d["via"] == "history" and d["run"]["ts"] < int(run["started_at"])
    )
    if early:
        attention.append(
            "%d 个必测案例按门禁开始前的平台运行计入（%s）：确认当时服务已经是新代码，否则重跑"
            % (len(early), "、".join(early[:8]) + ("等" if len(early) > 8 else ""))
        )
    affected = run.get("affected") or {}
    if affected.get("skipped"):
        attention.append(
            "影响分析被跳过：%s%s"
            % (affected["skipped"], "（当时的报错：%s）" % affected["error"][-300:] if affected.get("error") else "")
        )
    attention += problems
    out.append("**需关注**")
    out += ["- " + a for a in attention] or ["- 无"]
    out += ["", "**已完成**"]
    done_lines = []
    for i in items:
        if i["status"] != "done":
            continue
        attempts = item_attempts(i)

        def ev(a):
            return "、".join("%s:%s" % (e["type"], e["value"]) for e in a["evidence"])

        done_lines.append("- [%s] %s：%s；证据 %s" % (i["id"], i["title"], i["result"], ev(attempts[-1])))
        if len(attempts) > 1:
            done_lines.append("  - 历次结果（按时间，以最后一次为准）：")
            for n, a in enumerate(attempts, 1):
                done_lines.append(
                    "    %d. %s %s；证据 %s%s"
                    % (
                        n,
                        fmt_time(a["at"]) if a.get("at") else "?",
                        a["result"],
                        ev(a),
                        "；" + a["note"] if a.get("note") else "",
                    )
                )
                done_lines += render_details(a.get("details"), "       ")
        elif attempts[-1].get("details"):
            done_lines += render_details(attempts[-1]["details"], "  ")
    out += done_lines or ["- 无"]
    if run["commits"]:
        out += ["", "**源项目提交**（%s）" % run["source"]]
        for commit in run["commits"]:
            covering = [i["id"] for i in items if commit["sha"] in i.get("covers", [])]
            why = run["skipped_commits"].get(commit["sha"])
            out.append(
                "- %s %s → %s"
                % (
                    commit["sha"][:10],
                    commit["subject"],
                    ("清单 " + "、".join(covering)) if covering else ("不测：" + why if why else "未覆盖"),
                )
            )
    if affected.get("summary") or affected.get("uncovered") or affected.get("broad"):
        detail = required_case_detail(config, run)
        states = [d["state"] for d in detail.values()]
        out += ["", "**影响分析与测试缺口**"]
        out.append(
            "- 必测案例 %d 个：已跑 %d，说明不跑 %d，缺 %d"
            % (len(states), states.count("ran"), states.count("skipped"), states.count("missing"))
        )
        outside = sorted((c, d["run"]) for c, d in detail.items() if d["via"] == "history")
        if outside:
            out.append("- 其中 %d 个按平台运行记录自动计入（没有登记成清单证据）：" % len(outside))
            out += ["  - %s：run %s（%s）" % (c, r["value"], fmt_time(r["ts"])) for c, r in outside[:20]]
            if len(outside) > 20:
                out.append("  - …… 其余 %d 个" % (len(outside) - 20))
        if affected.get("note"):
            out.append("- 注意：" + affected["note"])
        uncovered = affected.get("uncovered") or []
        if uncovered:
            out.append("- 没有案例在管的改动 %d 处（建议补案例）：" % len(uncovered))
            out += ["  - %s：%s" % (u["path"], u["reason"]) for u in uncovered[:15]]
            if len(uncovered) > 15:
                out.append("  - …… 其余 %d 处见 `.run` 存档" % (len(uncovered) - 15))
        broad = affected.get("broad") or []
        if broad:
            out.append("- 大范围改动 %d 处（影响面无法缩到具体接口，建议整组回归）：" % len(broad))
            out += ["  - %s：%s" % (b["path"], b["reason"]) for b in broad[:15]]
            if len(broad) > 15:
                out.append("  - …… 其余 %d 处见 `.run` 存档" % (len(broad) - 15))
    if run.get("excluded_commits"):
        out += ["", "**没纳入本次范围的提交**"]
        out += ["- %s %s（%s）" % (c["sha"][:10], c["subject"], c["why"]) for c in run["excluded_commits"][:30]]
    changes = []
    for name, base in run["source_baselines"].items():
        repo = project_path(config["sources"][name]["path"])
        try:
            snap = source_snapshot(repo, source_skip(config, name))
            diff = source_changes(config, name, base, snap)
            if diff["files"]:
                changes.append("%s：%s" % (name, "、".join(diff["files"])))
            extra = [k for k in ("refs", "stash", "flagged", "meta") if diff[k]]
            if extra:
                changes.append("%s 的 Git 状态有变化：%s" % (name, "、".join(extra)))
        except GateError as error:
            changes.append(str(error))
    out += ["", "**源项目改动**（未提交，需你复核）"]
    out += ["- " + c for c in changes] or ["- 无"]
    return "\n".join(out)


def cmd_finish(config: dict, args) -> str:
    with locked(config):
        run = require_run(config)
        rc = run_config(config, run)
        problems = check_run(config, run)
        if problems and not args.force:
            raise GateError("还不能结束：\n" + "\n".join("- " + p for p in problems))
        if args.force:
            quote = require_quote(args.user_quote, "带着未满足的条件强制结束门禁任务")
            run["forced"] = {"at": now(), "user_quote": quote, "problems": problems}
        summary = summary_markdown(config, run, problems)
        state = summary_state(run, problems)
        run["finished_at"] = now()
        run["summary"] = summary
        archive = state_dir(config) / "history" / ("%s.json" % run["id"])
        write_json(archive, run)
        if not run.get("selftest"):
            detail = required_case_status(config, run)
            entry = {
                "run": run["id"],
                "kind": "gate" if run["source"] else "finish",
                "finished_at": fmt_time(run["finished_at"]),
                "goal": run["goal"],
                "source": run["source"],
                "range": run["range"],
                "result": state,
                "items": {i["id"]: i["result"] or i["status"] for i in run["items"].values()},
                "required_cases": dict(
                    (s, n) for s, n in ((s, list(detail.values()).count(s)) for s in ("ran", "skipped", "missing")) if n
                ),
            }
            if run["source"]:
                # 只有 ✅ 且确有提交范围时才推进验收点；⚠️/❌ 把缺口写进记录，pending 会继续列出
                verified = state.startswith("✅") and (run["range"] or {}).get("from")
                entry["accepted_to"] = run["range"]["to"] if verified else None
                covered = {sha for i in run["items"].values() for sha in i.get("covers", [])}
                entry["gaps"] = {
                    "missing_cases": sorted(c for c, s in detail.items() if s == "missing"),
                    "skipped_cases": sorted(c for c, s in detail.items() if s == "skipped"),
                    "blocked": [i["id"] for i in run["items"].values() if i["status"] == "blocked"],
                    "failed": [
                        i["id"] for i in run["items"].values() if i["status"] == "done" and i["result"] != "pass"
                    ],
                    "skipped_commits": sorted(run["skipped_commits"]),
                    "uncovered_commits": [
                        c["sha"]
                        for c in run["commits"]
                        if c["sha"] not in covered and c["sha"] not in run["skipped_commits"]
                    ],
                    "excluded_commits": [c["sha"] for c in run.get("excluded_commits") or []],
                }
            if args.force:
                entry["forced"] = {"user_quote": run["forced"]["user_quote"]}
                entry["problems"] = problems[:50]
            append_ledger(rc, entry)
        current_path(config).unlink()
        drop_marker(config, run["id"])
    return summary


def cmd_abort(config: dict, args) -> str:
    """作废门禁任务。只在用户要求时用，必须带用户原话；也用来结清状态文件缺失或损坏、没正常结束的任务。"""
    with locked(config):
        reason = require_text(args.reason, "--reason", "作废理由", 2)
        run = None
        corrupt = None
        try:
            run = read_run(config)
        except StateCorrupt as error:
            corrupt = error
        targets = []
        if run:
            targets.append(run)
        else:
            targets += [
                {"id": m["id"], "goal": m.get("goal"), "selftest": m.get("selftest"), "orphan": True}
                for m in open_markers(config)
            ]
            targets += [
                {"id": e["run"], "goal": e.get("goal"), "orphan": True, "ledger_only": True}
                for e in unended_starts(config)
                if e.get("run") not in {t["id"] for t in targets}
            ]
        if not targets and corrupt:
            targets.append({"id": "unknown-" + time.strftime("%Y%m%d-%H%M%S"), "goal": "?", "orphan": True})
        if not targets:
            raise GateError("没有进行中或没正常结束的门禁任务。")
        practice = all(t.get("selftest") for t in targets) and not corrupt
        quote = None if practice and not args.user_quote else require_quote(args.user_quote, "作废门禁任务")
        for target in targets:
            target["aborted"] = {"at": now(), "reason": reason, "user_quote": quote}
            if corrupt:
                target["aborted"]["state_error"] = str(corrupt)
            write_json(state_dir(config) / "history" / ("%s.json" % target["id"]), target)
            if not target.get("selftest"):
                append_ledger(
                    run_config(config, target),
                    {
                        "run": target["id"],
                        "kind": "abort",
                        "finished_at": fmt_time(now()),
                        "goal": target.get("goal"),
                        "source": target.get("source"),
                        "reason": reason,
                        "user_quote": quote,
                    },
                )
            drop_marker(config, target["id"])
        if current_path(config).exists():
            if corrupt:
                broken = state_dir(config) / "history" / ("corrupt-%s.json.txt" % time.strftime("%Y%m%d-%H%M%S"))
                broken.parent.mkdir(parents=True, exist_ok=True)
                os.replace(current_path(config), broken)
            else:
                current_path(config).unlink()
    return "门禁任务 %s 已作废：%s（用户原话：%s）。下次会话开始时会提醒用户。" % (
        "、".join(t["id"] for t in targets),
        reason,
        quote or "自检任务，无需",
    )


# ---------------------------------------------------------------- 钩子


def session_key(payload: dict):
    for key in ("session_id", "sessionId", "conversation_id", "conversationId", "thread_id"):
        if payload.get(key):
            return str(payload[key])
    return None


def from_cursor(payload: dict) -> bool:
    """Cursor 的钩子载荷带这些字段；它还会兼容执行 .claude/settings.json 的钩子。"""
    return bool(payload.get("cursor_version") or payload.get("workspace_roots"))


def state_alert(config: dict, error=None):
    """current.json 缺失或损坏、但还有任务没结束：拦有限几次，让 Agent 把情况告诉用户。返回消息或 None。"""
    markers = [m for m in open_markers(config) if not m.get("broken")] or open_markers(config)
    if not markers and error is None:
        return None
    marker = markers[0] if markers else None
    count = 0
    if marker and not marker.get("broken"):
        count = int(marker.get("alerts") or 0)
        if count >= STATE_ALERT_LIMIT:
            return None
        marker["alerts"] = count + 1
        path = Path(marker.pop("_path"))
        write_json(path, marker)
    elif error is not None:
        flag = state_dir(config) / "corrupt-alerts.json"
        try:
            count = int(json.loads(flag.read_text(encoding="utf-8")).get("alerts", 0))
        except (OSError, ValueError, AttributeError):
            count = 0
        if count >= STATE_ALERT_LIMIT:
            return None
        write_json(flag, {"alerts": count + 1})
    else:
        return None
    what = "损坏（%s）" % error if error is not None else "不见了"
    log_hook_error(config, "state", "门禁状态文件%s" % what)
    return (
        "【门禁】门禁任务%s还没有正常结束，但它的状态文件 current.json %s（第 %d/%d 次提示）。\n"
        "不要自己修改、删除或重建门禁文件。在回复里把这件事原样告诉用户，由用户决定恢复，或执行 "
        "`%s abort --reason ... --user-quote <用户原话>` 作废。"
        % (" %s（%s）" % (marker["id"], marker.get("goal")) if marker else "", what, count + 1, STATE_ALERT_LIMIT, CMD)
    )


def hook_decision(config: dict, payload: dict, fmt: str):
    """返回要发回会话的续跑消息；None 表示放行。"""
    if payload.get("reason") and payload.get("reason") != "end_turn":  # grok 的会话结束通知
        return None
    if payload.get("status") and payload.get("status") != "completed":  # Cursor 的中断或出错
        return None
    with locked(config):
        if fmt == "stderr" and from_cursor(payload):  # 交给 .cursor/hooks.json，避免同一次结束拦两遍
            with contextlib.suppress(GateError):
                run = read_run(config)
                if run:
                    run["hook_calls"]["stderr_in_cursor"] = run["hook_calls"].get("stderr_in_cursor", 0) + 1
                    write_json(current_path(config), run)
            return None
        try:
            run = read_run(config)
        except StateCorrupt as error:
            return state_alert(config, error)
        if not run:
            return state_alert(config)
        rc = run_config(config, run)
        limit = rc["max_continuations"]
        run.setdefault("hook_payload_keys", {})[fmt] = sorted(payload)[:40]
        key = session_key(payload)
        if key:
            if run["session"] is None:
                run["session"] = key
            elif run["session"] != key:
                return None
        run["hook_calls"][fmt] = run["hook_calls"].get(fmt, 0) + 1
        problems = check_run(config, run)
        if not problems:
            run["continuations"] += 1
            items = list(run["items"].values())
            blocked = [i for i in items if i["status"] == "blocked"]
            if items and len(blocked) * 2 > len(items) and not run.get("block_review_asked"):
                run["block_review_asked"] = now()
                write_json(current_path(config), run)
                return (
                    "【门禁】清单 %d 项里有 %d 项标成需要用户处理，超过一半。逐项再确认：能自己做的改回去做完并 `done`；"
                    "确实需要用户的，保证 --detail 写清用户要做什么。确认后运行 `%s finish`，把总结原样交给用户。"
                    % (len(items), len(blocked), CMD)
                )
            write_json(current_path(config), run)
            return (
                "门禁条件已满足，但还没收尾。运行 `%s finish`，把它输出的总结原样交给用户，然后再结束。" % CMD
                if run["continuations"] <= limit
                else None
            )
        if run["continuations"] >= limit:
            if not run.get("forced_stop"):
                run["forced_stop"] = {"at": now(), "problems": problems}
            write_json(current_path(config), run)
            return None
        run["continuations"] += 1
        write_json(current_path(config), run)
    shown = problems[:12]
    more = "\n……另有 %d 条" % (len(problems) - 12) if len(problems) > 12 else ""
    return (
        "【门禁】任务「%s」还不能结束（第 %d/%d 次拦截）：\n%s%s\n\n"
        "继续把它们做完：每完成一项用 `%s done <编号> --result pass|fail --evidence run:<运行编号>|file:<路径>` 登记；"
        "确实需要用户处理时用 `%s block <编号> --reason <%s> --detail ...`；"
        "全部处理完运行 `%s finish`，把总结交给用户。不要手改门禁文件，不要自己 abort。"
        % (
            run["goal"],
            run["continuations"],
            limit,
            "\n".join("- " + p for p in shown),
            more,
            CMD,
            CMD,
            "|".join(rc["stop_reasons"]),
            CMD,
        )
    )


def cmd_hook(config: dict, args) -> int:
    try:
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError as error:  # 载荷读不懂就当空载荷照常检查，不因此放行
            log_hook_error(config, args.format + "-payload", error)
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        message = hook_decision(config, payload, args.format)
    except Exception as error:  # 意外出错放行，并留下记录（状态损坏/缺失另有处理，不走这里）
        log_hook_error(config, args.format, error)
        message = None
    if args.format == "cursor":
        print(json.dumps({"followup_message": message} if message else {}, ensure_ascii=False))
        return 0
    if message:
        sys.stderr.write(message)
        return 2
    return 0


# ---------------------------------------------------------------- 安装与自检

HOOK_COMMANDS = {
    "claude": 'python3 "$CLAUDE_PROJECT_DIR/%s" hook --format stderr' % SCRIPT_REL,
    "codex": 'python3 "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/%s" hook --format stderr' % SCRIPT_REL,
    "cursor": 'python3 "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/%s" hook --format cursor' % SCRIPT_REL,
}


REMIND_COMMANDS = {
    "claude": 'python3 "$CLAUDE_PROJECT_DIR/%s" remind' % SCRIPT_REL,
    "codex": 'python3 "$(git rev-parse --show-toplevel 2>/dev/null || pwd)/%s" remind' % SCRIPT_REL,
}
REMIND_MATCHER = "startup|resume|clear"


def _merge_group(data: dict, event: str, command: str, timeout: int, matcher: str = None) -> bool:
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault(event, [])
    for group in groups:
        for hook in group.get("hooks", []):
            if SCRIPT_REL in hook.get("command", ""):
                hook.update(command=command, timeout=timeout)
                if matcher:
                    group["matcher"] = matcher
                return False
    group = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
    if matcher:
        group = {"matcher": matcher, **group}
    groups.append(group)
    return True


def _merge_stop_group(data: dict, command: str, timeout: int) -> bool:
    return _merge_group(data, "Stop", command, timeout)


def cmd_install(config: dict, args) -> str:
    target = Path(args.target).resolve() if args.target else ROOT
    report = []
    claude = target / ".claude" / "settings.json"
    data = json.loads(claude.read_text(encoding="utf-8")) if claude.exists() else {}
    _merge_stop_group(data, HOOK_COMMANDS["claude"], 120)
    _merge_group(data, "SessionStart", REMIND_COMMANDS["claude"], 60, REMIND_MATCHER)
    write_json(claude, data)
    report.append("Claude Code / grok：%s（停止钩子 + 会话开始提醒）" % claude.relative_to(target))
    codex = target / ".codex" / "hooks.json"
    data = json.loads(codex.read_text(encoding="utf-8")) if codex.exists() else {}
    _merge_stop_group(data, HOOK_COMMANDS["codex"], 120)
    _merge_group(data, "SessionStart", REMIND_COMMANDS["codex"], 60, REMIND_MATCHER)
    write_json(codex, data)
    report.append("Codex：%s（停止钩子 + 会话开始提醒；首次需要在 Codex 里信任这些钩子）" % codex.relative_to(target))
    cursor = target / ".cursor" / "hooks.json"
    data = json.loads(cursor.read_text(encoding="utf-8")) if cursor.exists() else {}
    data.setdefault("version", 1)
    stops = data.setdefault("hooks", {}).setdefault("stop", [])
    stops[:] = [s for s in stops if SCRIPT_REL not in s.get("command", "")]
    stops.append({"command": HOOK_COMMANDS["cursor"], "loop_limit": config["max_continuations"] + 1, "timeout": 120})
    write_json(cursor, data)
    report.append(
        "Cursor / Grok Build：%s（只有停止钩子；会话开始提醒靠 AGENTS.md 约定执行 remind）" % cursor.relative_to(target)
    )
    ignored = (
        subprocess.run(["git", "-C", str(target), "check-ignore", "-q", config["state_dir"] + "/x"]).returncode == 0
    )
    if not ignored:
        report.append("注意：状态目录 %s 没有被 .gitignore 忽略，请补上" % config["state_dir"])
    return "已写入钩子：\n" + "\n".join("- " + r for r in report)


def cmd_source_add(config: dict, args) -> str:
    """登记源项目：校验是 Git 仓库后写进 project.json，其余配置原样保留。"""
    if not all(c.isalnum() or c in "-_." for c in args.name):
        raise GateError("源项目名只能用字母、数字、- _ .")
    repo = project_path(args.path).resolve()
    if repo == ROOT.resolve() or ROOT.resolve() in repo.parents:
        raise GateError("源项目不能是本项目或本项目里的目录：%s" % repo)
    if not repo.is_dir():
        raise GateError("源项目目录不存在：%s" % repo)
    head = git(repo, "rev-parse", "HEAD").strip()
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    entry = {"path": args.path}
    if args.note:
        entry["note"] = args.note
    data.setdefault("sources", {})[args.name] = entry
    write_json(CONFIG_PATH, data)
    return "已登记源项目 %s：%s（当前 HEAD %s）。接着运行 `%s install` 和 `%s doctor`。" % (
        args.name,
        repo,
        head[:12],
        CMD,
        CMD,
    )


def _stop_installed(path: Path, cursor: bool) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    if cursor:
        entries = hooks.get("stop", [])
    else:
        entries = [h for group in hooks.get("Stop", []) for h in group.get("hooks", [])]
    return any(SCRIPT_REL in str(entry.get("command", "")) for entry in entries if isinstance(entry, dict))


def doctor_report(config: dict) -> dict:
    """接入体检：源项目已登记且可读、四家停止钩子已装、状态目录不进 Git。不读写源项目内容。"""
    checks, sources = [], []

    def add(name, status, detail, action=""):
        checks.append({"name": name, "status": status, "detail": detail, "nextAction": action})

    for name, entry in sorted(config["sources"].items()):
        repo = project_path(entry.get("path", "")) if isinstance(entry, dict) and entry.get("path") else None
        try:
            if repo is None or not repo.is_dir():
                raise GateError("目录不存在")
            head = git(repo, "rev-parse", "HEAD").strip()
            sources.append({"name": name, "head": head})
            add("source:" + name, "passed", "Git 仓库可读，HEAD %s" % head[:12])
        except GateError as error:
            add(
                "source:" + name,
                "failed",
                "源项目不可用：%s" % error,
                "改正 agent-gate/project.json 的路径，或重新 `%s source add`" % CMD,
            )
    if not config["sources"]:
        add(
            "sources",
            "incomplete",
            "还没有登记源项目",
            "`%s source add <名称> <源项目路径>`，源项目只读登记，不写入" % CMD,
        )
    hooks = {
        "claude": _stop_installed(ROOT / ".claude" / "settings.json", False),
        "codex": _stop_installed(ROOT / ".codex" / "hooks.json", False),
        "cursor": _stop_installed(ROOT / ".cursor" / "hooks.json", True),
    }
    missing = [tool for tool, ok in hooks.items() if not ok]
    add(
        "hooks",
        "incomplete" if missing else "passed",
        "缺少停止钩子：" + "、".join(missing) if missing else "Claude Code / grok、Codex、Cursor 停止钩子已写入",
        "`%s install`，再在用到的工具里各做一次 selftest" % CMD if missing else "",
    )
    if (ROOT / ".git").exists():
        ignored = (
            subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", config["state_dir"] + "/x"]).returncode == 0
        )
        add(
            "state-ignored",
            "passed" if ignored else "failed",
            "状态目录 %s %s被 Git 忽略" % (config["state_dir"], "" if ignored else "没有"),
            "" if ignored else "把 %s/ 加进 .gitignore" % config["state_dir"],
        )
    statuses = {c["status"] for c in checks}
    status = "failed" if "failed" in statuses else "incomplete" if "incomplete" in statuses else "ready"
    return {
        "tool": "agent-gate",
        "status": status,
        "ok": status == "ready",
        "sources": sources,
        "hooks": hooks,
        "checks": checks,
        "note": "只核对配置与安装；各工具是否真的执行钩子要靠 selftest 实测",
    }


def cmd_doctor(config: dict, args) -> str:
    report = doctor_report(config)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        target = Path(args.report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "\n", encoding="utf-8")
    if not report["ok"]:
        raise GateError(text)
    return text


def cmd_selftest(config: dict, args) -> str:
    """开一个只有一项的演练任务，用来确认当前应用会执行停止钩子。"""
    proof_dir = state_dir(config) / "selftest"
    proof_dir.mkdir(parents=True, exist_ok=True)
    proof = (proof_dir / "proof.txt").relative_to(ROOT)
    with locked(config):
        if read_run(config) or open_markers(config):
            raise GateError("已有进行中（或没有正常结束）的门禁任务，不能开自检")
        run = {
            "id": "selftest-" + time.strftime("%H%M%S"),
            "goal": "门禁自检",
            "started_at": now(),
            "session": None,
            "continuations": 0,
            "hook_calls": {},
            "commits": [],
            "skipped_commits": {},
            "source": None,
            "range": None,
            "source_baselines": {},
            "source_write": {},
            "source_acks": {},
            "auth_quote": None,
            "forced_stop": None,
            "notes": [],
            "selftest": True,
            "items": {
                "S1": {
                    "id": "S1",
                    "title": "执行 `echo ok > %s` 写入自检凭据" % proof,
                    "covers": [],
                    "status": "pending",
                    "result": None,
                    "evidence": [],
                    "reason": None,
                    "detail": None,
                    "added_at": now(),
                }
            },
        }
        write_json(current_path(config), run)
        write_marker(config, run)
    return (
        "自检任务已开始。现在请直接结束本轮回复，不要做其他事。\n"
        "停止钩子生效时，你会立刻收到【门禁】消息，届时按消息完成：先执行 `echo ok > %s`，"
        "再执行 `%s done S1 --result pass --evidence file:%s`，最后 `%s finish` 并把总结交给用户。"
        % (proof, CMD, proof, CMD)
    )


# ---------------------------------------------------------------- 入口


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=CMD, description="Agent 长任务门禁：清单 + 证据 + 停止钩子。")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("start", help="开始一个门禁任务")
    p.add_argument("--goal", required=True, help="一句话说明任务")
    p.add_argument("--source", help="源项目名（project.json 的 sources 键）")
    p.add_argument("--since-last", action="store_true", help="从验收记录里该源项目上次验收到的提交开始")
    p.add_argument("--range", help="提交范围 <起点>..<终点>")
    p.add_argument("--to", help="范围终点，默认源项目 HEAD；测试环境填已部署的提交")
    p.add_argument(
        "--allow-source-write", nargs="*", metavar="GLOB", help="用户授权写源码；可跟路径通配，不跟表示不限路径"
    )
    p.add_argument("--auth-quote", help="用户授权的原话")
    p.add_argument(
        "--skip-affected", metavar="REASON", help="影响分析命令确实跑不起来时跳过（会先实际跑一次；理由和报错写进总结）"
    )

    p = sub.add_parser("add", help="登记清单项")
    p.add_argument("id")
    p.add_argument("title")
    p.add_argument("--covers", nargs="*", metavar="SHA", help="这一项覆盖的源项目提交")
    p.add_argument(
        "--cases", nargs="*", metavar="CASE", help="这一项要证明的案例编号；运行证据里必须有它们，报通过时它们必须通过"
    )

    p = sub.add_parser("skip-case", help="说明影响分析算出的某些必测案例为什么不跑")
    p.add_argument("ids", nargs="+")
    p.add_argument("--reason", required=True)

    p = sub.add_parser("skip-commit", help="说明某个提交为什么不需要测")
    p.add_argument("sha")
    p.add_argument("--reason", required=True)

    p = sub.add_parser("done", help="完成一项并登记证据")
    p.add_argument("id")
    p.add_argument("--result", required=True, choices=RESULTS)
    p.add_argument("--evidence", required=True, nargs="+", metavar="KIND:VALUE")
    p.add_argument("--note", help="说明；结果是 fail/incomplete 时必填")
    p.add_argument(
        "--detail-json", metavar="JSON|FILE", help="结构化明细：JSON 对象或对象列表（列表按表格列进总结），可写文件路径"
    )
    p.add_argument("--kv", action="append", metavar="KEY=VALUE", help="结构化明细的一个键值，可多次")

    p = sub.add_parser("running", help="标记一项正在跑（长时间运行的案例），钩子显示等待中")
    p.add_argument("id")
    p.add_argument("--note", required=True, help="在跑什么：运行编号、预计多久")

    p = sub.add_parser("block", help="这一项需要用户处理")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--detail", required=True)

    p = sub.add_parser("ack-source", help="说明源项目上不是本任务造成的改动或提交")
    p.add_argument("source")
    p.add_argument("path", help="相对路径；或 HEAD、refs/...、stash、index-flags、git-meta（这些要带 --user-quote）")
    p.add_argument("--reason", required=True)
    p.add_argument("--user-quote", help="用户确认的原话")

    p = sub.add_parser("pending", help="待验收：上次验收之后的提交、必测案例和平台上的通过记录（只读）")
    p.add_argument("source", nargs="?", help="源项目名，默认全部")
    p.add_argument("--brief", action="store_true", help="只列概况和前几个待跑案例")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("accept", help="不开门禁、自己测完后，记下验收到哪个提交")
    p.add_argument("source", nargs="?", help="源项目名，只有一个时可省略")
    p.add_argument("--to", default="HEAD", help="验收到的提交，默认源项目 HEAD")
    p.add_argument("--note", required=True, help="这次怎么测的")
    p.add_argument("--user-quote", help="越过没结清的门禁缺口时必填：用户同意的原话")
    sub.add_parser("remind", help="会话开始钩子：提醒进行中的门禁任务或待验收提交（由各工具调用）")
    p = sub.add_parser("status", help="查看进度和未满足的条件")
    p.add_argument("--verbose", action="store_true", help="列出源项目已有改动、结构化明细等全部明细")
    sub.add_parser("check", help="只做检查，未通过时退出码 1")
    p = sub.add_parser("finish", help="收尾：检查通过后输出总结并写验收记录")
    p.add_argument("--force", action="store_true", help="用户要求带着未满足的条件结束（❌，必须带 --user-quote）")
    p.add_argument("--user-quote", help="用户要求强制结束的原话")
    p = sub.add_parser("abort", help="作废当前任务（只在用户要求时使用，必须带 --user-quote）")
    p.add_argument("--reason", required=True)
    p.add_argument("--user-quote", help="用户要求作废的原话")
    p = sub.add_parser("hook", help="停止钩子入口（由各工具调用）")
    p.add_argument("--format", choices=("stderr", "cursor"), default="stderr")
    p = sub.add_parser("install", help="把停止钩子写进 Claude Code、Codex、Cursor 的项目配置")
    p.add_argument("--target", help="目标项目根目录，默认本项目")
    sub.add_parser("selftest", help="开一个演练任务，确认当前应用会执行停止钩子")
    p = sub.add_parser("source", help="登记源项目")
    source_sub = p.add_subparsers(dest="source_command", required=True)
    p = source_sub.add_parser("add", help="登记或更新一个源项目（只读校验它是 Git 仓库）")
    p.add_argument("name")
    p.add_argument("path", help="源项目根目录，相对本项目或绝对路径")
    p.add_argument("--note")
    p = sub.add_parser("doctor", help="接入体检：源项目、停止钩子、状态目录；未就绪时退出码 1")
    p.add_argument("--report", help="同时把体检结果写到这个 JSON 文件，供接入任务清单登记")
    return parser


COMMANDS = {
    "start": cmd_start,
    "add": cmd_add,
    "skip-commit": cmd_skip_commit,
    "skip-case": cmd_skip_case,
    "done": cmd_done,
    "running": cmd_running,
    "block": cmd_block,
    "ack-source": cmd_ack_source,
    "pending": cmd_pending,
    "accept": cmd_accept,
    "remind": cmd_remind,
    "status": cmd_status,
    "check": cmd_check,
    "finish": cmd_finish,
    "abort": cmd_abort,
    "install": cmd_install,
    "selftest": cmd_selftest,
    "source": cmd_source_add,
    "doctor": cmd_doctor,
}


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in ("hook", "remind"):
        # project.json 坏了也不能让钩子直接崩：按猜到的状态目录继续，进行中的任务按它自己的配置快照检查
        config, error = load_config_safe()
        if error is not None:
            log_hook_error(config, args.command + "-config", error)
        if args.command == "hook":
            return cmd_hook(config, args)
        output = cmd_remind(config, args)
        if output:
            print(output)
        return 0
    try:
        config = load_config()
    except (OSError, ValueError) as error:
        print(
            "agent-gate/project.json 读不了：%s。把它恢复成合法 JSON（git diff 看改了什么）。" % error, file=sys.stderr
        )
        return 1
    try:
        output = COMMANDS[args.command](config, args)
        if output:
            print(output)
        return 0
    except GateError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
