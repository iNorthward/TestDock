#!/usr/bin/env python3
"""盘点 OAS 的契约声明、候选关联与案例 covers。只读取所选 Pack 的本地快照。"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict

import candidate_rules as rules
import gen_d_series_candidates as gen_d
import gen_e_series_candidates as gen_e
import gen_f_series_candidates as gen_f
import gen_live_series_candidates as gen_live
import gen_r_series_candidates as gen_r
from candidate_inputs import case_covers, iter_openapi_operations, load_openapi_snapshot
from openapi_contract import operation_elements, path_matches_prefix

STATUSES = ("candidate", "gap", "waived", "uncovered")


def _waiver_reasons(waivers, declarations):
    reasons = defaultdict(list)
    unmatched = []
    for waiver in waivers:
        pattern = rules.waiver_pattern(waiver["element"])
        matches = [eid for eid in declarations if eid == waiver["element"] or pattern.fullmatch(eid)]
        if not matches:
            unmatched.append(waiver["element"])
        for eid in matches:
            reasons[eid].append(waiver["reason"])
    if unmatched:
        raise ValueError(f"candidate_profile.element_waivers 未匹配任何契约要素: {unmatched}")
    return reasons


def plan_operations(document, prefix="", *, coverage=None, covered_only=False, schema_tables=None):
    """生成一次候选供盘点和评分共用。豁免针对整份快照校验，范围筛选只影响输出。"""
    rules.use_contract_source(document)
    profile = rules.active_profile()
    coverage = coverage or {}
    tables = gen_d.load_schema_tables() if schema_tables is None else schema_tables
    ops = list(iter_openapi_operations(document))
    reads = gen_live.read_index(ops)
    declarations = {
        f"{m} {p}": operation_elements(f"{m} {p}", spec)
        for m, p, spec in ops
        if profile.element_waivers or path_matches_prefix(p, prefix)
    }
    waivers = _waiver_reasons(profile.element_waivers, set().union(*declarations.values()))
    if prefix and not any(path_matches_prefix(path, prefix) for _, path, _ in ops):
        raise ValueError(f"没有接口路径匹配前缀 {prefix}")
    for method, path, spec in ops:
        ep = f"{method} {path}"
        cov = coverage.get(ep, {})
        if not path_matches_prefix(path, prefix) or (covered_only and not cov.get("covered")):
            continue
        results = (
            gen_r.derive_for_op(method, path, spec, cov),
            gen_f.derive_for_op(method, path, spec, cov),
            gen_e.derive_for_op(method, path, spec, cov),
            gen_d.derive_for_op(method, path, spec, cov, tables),
            gen_live.derive_for_op(method, path, spec, cov, reads),
        )
        yield ep, declarations[ep], waivers, [result for result in results if result]


def inventory_for_op(endpoint, declarations, waivers, candidates, covers):
    claims, gaps, notes = defaultdict(set), defaultdict(set), defaultdict(set)
    for candidate in candidates:
        key = candidate["key"]
        reasons = candidate.get("inputGaps", [])
        hint = candidate["tier"] == "hint" or candidate["kind"] == "wire_profile_gap"
        # Some candidates have independent prerequisites (e.g. an optional
        # read-back). Only explicitly related elements inherit those gaps.
        gap_elements = candidate.get("gapElements", candidate["elements"] if reasons or hint else ())
        for eid in gap_elements:
            gaps[eid].add(key)
            notes[eid].update(
                candidate.get("elementGapReasons", {}).get(eid)
                or reasons
                or [candidate.get("expect") or candidate["desc"]]
            )
        for eid in candidate["elements"]:
            if eid not in gap_elements and not hint:
                claims[eid].add(key)
    counts = empty_counts()
    elements = []
    for eid in sorted(declarations):
        keys, gap_keys = claims[eid], gaps[eid]
        status = "candidate" if keys else "gap" if gap_keys else "waived" if eid in waivers else "uncovered"
        implemented = sorted((keys | gap_keys) & covers)
        counts[status] += 1
        counts["implemented"] += bool(implemented)
        elements.append(
            {
                "id": eid,
                "status": status,
                "candidateKeys": sorted(keys),
                "gapKeys": sorted(gap_keys),
                "gapReasons": sorted(notes[eid]),
                "waiverReasons": waivers.get(eid, []),
                "implemented": bool(implemented),
                "coveredKeys": implemented,
            }
        )
    counts["total"] = len(elements)
    input_gaps = sorted({note for c in candidates for note in c.get("inputGaps", [])})
    return {"endpoint": endpoint, "counts": counts, "elements": elements, "inputGaps": input_gaps}


def empty_counts():
    return dict.fromkeys(("total", *STATUSES, "implemented"), 0)


def totals(rows):
    return {key: sum(row["counts"][key] for row in rows) for key in empty_counts()}


def build_inventory(plans, covers):
    operations = [
        inventory_for_op(ep, ids, waivers, [c for result in results for c in result["candidates"]], covers)
        for ep, ids, waivers, results in plans
    ]
    return {"operations": operations, "totals": totals(operations)}


def display_counts(counts):
    return (
        "总数 {total}，有候选 {candidate}，缺口 {gap}，豁免 {waived}，未覆盖 {uncovered}，已落地 {implemented}".format(
            **counts
        )
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--fail-on-uncovered", action="store_true")
    args = parser.parse_args(argv)
    try:
        plans = plan_operations(load_openapi_snapshot(gen_e.LOCAL_OAS), args.prefix)
        report = build_inventory(plans, {key for _, keys in case_covers() for key in keys})
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for op in report["operations"]:
            print(op["endpoint"], display_counts(op["counts"]))
            for note in op["inputGaps"]:
                print(f"  输入缺口 {note}")
            for item in op["elements"]:
                details = [*item["candidateKeys"], *item["gapKeys"], *item["gapReasons"], *item["waiverReasons"]]
                landing = "已落地" if item["implemented"] else "未落地"
                print(f"  [{item['status']}] {item['id']} ({landing})", " / ".join(details))
        print("总计", display_counts(report["totals"]))
    return int(args.fail_on_uncovered and report["totals"]["uncovered"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
