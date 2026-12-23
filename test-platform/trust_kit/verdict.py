"""按运行记录判断一个案例算不算通过。纯函数，不读库、不调 git，由调用方把数据和祖先判断传进来。

一条运行记录是字典::

    {"source": 来自哪个库, "id": 库内递增编号, "ts": 秒级时间, "status": "passed"/"failed"/其他,
     "versioned": 记录里有没有版本字段, "commit": 被测版本的 40 位提交号或 None}

还可以带 "excluded": True，表示调用方认定它不能当证据（比如跑在别的环境），只列出来。

哪些记录进入判定：从起点开始的全部记录，通过和失败用同一个起点。起点是相关提交的时间；如果更早就有
“版本包含全部相关提交”的通过或失败（两边时钟不一致，或任务开始前就跑过），起点提前到其中最早的一条。
起点之前的失败不影响结论，但会列出来。

进入判定的记录怎么算：

- 版本包含全部相关提交的，算。
- 版本不含相关提交的，通过和失败都不算；失败会列出来。
- 版本不明的（字段为空、格式不对、提交查不到）：失败算，宁可多查一次，不可漏掉失败；
  通过不算，除非调用方说明这次不要求版本。
- 没有版本字段的旧记录：失败算；通过只有在相关提交的时间之后才算，另外标出。两种情况例外：同一个库里
  已经出现过带版本字段的记录，之后写入的按版本不明处理；旧记录通过之后又出现版本不含相关提交的记录，
  说明当时服务还是旧的，这次通过不算。
- 没跑完、跳过的不改变结论，只列出来。
"""
import re

MISSING = "missing"
FAILED = "failed"
NEEDS_REASON = "needs_reason"
UNKNOWN_CAUSE = "unknown_cause"
VERSION_UNKNOWN = "version_unknown"
VERSION_OLD = "version_old"
PASSED = "passed"
PASSED_UNBOUND = "passed_unbound"
PASSED_UNKNOWN = "passed_unknown"
ACCEPTED = (PASSED, PASSED_UNBOUND, PASSED_UNKNOWN)

LABELS = {
    MISSING: "没有记录",
    FAILED: "最近一次失败",
    NEEDS_REASON: "先失败后通过，还没写原因",
    UNKNOWN_CAUSE: "失败原因不明",
    VERSION_UNKNOWN: "跑的版本不明",
    VERSION_OLD: "跑的版本不含相关改动",
    PASSED: "通过",
    PASSED_UNBOUND: "通过，但旧记录没绑定提交",
    PASSED_UNKNOWN: "通过，但版本不明",
}
CAUSES = {"env": "环境", "data": "数据", "case": "案例本身", "source": "被测代码缺陷", "unknown": "不明"}


def key(record):
    """一条运行记录的唯一标识，原因说明用它绑定到具体的失败。"""
    return "%s#%s" % (record["source"], record["id"])


def name(record):
    """提示里怎么称呼这条记录：调用方给了 label 就用它，否则用编号。"""
    return str(record.get("label") or record["id"])


def valid_reason(reason):
    return (reason.get("cause") in CAUSES and bool(str(reason.get("note") or "").strip())
            and (reason["cause"] != "source" or bool(reason.get("ref"))))


def unresolved_failure(result):
    """失败过（包括在旧版本上），之后没有算数的通过。这时说明“不再跑”，和从没跑过不是一回事。"""
    return bool(result["failures"] or result["ignored"]) and result["state"] in (FAILED, VERSION_OLD, VERSION_UNKNOWN)


