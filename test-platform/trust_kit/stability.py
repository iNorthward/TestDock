"""不稳定案例统计：只比较同一源项目提交、同一份代码下的结果。

换了版本以后先败后过是修好了，不是不稳定；所以缺提交号或代码指纹的记录不参与，只数出来。
"""


def analyse(records, min_samples=2):
    """records 按从新到旧排列，每条是 {"case_id", "status", "sourceCommit", "codeFingerprint"}。

    只看 passed / failed。一个案例在多个版本下都不稳定时，列出最近的那个版本。
    返回 {"cases": [...], "compared": 参与统计的记录数, "excluded": 因缺字段没有参与的记录数}。
    """
    groups, excluded = {}, 0
    for record in records:
        if record["status"] not in ("passed", "failed"):
            continue
        version = record.get("sourceCommit"), record.get("codeFingerprint")
        if not all(version):
            excluded += 1
            continue
        group = groups.setdefault((record["case_id"], *version), {"samples": 0, "passed": 0})
        group["samples"] += 1
        group["passed"] += record["status"] == "passed"
    found = {}
    for (case_id, commit, fingerprint), group in groups.items():
        if group["samples"] >= min_samples and 0 < group["passed"] < group["samples"]:
            found.setdefault(case_id, {"case_id": case_id, **group,
                                       "pass_rate": round(group["passed"] / group["samples"], 3),
                                       "sourceCommit": commit, "codeFingerprint": fingerprint})
    return {"cases": sorted(found.values(), key=lambda row: row["pass_rate"]),
            "compared": sum(group["samples"] for group in groups.values()), "excluded": excluded}
