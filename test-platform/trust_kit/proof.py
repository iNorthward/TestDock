"""改错验证：证明断言能抓到错。同一批案例在没改的代码上必须通过，在改坏的（或修复前的）代码上必须失败。

项目给一个 host，提供：
  workspace                 放源码副本的目录，由本模块建立和删除其中的内容
  interface_errors          接口报错的异常类名：能对上预期才算断言，没写预期要人工核对
  system_errors             系统错误的编号或名称，出现在失败内容里时同样处理
  case_code()               案例代码的版本：{"commit": 提交号, "changed": [未提交的文件]}
  export(commit, folder)    把某个提交的源码导出到 folder
  start(folder, version)    用这份源码启动环境，返回为它额外准备了什么（文字列表）；起不来就抛异常
  run(case_id)              执行一个案例，返回带 status、subs 的结果字典
  stop()                    停掉 start 启动的环境；没有启动过也能调用，停不掉就抛异常

只有 detected 说明断言有效。案例失败但和预期对不上是 mismatch；没写预期、失败的又是接口或系统报错是 unconfirmed，要人看；
案例仍然通过是 missed；编译失败、没跑完、准备或收尾没过是 invalid。结果里 kind 为 setup 的行是准备和收尾，不能作为发现的依据。
"""
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

DETECTED, MISSED, INVALID, MISMATCH, UNCONFIRMED = "detected", "missed", "invalid", "mismatch", "unconfirmed"
LABELS = {DETECTED: "已发现", MISSED: "没发现", INVALID: "无效", MISMATCH: "失败了，但原因不符", UNCONFIRMED: "失败了，要人工核对"}
# 2 是命令行参数或改错定义写错时用的退出码。同时有几种时按 WORST 的顺序取第一种，报告里都列。
EXIT_CODES = {DETECTED: 0, MISSED: 3, INVALID: 4, MISMATCH: 4, UNCONFIRMED: 4}
WORST = (MISSED, INVALID, MISMATCH, UNCONFIRMED)
INTERRUPTED_CODE, INTERRUPTED = 130, "被中断"
NOT_RUN = "没有跑到"


class DefinitionError(ValueError):
    """改错定义写错，或者在源码里对不上。"""


class CleanupFailed(RuntimeError):
    """环境没有停掉，不能再往下跑。"""


# ---- 改错定义 ----
@dataclass(frozen=True)
class Mutation:
    id: str
    effect: str  # 改错以后会出什么事，用业务语言写
    file: str
    old: str
    new: str
    cases: tuple
    expect: dict  # {案例: {"step": 预期失败的子断言, "text": 失败内容里应出现的文字}}


TEXTS = ("id", "effect", "file", "old", "new")
FIELDS = (*TEXTS, "cases", "expect")