def judge(records, after, commits, contains, reasons=(), require_version=True, versioned_since=None):
    """判断一个案例。

    after：相关提交的时间；commits：相关提交列表；contains(提交, 版本) 返回版本是否包含该提交，查不到返回 None。
    reasons：按书写先后排列的原因说明 ``{"failures": [失败记录的 key], "cause", "note", "ref"}``；
    每次失败以最后一条覆盖它的说明为准，之后新出现的失败没有被覆盖，要重新写。
    require_version：False 表示这次不针对某个版本，版本不明的通过也算，状态另标为 PASSED_UNKNOWN。
    versioned_since：{库: 该库第一条带版本字段的记录编号}，整个库都没有的不列。

    返回 state、reason（一句话理由）、run（作为依据的通过记录）、passes（最近一次失败之后算数的通过）、
    failures（算数的失败）、ignored（旧版本上的失败，不算但要列出）、earlier（起点之前的失败，同样只列出）、
    excluded（被调用方排除的）、reasons（用上的说明）、incomplete（最近结论之后没跑完的）。
    """
    judged = [(r, _version(r, commits, contains, versioned_since or {})) for r in _in_order(records)]
    proven = [r["ts"] for r, v in judged
              if commits and v == "bound" and r["status"] in ("passed", "failed") and not r.get("excluded")]
    start = min([after] + proven)
    earlier = [r for r, _ in judged if r["ts"] < start and r["status"] == "failed"]
    judged = [(r, v) for r, v in judged if r["ts"] >= start]
    window = [(r, v) for r, v in judged if not r.get("excluded")]
    decided = [(r, v) for r, v in window if r["status"] in ("passed", "failed")]
    last_old = max((n for n, (_, v) in enumerate(window) if v == "old"), default=-1)

    def counts(position, record, version):
        if record["status"] == "failed":
            return version != "old"
        return (version == "bound" or (version == "unbound" and record["ts"] >= after and position > last_old)
                or (version == "unknown" and not require_version))

    counted = [(r, v) for n, (r, v) in enumerate(window) if r["status"] in ("passed", "failed") and counts(n, r, v)]
    failures = [r for r, _ in counted if r["status"] == "failed"]
    ignored = [r for r, v in decided if r["status"] == "failed" and v == "old"]
    passes = []
    for record, version in counted:
        passes = [] if record["status"] == "failed" else passes + [(record, version)]
    last = counted[-1][0] if counted else None
    tail = [r for r, _ in window]
    tail = tail[tail.index(last) + 1:] if last else tail
    result = {"run": None, "passes": [r for r, _ in passes], "failures": failures, "ignored": ignored, "reasons": [],
              "earlier": earlier,
              "excluded": [r for r, _ in judged if r.get("excluded")],
              "incomplete": [r for r in tail if r["status"] not in ("passed", "failed")]}

    def done(state, reason):
        return dict(result, state=state, reason=reason)

    if not counted:
        if not decided:
            return done(MISSING, "没跑完，没有结论" if window else LABELS[MISSING])
        # 走到这里，每条通过或失败要么版本不对，要么是被后来的旧版本记录推翻的旧记录
        record, version = ([d for d in decided if d[1] != "unbound"] or [w for w in window if w[1] == "old"])[-1]
        state = VERSION_OLD if version == "old" else VERSION_UNKNOWN
        return done(state, "run %s %s%s" % (
            name(record), _describe(record, version),
            "；run %s 在旧版本上失败过" % name(ignored[-1]) if ignored else ""))

    covering = {key(f): [r for r in reasons if valid_reason(r) and key(f) in (r.get("failures") or [])]
                for f in failures}
    for reason in reasons:
        if any(found and found[-1] is reason for found in covering.values()):
            result["reasons"].append(reason)
    if not passes:
        later = [r for r in tail if r["status"] == "passed"]
        return done(FAILED, "run %s 失败%s" % (
            name(last), "，之后 run %s 虽然通过但版本不明或不含相关改动" % name(later[-1]) if later else ""))
    # 依据优先用版本最清楚的通过，同样清楚的取最近一次
    state, result["run"] = next(
        (state, r) for wanted, state in (("bound", PASSED), ("unbound", PASSED_UNBOUND), ("unknown", PASSED_UNKNOWN))
        for r, version in reversed(passes) if version == wanted)
    unexplained = [f for f in failures if not covering[key(f)]]
    if unexplained:
        return done(NEEDS_REASON, "run %s 失败，run %s 通过" % (
            "、".join(name(f) for f in unexplained[-3:]), name(result["run"])))
    if any(found[-1]["cause"] == "unknown" for found in covering.values()):
        return done(UNKNOWN_CAUSE, "run %s 失败过，原因写的是不明" % name(failures[-1]))
    return done(state, "run %s 通过" % name(result["run"]))


def valid_commit(record):
    return isinstance(record["commit"], str) and bool(re.fullmatch("[0-9a-f]{40}", record["commit"]))


def _version(record, commits, contains, versioned_since):
    """bound 包含全部相关提交；old 不含；unknown 说不清；unbound 接入版本字段之前的旧记录。"""
    if not record["versioned"]:
        since = versioned_since.get(record["source"])
        return "unbound" if since is None or record["id"] < since else "unknown"
    if not valid_commit(record):
        return "unknown"
    for related in commits:
        found = contains(related, record["commit"])
        if not found:
            return "unknown" if found is None else "old"
    return "bound"


def _describe(record, version):
    if version == "old":
        return "的版本 %s 不含相关改动" % record["commit"][:10]
    return "的版本 %s 查不到" % record["commit"][:10] if valid_commit(record) else "的版本不明"


def _in_order(records):
    """按时间排；同一秒内同一个库按编号排。两个库同一秒分不出先后时，把最后失败的那个库排在后面。"""
    ordered = sorted(records, key=lambda r: (r["ts"], r["id"]))
    ending = {(r["ts"], r["source"]): r["status"] == "failed" for r in ordered if r["status"] in ("passed", "failed")}
    return sorted(ordered, key=lambda r: (r["ts"], ending.get((r["ts"], r["source"]), False), r["source"], r["id"]))
