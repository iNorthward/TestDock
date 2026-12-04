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


class GateError(Exception):
    """可预期的使用错误，打印给 Agent 看。"""


# ---------------------------------------------------------------- 基础工具


def load_config(path: Path = None) -> dict:
    path = path or CONFIG_PATH
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        for key, value in data.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(value)
            else:
                config[key] = value
    return config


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
    return json.loads(path.read_text(encoding="utf-8"))


def require_run(config: dict) -> dict:
    run = read_run(config)
    if not run:
        raise GateError("没有进行中的门禁任务。先运行 `%s start --goal ...`。" % CMD)
    return run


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


def source_snapshot(repo: Path) -> dict:
    return {"head": git(repo, "rev-parse", "HEAD").strip(), "dirty": git_dirty(repo)}


def now() -> float:
    return time.time()


def fmt_time(value: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def matches_any(path: str, patterns: list) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


# ---------------------------------------------------------------- 证据核对


def run_history_dbs(config: dict) -> list:
    found = []
    for pattern in config["evidence"].get("run_history_globs") or []:
        found += [Path(p) for p in sorted(glob.glob(str(project_path(pattern))))]
    return found


def read_history_run(config: dict, value: str) -> dict:
    """value 为 `<id>` 或 `<库路径>#<id>`。只读打开平台的运行历史库。"""
    if "#" in value:
        db_part, run_id = value.rsplit("#", 1)
        dbs = [project_path(db_part)]
    else:
        run_id, dbs = value, run_history_dbs(config)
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
                        "db": str(db.relative_to(ROOT) if db.is_relative_to(ROOT) else db),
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
    }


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
            if record["status"] != evidence["status"] or record["ts"] != evidence["ts"]:
                problems.append("运行 %s 的记录与登记时不一致" % evidence["value"])
        except GateError as error:
            problems.append(str(error))
    return problems


# ---------------------------------------------------------------- 检查


def check_run(config: dict, run: dict) -> list:
    """返回所有未满足的条件。空列表表示可以 finish。"""
    problems = []
    items = run["items"]
    if not items:
        problems.append("清单是空的：先用 `add` 登记要做的每一项")
    for item in items.values():
        label = "[%s] %s" % (item["id"], item["title"])
        if item["status"] == "pending":
            problems.append("%s 还没做完" % label)
        elif item["status"] == "done":
            if not item["evidence"]:
                problems.append("%s 没有证据" % label)
            for evidence in item["evidence"]:
                problems += ["%s：%s" % (label, p) for p in verify_evidence(config, evidence)]
                if evidence["type"] == "run" and item["result"] == "pass" and evidence["status"] != "passed":
                    problems.append(
                        "%s 报为通过，但运行 %s 的平台记录是 %s" % (label, evidence["value"], evidence["status"])
                    )
    covered = {sha for item in items.values() for sha in item.get("covers", [])}
    for commit in run.get("commits", []):
        if commit["sha"] not in covered and commit["sha"] not in run["skipped_commits"]:
            problems.append(
                "提交 %s %s 既没有被任何清单项覆盖，也没有用 skip-commit 说明为什么不测"
                % (commit["sha"][:10], commit["subject"])
            )
    problems += check_sources(config, run)
    return problems


def check_sources(config: dict, run: dict) -> list:
    problems = []
    for name, base in run["source_baselines"].items():
        repo = project_path(config["sources"][name]["path"])
        try:
            snap = source_snapshot(repo)
        except GateError as error:
            problems.append(str(error))
            continue
        acked = run["source_acks"].get(name, {})
        if snap["head"] != base["head"] and "HEAD" not in acked:
            problems.append(
                "源项目 %s 的 HEAD 从 %s 变成了 %s。门禁禁止 Agent 提交；如果是用户自己提交的，用 "
                "`ack-source %s HEAD --reason ...` 说明" % (name, base["head"][:10], snap["head"][:10], name)
            )
        changed = []
        for rel, digest in snap["dirty"].items():
            if rel not in base["dirty"] or base["dirty"][rel] != digest:
                changed.append(rel)
        changed += [rel for rel in base["dirty"] if rel not in snap["dirty"]]
        writable = run["source_write"].get(name)
        for rel in sorted(set(changed)):
            if rel in acked:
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
        if existing and not args.replace:
            raise GateError(
                "已有进行中的门禁任务 %s（%s）。继续它，或让用户决定是否 `abort`。" % (existing["id"], existing["goal"])
            )
        sources = config["sources"]
        started = now()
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
            "auth_quote": args.auth_quote,
            "forced_stop": None,
            "notes": [],
        }
        for name, spec in sources.items():
            run["source_baselines"][name] = source_snapshot(project_path(spec["path"]))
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
        if args.allow_source_write is not None:
            name = run["source"] or (next(iter(sources)) if len(sources) == 1 else None)
            if not name:
                raise GateError("授权写源码时请用 --source 指定源项目")
            if not args.auth_quote:
                raise GateError("授权写源码必须用 --auth-quote 原样记下用户的授权原话")
            run["source_write"][name] = list(args.allow_source_write)
        write_json(current_path(config), run)
    return render_status(config, run, header="门禁任务已开始：%s" % run["id"])