def load_mutations(folder):
    """{编号: Mutation}。一个文件一处改错，文件名就是编号。"""
    found = {}
    for path in sorted(Path(folder).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as error:
            raise DefinitionError("%s 不是有效的 JSON：%s" % (path.name, error)) from None
        if not isinstance(data, dict) or set(data) != set(FIELDS):
            raise DefinitionError("%s 必须正好有这些字段：%s" % (path.name, "、".join(FIELDS)))
        cases = data["cases"]
        if not all(isinstance(data[key], str) and (data[key].strip() or key == "new") for key in TEXTS) \
                or not isinstance(cases, list) or not cases or not all(isinstance(case, str) and case for case in cases):
            raise DefinitionError("%s 的字段须是非空文字（new 可以为空），cases 至少写一个案例编号" % path.name)
        expect = data["expect"]
        if not isinstance(expect, dict) or set(expect) != set(cases) or not all(
                isinstance(row, dict) and set(row) == {"step", "text"}
                and all(isinstance(value, str) and value.strip() for value in row.values()) for row in expect.values()):
            raise DefinitionError("%s 的 expect 要给每个案例写 step（预期失败的子断言）和 text（失败内容里应出现的文字）" % path.name)
        if data["id"] != path.stem:
            raise DefinitionError("%s 的编号必须和文件名一致" % path.name)
        if data["old"] == data["new"]:
            raise DefinitionError("%s 的改动前后一样" % path.name)
        found[data["id"]] = Mutation(**{**data, "cases": tuple(dict.fromkeys(cases))})
    return found


def changed_bytes(mutation, folder):
    """返回 (文件, 改过的内容)。原文必须正好出现一次。"""
    root = Path(folder).resolve()
    path = (root / mutation.file).resolve()
    if root not in path.parents or not path.is_file():
        raise DefinitionError("%s：源码里没有文件 %s" % (mutation.id, mutation.file))
    content, old = path.read_bytes(), mutation.old.encode("utf-8")
    count = content.count(old)
    if count != 1:
        raise DefinitionError("%s：原文在 %s 里出现了 %d 次，必须正好一次" % (mutation.id, mutation.file, count))
    return path, content.replace(old, mutation.new.encode("utf-8"))


def apply(mutation, folder):
    path, content = changed_bytes(mutation, folder)
    path.write_bytes(content)


# ---- 判定 ----
def explain(result, accepted):
    """案例没通过时，看是不是断言失败。返回 (失败的断言, 不能算断言失败的原因)。

    第一处没通过的地方决定结论：准备步骤没过、连接中断之后，后面的失败说明不了问题。
    """
    error = str(result.get("error") or "")
    if result.get("status") != "failed":
        return [], "案例未完成：" + _why(result)
    if error and not _asserted(error, accepted):
        return [], "案例中途出错，不是断言失败：" + error
    rows = [sub for sub in result.get("subs") or [] if isinstance(sub, dict)
            and sub.get("status") != "passed" and sub.get("executed") is not False]
    if not rows:
        return ([{"label": str(result.get("id", "")), "detail": error}], "") if error else ([], "案例失败，但没有写明是哪条断言")
    first = rows[0]
    if first.get("kind") == "setup":
        return [], "准备或收尾步骤没过：" + _line(first)
    if first.get("status") != "failed":
        return [], "先有一步未完成：" + _line(first)
    if not _asserted(str(first.get("detail") or ""), accepted):
        return [], "案例自己出错，不是断言失败：" + _line(first)
    return [{"label": str(sub.get("label", "")), "detail": str(sub.get("detail", ""))} for sub in rows
            if sub.get("status") == "failed" and sub.get("kind") != "setup" and _asserted(str(sub.get("detail") or ""), accepted)], ""


def _asserted(text, accepted):
    """“类名: 说明”形式的失败只认断言类，类名可以是小写或带模块名；没写类名的是执行方自己写的断言说明。"""
    name = _error_name(text)
    return name is None or name in accepted


def _error_name(text):
    found = re.match(r"([A-Za-z_][\w.]*):(?:\s|$)", text, re.ASCII)
    return found and found[1].rpartition(".")[2]


def _reported_by_system(text, host):
    """接口或系统报错。它可能和要验证的改动无关。"""
    return _error_name(text) in getattr(host, "interface_errors", ()) or any(
        re.search(r"(?<![0-9A-Za-z_])%s(?![0-9A-Za-z_])" % re.escape(code), text) for code in getattr(host, "system_errors", ()))


def _line(sub):
    return "%s：%s" % (sub.get("label", ""), sub.get("detail", ""))


def _why(result):
    if result.get("error"):
        return str(result["error"])
    return next((_line(sub) for sub in result.get("subs") or [] if isinstance(sub, dict) and sub.get("status") != "passed"),
                "没有写明原因")


def judge(baseline, result, host, expect=None):
    """一个案例的结论。baseline 是没改的代码上的结果；两个结果都可能没有（没跑到）。expect 是 {"step", "text"}，step 为空时不限步骤。"""
    if baseline is None:
        return INVALID, "没改的代码上" + NOT_RUN, []
    if baseline.get("status") != "passed":
        return INVALID, "没改的代码上就没通过：" + _why(baseline), []
    if result is None:
        return INVALID, NOT_RUN, []
    if result.get("status") == "passed":
        return MISSED, "案例仍然通过", []
    assertions, trouble = explain(result, {"AssertionError", *getattr(host, "interface_errors", ())})
    if trouble:
        return INVALID, trouble, []
    if expect:
        if any(expect["text"] in row["detail"] and expect["step"] in (None, row["label"]) for row in assertions):
            return DETECTED, "", assertions
        return MISMATCH, "预期%s失败，内容里有“%s”" % ("“%s”" % expect["step"] if expect["step"] else "", expect["text"]), assertions
    if _reported_by_system(assertions[0]["detail"], host):
        return UNCONFIRMED, "没有写预期，失败的是接口或系统报错，说明不了是不是这处代码引起的", assertions
    return DETECTED, "", assertions


# ---- 执行 ----
def before_fix(commit, cases, texts=None):
    """texts 是 {案例: 失败内容里应出现的文字}，可以不写。"""
    expect = {case: {"step": None, "text": text} for case, text in (texts or {}).items()}
    return {"kind": "before", "id": commit, "commit": commit, "mutation": None, "cases": list(cases), "expect": expect}


def broken(commit, mutation):
    return {"kind": "mutation", "id": mutation.id, "commit": commit, "mutation": mutation, "cases": list(mutation.cases),
            "expect": mutation.expect}


def run(host, commit, trials, say=print):
    """没改的代码只跑一次，供所有验证共用；它没过的案例不再往下跑。返回报告，不抛出中断。"""
    if not trials:
        raise DefinitionError("没有要验证的内容")
    _check(host, commit, [trial["mutation"] for trial in trials if trial["mutation"]])
    started, code = time.time(), host.case_code()
    baseline, sessions, stopped = _blank(commit), [_blank(trial["commit"]) for trial in trials], ""
    try:
        cases = list(dict.fromkeys(case for trial in trials for case in trial["cases"]))
        say("没改的代码 %s：%s" % (commit[:10], "、".join(cases)))
        _session(host, baseline, None, commit, cases)
        for trial, session in zip(trials, sessions):
            ready = [case for case in trial["cases"] if baseline["cases"].get(case, {}).get("status") == "passed"]
            if not ready:
                continue
            mutation = trial["mutation"]
            say("%s：%s" % ("改错 " + mutation.id if mutation else "修复前 " + trial["commit"][:10], "、".join(ready)))
            _session(host, session, mutation, trial["commit"] + ("+" + mutation.id if mutation else ""), ready)
    except KeyboardInterrupt:
        stopped = INTERRUPTED
    except CleanupFailed as error:
        stopped = str(error)
    return _report(host, commit, code, trials, baseline, sessions, started, stopped)


def _blank(commit):
    return {"commit": commit, "error": "", "notes": [], "seconds": 0, "cases": {}}


def _check(host, commit, mutations):
    """启动环境之前先核对全部改错，写错了马上报。"""
    if not mutations:
        return
    folder = _fresh(host)
    try:
        host.export(commit, folder)
        for mutation in mutations:
            changed_bytes(mutation, folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _fresh(host):
    """每次用同一个目录，上次被强行结束留下的副本在这里清掉。"""
    folder = Path(host.workspace) / "source"
    if folder.exists():
        shutil.rmtree(folder)
    folder.parent.mkdir(parents=True, exist_ok=True)
    return folder


def _session(host, session, mutation, version, cases):
    """一份源码从导出到停止。无论怎么结束，都要停掉环境、删掉副本。"""
    started, folder = time.monotonic(), _fresh(host)
    try:
        host.export(session["commit"], folder)
        if mutation:
            apply(mutation, folder)
        session["notes"] = list(host.start(folder, version) or [])
        for case_id in cases:
            session["cases"][case_id] = _attempt(host, case_id)
    except Exception as error:
        session["error"] = "%s" % (error or type(error).__name__)
    finally:
        try:
            host.stop()
        except Exception as error:
            raise CleanupFailed("环境没有停掉，请手动处理：%s" % error) from error
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            session["seconds"] = round(time.monotonic() - started, 1)


def _attempt(host, case_id):
    started = time.monotonic()
    try:
        result = host.run(case_id)
        if not isinstance(result, dict):
            raise ValueError("没有返回结果")
    except Exception as error:
        result = {"status": "incomplete", "error": "%s: %s" % (type(error).__name__, error)}
    if result.get("status") not in ("passed", "failed") or result["status"] == "passed" and result.get("ok") is not True:
        result = {**result, "status": "incomplete"}
    return {**result, "id": case_id, "seconds": round(time.monotonic() - started, 1)}


# ---- 报告 ----
def _report(host, commit, code, trials, baseline, sessions, started, stopped):
    rows = []
    for trial, session in zip(trials, sessions):
        mutation, cases = trial["mutation"], []
        for case_id in trial["cases"]:
            before, after = baseline["cases"].get(case_id), session["cases"].get(case_id)
            verdict, reason, assertions = judge(before, after, host, trial["expect"].get(case_id))
            if after is None and session["error"]:
                reason = "这份代码没跑起来：" + session["error"]
            elif before is None and baseline["error"]:
                reason = "没改的代码没跑起来：" + baseline["error"]
            cases.append({"id": case_id, "verdict": verdict, "reason": reason, "expect": trial["expect"].get(case_id),
                          "assertions": assertions, "result": after})
        rows.append({"kind": trial["kind"], "id": trial["id"], "commit": trial["commit"],
                     "mutation": {key: getattr(mutation, key) for key in TEXTS} if mutation else None,
                     "notes": session["notes"], "seconds": session["seconds"], "cases": cases})
    verdicts = {case["verdict"] for row in rows for case in row["cases"]}
    status = next((verdict for verdict in WORST if verdict in verdicts), DETECTED)
    exit_code = EXIT_CODES[status]
    if stopped:
        exit_code = INTERRUPTED_CODE if stopped == INTERRUPTED else EXIT_CODES[INVALID]
    return {"status": status, "exitCode": exit_code, "stopped": stopped, "commit": commit, "caseCode": code,
            "startedAt": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)), "seconds": round(time.time() - started, 1),
            "baseline": baseline, "trials": rows}


