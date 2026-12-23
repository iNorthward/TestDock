"""报价服务的案例：一条直接写断言，一条用参数表。"""

from packs.flow_demo.quotes import send
from trust_kit import table_cases as table

SUITES = [{"id": "quote", "name": "报价", "parent": "流程"}]
CATALOG = [
    {"id": "FLOW-R02", "suite": "quote", "group": "报价", "mode": "safe", "api": "GET /quote", "desc": "两杯拿铁的总价",
     "expected": "总价等于单价乘数量"},
    {"id": "FLOW-R03", "suite": "quote", "group": "报价", "mode": "safe", "api": "GET /goods", "desc": "用参数表检查查询、参数错误和未登录",
     "expected": "每一行都符合预期"},
]
CAT = {case["id"]: case for case in CATALOG}

GOODS = table.Row("GET", "/goods", table.QUERY, identity="clerk",
                  expect=table.Expect(200, 200, data=table.Rows({"id": str, "name": str, "price": int}, least=1)))
QUOTE = {"id": table.Pick(GOODS, "id"), "count": "2"}  # 商品编号取自上一行返回的第一条
ROWS = [
    GOODS,
    table.Row("GET", "/quote", table.DETAIL, identity="clerk", params=QUOTE,
              expect=table.Expect(200, 200, data={"id": table.Sent("id"), "price": 3, "total": 6})),  # 铅笔单价 3
    table.Row("GET", "/quote", table.ABSENT, identity="clerk", params={"id": "none", "count": "2"},
              expect=table.Expect(200, 200, data=None)),
    table.Row("GET", "/quote", table.INVALID, identity="clerk", params={"id": "G1", "count": "x"},
              expect=table.Expect(400, 400, "数量必须是整数")),
    table.Row("GET", "/quote", table.ANONYMOUS, params={"id": "G1", "count": "2"},
              expect=table.Expect(401, 401, "请先登录")),
]


def _total():
    label = "总价等于单价乘数量"
    try:
        reply = send("GET", "/quote", "clerk", {"id": "G2", "count": "2"})
        assert (reply.status, reply.code) == (200, 200), "实际 HTTP %s、业务码 %s，预期都是 200" % (reply.status, reply.code)
        actual = reply.data["total"]
        assert actual == 36, "实际 %s，预期 36" % actual
    except table.NoReply as error:
        return [{"label": label, "ok": None, "status": "incomplete", "detail": str(error)}]
    except AssertionError as error:
        return [{"label": label, "ok": False, "status": "failed", "detail": "AssertionError: %s" % error}]
    return [{"label": label, "ok": True, "status": "passed", "detail": "总价 36"}]


def _table():
    ok = {table.PASSED: True, table.FAILED: False}
    return [{"label": result.row.label, "ok": ok.get(result.status), "status": result.status, "detail": result.detail}
            for result in table.run(ROWS, send)]


def exec_case(case_id):
    subs = _total() if case_id == "FLOW-R02" else _table()
    statuses = {sub["status"] for sub in subs}
    status = "failed" if "failed" in statuses else "incomplete" if "incomplete" in statuses else "passed"
    return {"id": case_id, "ok": {"passed": True, "failed": False}.get(status), "status": status, "subs": subs}