def last_ledger_head(config: dict, source: str):
    ledger = project_path(config["ledger"])
    if not ledger.exists():
        return None
    head = None
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry.get("source") == source and entry.get("range", {}).get("to"):
            head = entry["range"]["to"]
    return head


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
            "status": "pending",
            "result": None,
            "evidence": [],
            "reason": None,
            "detail": None,
            "added_at": now(),
        }

    run = mutate(config, change)
    return "已登记 [%s]。当前还剩 %d 项未完成。" % (args.id, pending_count(run))


def cmd_skip_commit(config: dict, args) -> str:
    def change(run):
        full = [c["sha"] for c in run["commits"] if c["sha"].startswith(args.sha)]
        if len(full) != 1:
            raise GateError("%s 不在本次提交范围内（或不唯一）" % args.sha)
        run["skipped_commits"][full[0]] = args.reason

    mutate(config, change)
    return "已记录：提交 %s 不测，理由：%s" % (args.sha, args.reason)


def cmd_done(config: dict, args) -> str:
    def change(run):
        item = run["items"].get(args.id)
        if not item:
            raise GateError("没有清单项 %s" % args.id)
        evidence = [parse_evidence(config, raw, run["started_at"], bool(run.get("selftest"))) for raw in args.evidence]
        item.update(status="done", result=args.result, evidence=evidence, detail=args.note, done_at=now())

    run = mutate(config, change)
    return "已完成 [%s]（%s）。还剩 %d 项。" % (args.id, args.result, pending_count(run))


def cmd_block(config: dict, args) -> str:
    def change(run):
        item = run["items"].get(args.id)
        if not item:
            raise GateError("没有清单项 %s" % args.id)
        if args.reason not in config["stop_reasons"]:
            raise GateError("停止原因只能是：%s" % ", ".join("%s（%s）" % kv for kv in config["stop_reasons"].items()))
        item.update(status="blocked", reason=args.reason, detail=args.detail, done_at=now())

    run = mutate(config, change)
    return "已标记 [%s] 需要用户处理。还剩 %d 项。" % (args.id, pending_count(run))


def cmd_ack_source(config: dict, args) -> str:
    def change(run):
        if args.source not in run["source_baselines"]:
            raise GateError("未配置的源项目：%s" % args.source)
        run["source_acks"].setdefault(args.source, {})[args.path] = args.reason

    mutate(config, change)
    return "已记录源项目 %s 的 %s：%s。总结里会列给用户确认。" % (args.source, args.path, args.reason)


def pending_count(run: dict) -> int:
    return sum(1 for item in run["items"].values() if item["status"] == "pending")


def render_status(config: dict, run: dict, header: str = None) -> str:
    lines = [header or "门禁任务 %s：%s" % (run["id"], run["goal"])]
    lines.append(
        "开始于 %s；钩子拦截 %d 次（上限 %d）"
        % (fmt_time(run["started_at"]), run["continuations"], config["max_continuations"])
    )
    if run["range"]:
        lines.append(
            "源项目 %s：%s..%s，共 %d 个提交"
            % (run["source"], (run["range"]["from"] or "")[:10], run["range"]["to"][:10], len(run["commits"]))
        )
    for name, paths in run["source_write"].items():
        lines.append("写源码授权 %s：%s（用户原话：%s）" % (name, ", ".join(paths) or "不限路径", run["auth_quote"]))
    for item in run["items"].values():
        mark = {"pending": "[ ]", "done": "[x]", "blocked": "[!]"}[item["status"]]
        extra = item["result"] or item["reason"] or ""
        lines.append("%s %s %s %s" % (mark, item["id"], item["title"], ("（%s）" % extra) if extra else ""))
    problems = check_run(config, run)
    lines.append("")
    lines.append("尚未满足：" if problems else "全部条件已满足，可以运行 `%s finish`。" % CMD)
    lines += ["- " + p for p in problems]
    return "\n".join(lines)


def cmd_status(config: dict, args) -> str:
    run = read_run(config)
    if not run:
        return "没有进行中的门禁任务。"
    return render_status(config, run)


def cmd_check(config: dict, args) -> str:
    run = require_run(config)
    problems = check_run(config, run)
    if problems:
        raise GateError("门禁未通过：\n" + "\n".join("- " + p for p in problems))
    return "门禁检查通过。"