def markdown(report):
    counts = {verdict: sum(case["verdict"] == verdict for row in report["trials"] for case in row["cases"]) for verdict in LABELS}
    lines = ["# 改错验证", "", "结论：" + "，".join("%s %d" % (LABELS[key], counts[key]) for key in LABELS)
             + ("。提前结束：" + report["stopped"] if report["stopped"] else ""), "",
             "%s 开始，共 %d 秒。只有“已发现”说明断言有效。" % (report["startedAt"], report["seconds"]), "", _code_line(report["caseCode"]), ""]
    base = report["baseline"]
    lines += ["## 没改的代码 `%s`" % base["commit"], ""]
    lines += ["没跑起来：%s" % _short(base["error"]), ""] if base["error"] else []
    for case_id, result in base["cases"].items():
        passed = result["status"] == "passed"
        lines.append("- `%s`：%s，%s 秒%s" % (case_id, "通过" if passed else "没通过", result["seconds"], "" if passed else "。" + _short(_why(result))))
    lines += ["- 环境准备：" + note for note in base["notes"]]
    for row in report["trials"]:
        change = row["mutation"]
        lines += ["", "## %s `%s`" % ("改错" if change else "修复前", row["id"]), ""]
        if change:
            lines += ["会出什么事：" + change["effect"], "", "`%s`" % change["file"], "", "```diff",
                      *("- " + line for line in change["old"].splitlines()), *("+ " + line for line in change["new"].splitlines()),
                      "```", ""]
        for case in row["cases"]:
            seconds = "，%s 秒" % case["result"]["seconds"] if case["result"] else ""
            lines.append("- `%s`：**%s**%s%s" % (case["id"], LABELS[case["verdict"]], seconds, "。" + _short(case["reason"]) if case["reason"] else ""))
            lines += ["  - 失败的断言：%s → `%s`" % (item["label"], _short(item["detail"]).replace("`", "'")) for item in case["assertions"]]
            if case["expect"] and case["verdict"] == DETECTED:
                lines.append("  - 和预期相符：内容里有“%s”" % case["expect"]["text"])
            if case["result"] and case["result"].get("evidence"):
                lines.append("  - 报文：`%s`" % case["result"]["evidence"])
        lines += ["- 环境准备：" + note for note in row["notes"]] + ["- 这份代码从编译到停止共 %s 秒" % row["seconds"]]
    return "\n".join(lines) + "\n"


def _code_line(code):
    text = "案例代码 `%s`" % code["commit"]
    return text + ("，另有 %d 个文件没有提交：%s" % (len(code["changed"]), _short("、".join(code["changed"]))) if code["changed"] else "，没有未提交的改动")


def _short(text, limit=600):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def save(report, folder):
    """写 report.json 和 report.md，返回后者的路径。"""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (("report.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"), ("report.md", markdown(report))):
        part = folder / (name + ".part")
        part.write_text(text, encoding="utf-8")
        os.replace(part, folder / name)
    return folder / "report.md"
