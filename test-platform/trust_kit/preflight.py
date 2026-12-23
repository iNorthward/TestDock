"""跑前检查和冒烟：先查环境，全部满足才按顺序跑冒烟案例，有一个不过就停。

项目给一个 Plan，再传入跑案例的函数 run_case(case_id)，返回带 ok、status 的结果字典。
检查函数返回 met / unmet / unknown；抛异常算“查不了”，同样不能往下跑。
"""
import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

MET, UNMET, UNKNOWN = "met", "unmet", "unknown"
PASSED, NOT_READY, SMOKE_FAILED = "passed", "not_ready", "smoke_failed"
# 2 是命令行参数写错时 argparse 用的退出码，这里避开。
EXIT_CODES = {PASSED: 0, NOT_READY: 3, SMOKE_FAILED: 4}
LABELS = {MET: "满足", UNMET: "不满足", UNKNOWN: "查不了"}


@dataclass(frozen=True)
class Finding:
    status: str
    detail: str = ""
    fix: str = ""


def met(detail=""):
    return Finding(MET, detail)


def unmet(detail, fix=""):
    return Finding(UNMET, detail, fix)


def unknown(detail, fix=""):
    return Finding(UNKNOWN, detail, fix)


@dataclass(frozen=True)
class Check:
    name: str
    look: object  # 不带参数的检查函数，返回 Finding
    required: bool = True  # False 只提示，不拦冒烟


@dataclass(frozen=True)
class Plan:
    checks: list
    smoke: list = field(default_factory=list)  # 案例编号，按执行顺序
    skipped: list = field(default_factory=list)  # (案例编号, 这次为什么不跑)


def inspect(check):
    try:
        finding = check.look()
        if not isinstance(finding, Finding) or finding.status not in LABELS:
            finding = unknown("检查函数没有返回有效结果")
    except Exception as error:
        finding = unknown("%s: %s" % (type(error).__name__, error))
    return {"name": check.name, "status": finding.status, "detail": finding.detail, "fix": finding.fix, "required": check.required}


def attempt(run_case, case_id):
    started = time.monotonic()
    try:
        result = run_case(case_id)
        result = result if isinstance(result, dict) else {"error": "没有返回结果"}
    except Exception as error:
        result = {"ok": None, "status": "incomplete", "error": "%s: %s" % (type(error).__name__, error)}
    status = result.get("status")
    if status == "passed" and result.get("ok") is not True or status not in ("passed", "failed", "skipped"):
        status = "incomplete"
    row = {"id": case_id, "status": status, "durationMs": int((time.monotonic() - started) * 1000)}
    if result.get("runId") is not None:
        row["runId"] = result["runId"]
    if status != "passed":
        row["reason"] = reason(result)
    return row


def reason(result):
    if result.get("error"):
        return str(result["error"])
    for sub in result.get("subs") or []:
        if isinstance(sub, dict) and sub.get("ok") is not True:
            return "%s：%s" % (sub.get("label", ""), sub.get("detail", ""))
    return "没有写明原因"


def run(plan, run_case=None):
    """run_case 为 None 时只检查。检查项全部查完再下结论，一次列出所有缺的。"""
    if not plan.checks:
        raise ValueError("跑前检查至少要有一项")
    checks = [inspect(check) for check in plan.checks]
    ready = all(row["status"] == MET for row in checks if row["required"])
    smoke, status = [], PASSED if ready else NOT_READY
    if ready and run_case is not None:
        for case_id in plan.smoke:
            smoke.append(attempt(run_case, case_id))
            if smoke[-1]["status"] != "passed":
                break
        # 一个都没跑不能算冒烟通过。
        if not smoke or smoke[-1]["status"] != "passed":
            status = SMOKE_FAILED
    return {"status": status, "exitCode": EXIT_CODES[status], "smokeRequested": run_case is not None, "checks": checks,
            "smoke": smoke, "notRun": list(plan.smoke[len(smoke):]),
            "skipped": [{"id": case_id, "reason": why} for case_id, why in plan.skipped]}


def summary(report):
    lines = ["跑前检查"]
    for row in report["checks"]:
        lines.append("  [%s] %s%s%s" % (LABELS[row["status"]], row["name"], "" if row["required"] else "（只提示）",
                                       "：" + row["detail"] if row["detail"] else ""))
        if row["status"] != MET and row["fix"]:
            lines.append("      怎么修：" + row["fix"])
    if report["smokeRequested"]:
        lines.append("冒烟")
        for row in report["smoke"]:
            lines.append("  [%s] %s，%.1f 秒%s" % ({"passed": "通过", "failed": "失败"}.get(row["status"], "未完成"), row["id"],
                                                row["durationMs"] / 1000, "：" + row["reason"] if "reason" in row else ""))
        if report["notRun"]:
            lines.append("  没有跑：" + "、".join(report["notRun"]))
        for row in report["skipped"]:
            lines.append("  跳过 %s：%s" % (row["id"], row["reason"]))
    if report["status"] == NOT_READY:
        lines.append("结论：前置不满足，已停止" + ("，冒烟一个都没跑" if report["smokeRequested"] else ""))
    elif report["status"] == SMOKE_FAILED:
        lines.append("结论：冒烟不过，已停止" if report["smoke"] else "结论：没有可以跑的冒烟案例，不能算通过")
    elif report["smokeRequested"]:
        lines.append("结论：通过，冒烟 %d 个%s" % (len(report["smoke"]), "，跳过 %d 个" % len(report["skipped"]) if report["skipped"] else ""))
    else:
        lines.append("结论：前置满足（只检查，没有跑冒烟）")
    return "\n".join(lines)


def save(report, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(part, path)


def add_arguments(parser):
    parser.add_argument("--smoke", action="store_true", help="检查通过后跑冒烟案例")
    parser.add_argument("--allow-live", action="store_true", help="允许跑写数据的冒烟案例")
    parser.add_argument("--output", help="机器可读结果写到哪个文件")
    return parser


def main(make_plan, run_case, argv=None, parser=None, output=None):
    """make_plan(args) 返回 Plan；parser 可以带项目自己的参数；output 是没给 --output 时的结果文件。返回退出码。"""
    args = add_arguments(parser or argparse.ArgumentParser(description="跑前检查和冒烟")).parse_args(argv)
    report = run(make_plan(args), run_case if args.smoke else None)
    print(summary(report))
    target = args.output or (output() if callable(output) else output)
    if target:
        save(report, target)
        print("结果文件：%s" % target)
    sys.stdout.flush()
    return report["exitCode"]