def summary_markdown(config: dict, run: dict, problems: list) -> str:
    items = list(run["items"].values())
    blocked = [i for i in items if i["status"] == "blocked"]
    failed = [i for i in items if i["status"] == "done" and i["result"] != "pass"]
    if problems or run.get("forced_stop"):
        state = "❌ 未完成"
    elif blocked or failed:
        state = "⚠️ 部分完成"
    else:
        state = "✅ 完成"
    out = [
        "## %s：%s" % (state, run["goal"]),
        "",
        "门禁任务 `%s`，%s 开始。" % (run["id"], fmt_time(run["started_at"])),
        "",
    ]
    attention = []
    attention += [
        "[%s] %s：%s（%s）" % (i["id"], i["title"], i["detail"], config["stop_reasons"].get(i["reason"], i["reason"]))
        for i in blocked
    ]
    attention += ["[%s] %s：结果 %s %s" % (i["id"], i["title"], i["result"], i["detail"] or "") for i in failed]
    for name, acks in run["source_acks"].items():
        attention += ["源项目 %s 的 %s：%s" % (name, path, reason) for path, reason in acks.items()]
    attention += problems
    out.append("**需关注**")
    out += ["- " + a for a in attention] or ["- 无"]
    out += ["", "**已完成**"]
    out += [
        "- [%s] %s：%s；证据 %s"
        % (i["id"], i["title"], i["result"], "、".join("%s:%s" % (e["type"], e["value"]) for e in i["evidence"]))
        for i in items
        if i["status"] == "done"
    ] or ["- 无"]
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
    changes = []
    for name, base in run["source_baselines"].items():
        repo = project_path(config["sources"][name]["path"])
        try:
            snap = source_snapshot(repo)
            new = sorted(r for r, d in snap["dirty"].items() if base["dirty"].get(r, "∅") != d)
            if new:
                changes.append("%s：%s" % (name, "、".join(new)))
        except GateError as error:
            changes.append(str(error))
    out += ["", "**源项目改动**（未提交，需你复核）"]
    out += ["- " + c for c in changes] or ["- 无"]
    return "\n".join(out)


def cmd_finish(config: dict, args) -> str:
    with locked(config):
        run = require_run(config)
        problems = check_run(config, run)
        if problems and not args.force:
            raise GateError("还不能结束：\n" + "\n".join("- " + p for p in problems))
        summary = summary_markdown(config, run, problems)
        run["finished_at"] = now()
        run["summary"] = summary
        archive = state_dir(config) / "history" / ("%s.json" % run["id"])
        write_json(archive, run)
        if run["source"]:
            ledger = project_path(config["ledger"])
            ledger.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "run": run["id"],
                "finished_at": fmt_time(run["finished_at"]),
                "goal": run["goal"],
                "source": run["source"],
                "range": run["range"],
                "result": summary.splitlines()[0].split("：")[0].replace("## ", ""),
                "items": {i["id"]: i["result"] or i["status"] for i in run["items"].values()},
            }
            with ledger.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        current_path(config).unlink()
    return summary


def cmd_abort(config: dict, args) -> str:
    with locked(config):
        run = require_run(config)
        run["aborted"] = {"at": now(), "reason": args.reason}
        write_json(state_dir(config) / "history" / ("%s.json" % run["id"]), run)
        current_path(config).unlink()
    return "门禁任务 %s 已作废：%s" % (run["id"], args.reason)


# ---------------------------------------------------------------- 钩子


def session_key(payload: dict):
    for key in ("session_id", "sessionId", "conversation_id", "conversationId", "thread_id"):
        if payload.get(key):
            return str(payload[key])
    return None


def from_cursor(payload: dict) -> bool:
    """Cursor 的钩子载荷带这些字段；它还会兼容执行 .claude/settings.json 的钩子。"""
    return bool(payload.get("cursor_version") or payload.get("workspace_roots"))


def hook_decision(config: dict, payload: dict, fmt: str):
    """返回要发回会话的续跑消息；None 表示放行。"""
    if payload.get("reason") and payload.get("reason") != "end_turn":  # grok 的会话结束通知
        return None
    if payload.get("status") and payload.get("status") != "completed":  # Cursor 的中断或出错
        return None
    with locked(config):
        run = read_run(config)
        if not run:
            return None
        run.setdefault("hook_payload_keys", {})[fmt] = sorted(payload)[:40]
        if fmt == "stderr" and from_cursor(payload):  # 交给 .cursor/hooks.json，避免同一次结束拦两遍
            run["hook_calls"]["stderr_in_cursor"] = run["hook_calls"].get("stderr_in_cursor", 0) + 1
            write_json(current_path(config), run)
            return None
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
            write_json(current_path(config), run)
            return (
                "门禁条件已满足，但还没收尾。运行 `%s finish`，把它输出的总结原样交给用户，然后再结束。" % CMD
                if run["continuations"] <= config["max_continuations"]
                else None
            )
        if run["continuations"] >= config["max_continuations"]:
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
            config["max_continuations"],
            "\n".join("- " + p for p in shown),
            more,
            CMD,
            CMD,
            "|".join(config["stop_reasons"]),
            CMD,
        )
    )


