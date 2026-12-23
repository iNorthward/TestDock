"""运行记录和复核信息：把历史里的一次执行整理成给人看的样子。结论在每次打开时现算，不改历史。

宿主按时间倒序给出历史行（routes.Host.history），每行是：
id 执行编号、at 时间、caseId、caseName、status、executionStatus、durationMs、subs、caseResultId、hasEvidence、
flow 执行时选的 {"subject", "params"}（没有选过为 None）、review 执行时留下的复核信息（没有为 None）。
"""
_RESULTS = {"passed": "通过", "failed": "失败", "incomplete": "未完成", "skipped": "跳过"}
_STOPS = {"cancelled": "已取消", "timed_out": "执行超时", "interrupted": "执行中断"}
_BRIEF = ("id", "caseId", "name", "at", "durationMs", "subject", "status", "tone", "headline", "actual")


def listing(registry, rows):
    names = _subject_names(registry)
    views = (_view(registry, names, row) for row in rows if row["caseId"] in registry.flows)
    return {"items": [{key: view[key] for key in _BRIEF} for view in views]}


def detail(registry, row):
    return _view(registry, _subject_names(registry), row)


def _subject_names(registry):
    try:
        return {row["id"]: row["name"] for row in registry.subjects.rows()}
    except Exception:  # 对象名单暂时读不到，不影响看记录
        return {}


def _view(registry, names, row):
    flow, options, review = registry.flows[row["caseId"]], row["flow"] or {}, row["review"] or {}
    subject = options.get("subject") or ""
    case = {"id": row["caseId"], "ok": {"passed": True, "failed": False}.get(row["status"]),
            **{key: row[key] for key in ("status", "subs", "durationMs", "caseResultId", "hasEvidence")}}
    return {"id": row["id"], "caseId": row["caseId"], "name": flow.name or row["caseName"] or row["caseId"], "at": row["at"],
            "durationMs": row["durationMs"], "status": row["status"], "subjectLabel": registry.subjects.label,
            "subject": names.get(subject, subject), "params": _params(flow, options.get("params") or {}),
            "look": review.get("look", ""), "expected": review.get("expected", ""), "actual": review.get("actual", ""),
            "cards": review.get("cards", []), "case": case, **_verdict(row, review)}


def _params(flow, values):
    """填写的参数，按登记的名称和选项文字显示；流程改过以后，认不出的原样显示。"""
    known, shown = {param.key: param.view() for param in flow.params}, []
    for key, value in values.items():
        param = known.get(key, {})
        text = next((option["label"] for option in param.get("options") or () if option["value"] == value), value)
        shown.append({"label": param.get("label", key), "value": str(text)})
    return shown


def _verdict(row, review):
    """结果通过，但留下的东西和预期不一致时，也要提醒人复核。"""
    status, problems = row["status"], []
    if status != "passed":
        problems.append(_stopped_at(row["subs"]))
    elif review.get("error"):
        problems.append("复核信息没有提取成功：" + review["error"])
    elif review.get("expected") and review["expected"] != review["actual"]:
        problems.append("和预期不一致：应为%s，实际%s" % (review["expected"], review["actual"] or "没有记录"))
    for card in review.get("cards", ()):
        name = " ".join(part for part in (card["title"], card["number"]) if part)
        problems += ["没有满足“%s：%s”" % (name, check["text"]) for check in card["checks"] if check["ok"] is not True]
    if status == "passed":
        text = "通过，但有 %d 处请你复核" % len(problems) if problems else "通过，和预期一致" if review else "全部步骤通过"
        return {"problems": problems, "headline": text, "tone": "warn" if problems else "good"}
    word = _RESULTS.get(status, status) if status == "failed" else _STOPS.get(row["executionStatus"]) or _RESULTS.get(status, status)
    return {"problems": problems, "headline": word, "tone": "bad" if status == "failed" else "warn"}


def _stopped_at(steps):
    """停在哪一步、为什么。"""
    for wanted in ("failed", "incomplete"):
        for step in steps:
            if step.get("status") == wanted and step.get("executed") is not False:
                return "停在“%s”：%s" % (step.get("label") or "未命名步骤", step.get("detail") or "没有记录原因")
    step = next((step for step in steps if step.get("status") != "passed"), None)
    if step is None:
        return "没有记录停在哪一步"
    if any(one.get("executed") is not False for one in steps):
        return "停在“%s”之前，这一步没有执行" % (step.get("label") or "未命名步骤")
    return "没有执行：%s" % (step.get("detail") or "没有记录原因")
