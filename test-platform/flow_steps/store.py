"""案例结果编号与报文目录的对应关系，以及重跑判断所需的历史读取。

只新增一张自己的表，不改历史表。连接由调用方传入，与运行历史共用同一个库文件。
"""

import json

from flow_steps.rerun import safe_evidence_ref, settles_nothing

_TABLE = """CREATE TABLE IF NOT EXISTS flow_step_evidence (
    case_result_id INTEGER PRIMARY KEY,
    evidence_ref TEXT NOT NULL
)"""
_COLUMNS = """SELECT cr.id, cr.case_id, cr.status, cr.ts, cr.subs_json, ev.evidence_ref, r.metadata_json
    FROM case_results cr JOIN runs r ON r.id = cr.run_id
    LEFT JOIN flow_step_evidence ev ON ev.case_result_id = cr.id WHERE """


class EvidenceStore:
    def __init__(self, connect, redact):
        self.connect, self.redact = connect, redact

    def save(self, saved):
        """saved 是 [(案例结果编号, 案例结果)]；没有报文目录或目录写法不安全的不记。"""
        rows = [(identifier, safe_evidence_ref(case.get("evidenceRef"))) for identifier, case in saved]
        rows = [row for row in rows if row[1] is not None]
        if rows:
            with self.connect() as conn:
                conn.execute(_TABLE)
                conn.executemany("INSERT OR REPLACE INTO flow_step_evidence VALUES (?,?)", rows)

    def with_evidence(self, identifiers):
        """给出的案例结果里，哪些留有报文目录。"""
        with self.connect() as conn:
            conn.execute(_TABLE)
            return {
                identifier
                for identifier in identifiers
                if conn.execute("SELECT 1 FROM flow_step_evidence WHERE case_result_id=?", (identifier,)).fetchone()
            }

    def case_result(self, case_result_id):
        """按主键读取一条案例结果；evidenceRef 只供服务端定位目录，不返回给页面。"""
        return self._first("cr.id=?", (case_result_id,))

    def latest_case_result(self, case_id, environment, target, options=None):
        """该案例在同一环境（名称与目标都相同）内最近一次走到业务步骤的结果。

        没执行过、或停在准备步骤的记录不算，否则会盖掉更早那次结果不明的执行。
        给出 options 时只看执行参数完全相同的记录。
        """

        def skip(row):
            return settles_nothing(row) or (
                options is not None and row["executionMetadata"].get("executionOptions") != options
            )

        return self._first(
            "cr.case_id=? AND json_extract(r.metadata_json, '$.environment')=? "
            "AND COALESCE(json_extract(r.metadata_json, '$.environmentTarget'), '')=? ORDER BY cr.id DESC",
            (case_id, environment, target),
            skip,
        )

    def _first(self, where, arguments, skip=lambda row: False):
        with self.connect() as conn:
            conn.execute(_TABLE)
            for row in conn.execute(_COLUMNS + where, arguments):
                result = {
                    "caseResultId": row["id"],
                    "caseId": row["case_id"],
                    "status": row["status"],
                    "ts": row["ts"],
                    "evidenceRef": row["evidence_ref"],
                    "subs": json.loads(row["subs_json"] or "[]"),
                    "executionMetadata": self.redact(json.loads(row["metadata_json"] or "{}")),
                }
                if not skip(result):
                    return result
        return None
