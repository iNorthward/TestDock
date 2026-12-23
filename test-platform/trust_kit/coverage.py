"""改了但没有被执行到的代码行：拿 ``git diff`` 的改动行对照执行数据，只出报告，不判通过或失败。

项目给一个 Measurement。files 的写法，路径与 diff 里的新文件路径一致::

    {"src/A.java": {"lines": {12: [没执行的指令数, 执行了的指令数, 没走到的分支数, 走到的分支数]}, "missing": []}}

lines 只含有可执行代码的行。missing 是装了这个文件、但没交回数据的进程：这时“没执行”下不了结论，算没有数据。
files 里没有的文件整个算没有数据。执行数据和行号必须来自同一个提交，提交不同直接报错。
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# 2 是命令行参数写错时 argparse 用的退出码，这里避开。
DONE, UNUSABLE = 0, 3
KINDS = (("executed", "执行了"), ("missed", "没执行"), ("noCode", "没有可执行代码"), ("noData", "没有数据"))
NOTES = ("执行到不等于断言查过：这里只说明代码跑过，不说明结果被检查过。",
         "跨多行的语句通常只在首行和方法调用所在的行有记录，只改了其余行时会归到“没有可执行代码”，要看它所在语句的首行。")


class Unusable(RuntimeError):
    """数据不能用来下结论：没有数据，或者和要看的提交对不上。"""


@dataclass(frozen=True)
class Measurement:
    tested: str  # 被测提交
    start: str
    end: str
    diff: str  # start 到 end 的 git diff
    files: dict
    cases: object = None  # {案例编号: {状态: 次数}}；None 表示查不到
    period: str = ""
    gaps: list = field(default_factory=list)  # 哪些进程、模块没有数据
    notes: list = field(default_factory=list)


def changed_lines(diff):
    """{新文件路径: {新文件行号: 内容}}。删除的行没有新行号，不算。"""
    changed, current, number, old, new = {}, None, 0, 0, 0
    for line in diff.split("\n"):
        if old > 0 or new > 0:  # 按块头写明的行数取正文，正文里像文件头的内容不会认错
            if line.startswith("+"):
                current[number] = line[1:].rstrip("\r")
            if not line.startswith(("-", "\\")):
                number, new = number + 1, new - 1
            if not line.startswith(("+", "\\")):
                old -= 1
        elif line.startswith("+++ "):
            path = line[4:].rstrip("\t")
            current = {} if path == "/dev/null" else changed.setdefault(path[2:], {})
        elif line.startswith("@@"):
            match = HUNK.match(line)
            old, number, new = int(match[1] or 1), int(match[2]), int(match[3] or 1)
    return {path: lines for path, lines in changed.items() if lines}


def compare(path, changed, data):
    """一个文件的改动行分类。partial 里的行同时也在 executed 里。"""
    row = {"path": path, "executed": [], "partial": [], "missed": [], "noCode": [], "noData": []}
    for number, text in sorted(changed.items()):
        counters = data["lines"].get(number) if data else None
        shown = {"line": number, "text": text}
        if data is None:
            row["noData"].append(shown)
        elif counters is None:
            row["noCode"].append(number)
        elif counters[1]:
            row["executed"].append(number)
            if counters[2] or counters[0]:
                why = "%d 个分支有 %d 个没走到" % (counters[2] + counters[3], counters[2]) if counters[2] else "行内有一部分代码没执行"
                row["partial"].append(dict(shown, why=why))
        else:
            row["noData" if data["missing"] else "missed"].append(shown)
    return row


def build(found):
    if found.tested != found.end:
        raise Unusable("执行数据来自提交 %s，范围终点是 %s，行号对不上，不能比较。" % (found.tested, found.end))
    files = [compare(path, lines, found.files.get(path)) for path, lines in sorted(changed_lines(found.diff).items())]
    return {"testedCommit": found.tested, "range": {"from": found.start, "to": found.end},
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"), "period": found.period,
            "summary": {key: sum(len(row[key]) for row in files) for key in ("executed", "partial", "missed", "noCode", "noData")},
            "gaps": list(found.gaps), "cases": found.cases, "files": files, "notes": [*NOTES, *found.notes]}


def markdown(report):
    total = report["summary"]
    lines = ["# 改动代码执行情况", "", "- 被测提交：`%s`" % report["testedCommit"],
             "- 改动范围：`%s..%s`" % (report["range"]["from"][:10], report["range"]["to"][:10]),
             "- 记录时间：%s" % (report["period"] or "不明"),
             "- 改动行：" + "，".join("%s %d" % (label, total[key]) for key, label in KINDS)
             + "；执行了的行里有 %d 行只走到一部分" % total["partial"], "", "## 没有数据的部分", ""]
    lines += ["- " + gap for gap in report["gaps"]] or ["无"]
    for key, title in (("missed", "没执行到的改动行"), ("partial", "只走到一部分的行"), ("noData", "没有数据的改动行")):
        lines += ["", "## " + title, ""]
        rows = [row for row in report["files"] if row[key]]
        for row in rows:
            lines += ["### %s" % row["path"], "", *("    %5d  %s%s" % (item["line"], item["text"], "    <- " + item["why"] if "why" in item else "")
                                                   for item in row[key]), ""]
        if not rows:
            lines.append("无" if report["files"] else "范围内没有要统计的改动行")
    lines += ["", "## 期间跑过的案例", ""]
    if report["cases"] is None:
        lines.append("查不到运行历史")
    else:
        lines += ["- %s：%s" % (case, "，".join("%s %d 次" % item for item in sorted(states.items())))
                  for case, states in sorted(report["cases"].items())] or ["没有记录"]
    lines += ["", "没写进运行历史的执行（例如单独开进程跑的）不在名单里。"]
    return "\n".join([*lines, "", "## 怎么看", "", *("- " + note for note in report["notes"]), ""])


def count_cases(rows):
    """[(案例编号, 状态)] 变成 {案例编号: {状态: 次数}}。"""
    cases = {}
    for case, status in rows:
        cases.setdefault(case, Counter())[status] += 1
    return {case: dict(states) for case, states in cases.items()}


def write(path, text):
    part = path.with_name(path.name + ".part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)


def main(measure, argv=None, parser=None):
    """measure(起, 止, args) 返回 (Measurement, 报告目录)。返回退出码：0 出了报告，3 数据不能用。"""
    parser = parser or argparse.ArgumentParser(description="列出改了但没有被执行到的代码行")
    parser.add_argument("--range", required=True, metavar="起..止", help="提交范围，终点必须是被测的那个提交")
    args = parser.parse_args(argv)
    start, dots, end = args.range.partition("..")
    if not (start and dots and end) or end.startswith("."):
        parser.error("--range 要写成 起..止")
    try:
        found, folder = measure(start, end, args)
        report = build(found)
    except Unusable as error:
        print("没有生成报告：%s" % error, file=sys.stderr)
        return UNUSABLE
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    write(folder / "report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    write(folder / "report.md", markdown(report))
    print("改动行：" + "，".join("%s %d" % (label, report["summary"][key]) for key, label in KINDS)
          + "；只走到一部分 %d" % report["summary"]["partial"])
    for gap in report["gaps"]:
        print("没有数据：" + gap)
    print("报告：%s" % (folder / "report.md"))
    return DONE