def cmd_hook(config: dict, args) -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        message = hook_decision(config, payload, args.format)
    except Exception as error:  # 钩子出错一律放行，并留下记录
        try:
            log = state_dir(config) / "hook-errors.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as stream:
                stream.write("%s %s %r\n" % (fmt_time(now()), args.format, error))
        except OSError:
            pass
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


def _merge_stop_group(data: dict, command: str, timeout: int) -> bool:
    hooks = data.setdefault("hooks", {})
    groups = hooks.setdefault("Stop", [])
    for group in groups:
        for hook in group.get("hooks", []):
            if SCRIPT_REL in hook.get("command", ""):
                hook.update(command=command, timeout=timeout)
                return False
    groups.append({"hooks": [{"type": "command", "command": command, "timeout": timeout}]})
    return True


def cmd_install(config: dict, args) -> str:
    target = Path(args.target).resolve() if args.target else ROOT
    report = []
    claude = target / ".claude" / "settings.json"
    data = json.loads(claude.read_text(encoding="utf-8")) if claude.exists() else {}
    _merge_stop_group(data, HOOK_COMMANDS["claude"], 120)
    write_json(claude, data)
    report.append("Claude Code / grok：%s" % claude.relative_to(target))
    codex = target / ".codex" / "hooks.json"
    data = json.loads(codex.read_text(encoding="utf-8")) if codex.exists() else {}
    _merge_stop_group(data, HOOK_COMMANDS["codex"], 120)
    write_json(codex, data)
    report.append("Codex：%s（首次需要在 Codex 里信任这个钩子）" % codex.relative_to(target))
    cursor = target / ".cursor" / "hooks.json"
    data = json.loads(cursor.read_text(encoding="utf-8")) if cursor.exists() else {}
    data.setdefault("version", 1)
    stops = data.setdefault("hooks", {}).setdefault("stop", [])
    stops[:] = [s for s in stops if SCRIPT_REL not in s.get("command", "")]
    stops.append({"command": HOOK_COMMANDS["cursor"], "loop_limit": config["max_continuations"] + 1, "timeout": 120})
    write_json(cursor, data)
    report.append("Cursor / Grok Build：%s" % cursor.relative_to(target))
    ignored = (
        subprocess.run(["git", "-C", str(target), "check-ignore", "-q", config["state_dir"] + "/x"]).returncode == 0
    )
    if not ignored:
        report.append("注意：状态目录 %s 没有被 .gitignore 忽略，请补上" % config["state_dir"])
    return "已写入停止钩子：\n" + "\n".join("- " + r for r in report)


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
        if read_run(config):
            raise GateError("已有进行中的门禁任务，不能开自检")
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
    p.add_argument("--replace", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("add", help="登记清单项")
    p.add_argument("id")
    p.add_argument("title")
    p.add_argument("--covers", nargs="*", metavar="SHA", help="这一项覆盖的源项目提交")

    p = sub.add_parser("skip-commit", help="说明某个提交为什么不需要测")
    p.add_argument("sha")
    p.add_argument("--reason", required=True)

    p = sub.add_parser("done", help="完成一项并登记证据")
    p.add_argument("id")
    p.add_argument("--result", required=True, choices=RESULTS)
    p.add_argument("--evidence", required=True, nargs="+", metavar="KIND:VALUE")
    p.add_argument("--note")

    p = sub.add_parser("block", help="这一项需要用户处理")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--detail", required=True)

    p = sub.add_parser("ack-source", help="说明源项目上不是本任务造成的改动或提交")
    p.add_argument("source")
    p.add_argument("path", help="相对路径，或 HEAD")
    p.add_argument("--reason", required=True)

    sub.add_parser("status", help="查看进度和未满足的条件")
    sub.add_parser("check", help="只做检查，未通过时退出码 1")
    p = sub.add_parser("finish", help="收尾：检查通过后输出总结并写验收记录")
    p.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("abort", help="作废当前任务（只在用户要求时使用）")
    p.add_argument("--reason", required=True)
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
    "done": cmd_done,
    "block": cmd_block,
    "ack-source": cmd_ack_source,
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
    config = load_config()
    if args.command == "hook":
        return cmd_hook(config, args)
    try:
        print(COMMANDS[args.command](config, args))
        return 0
    except GateError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
