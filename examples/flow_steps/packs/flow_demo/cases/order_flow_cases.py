"""一笔虚构订单的完整流程：下单、付款、对账。服务在内存里，不联网、不连库。"""

import json
import uuid
from datetime import datetime

from execution_jobs import JobCancelled, JobTimedOut, cooperative_sleep
from flow_steps import recorder
from project_paths import artifact_path

PLAN = ["创建订单", "支付订单", "核对订单与账本"]
SUITES = [{"id": "order-flow", "name": "订单流程", "parent": "流程"}]
CATALOG = [
    {"id": "FLOW-R01", "suite": "order-flow", "mode": "safe", "desc": "读一笔已完成的订单并核对账本",
     "expected": "两步都通过", "flow": True, "plan": ["查询订单", "核对订单与账本"]},
    {"id": "FLOW-W01", "suite": "order-flow", "mode": "live", "desc": "下单、付款、对账，每次生成新订单",
     "expected": "三步都通过", "flow": True, "plan": PLAN},
    {"id": "FLOW-W02", "suite": "order-flow", "mode": "live", "desc": "付款一直没有回应，用来试取消和超时",
     "expected": "停在第二步，标为未完成", "flow": True, "plan": PLAN},
]
CAT = {case["id"]: case for case in CATALOG}


class OrderService:
    """虚构的订单服务，把每次请求和响应写进这次运行的报文目录。"""

    def __init__(self, directory, attribution):
        self.directory, self.attribution = directory, attribution
        self.orders, self.sequence = {"DEMO-1": {"orderNo": "DEMO-1", "amount": "12.50", "status": "PAID"}}, 0

    def call(self, method, path, request=None, answer=None):
        self.sequence += 1
        row = {"sequence": self.sequence, "step": self.attribution(), "method": method, "path": path,
               "request": request, "startedAt": datetime.now().isoformat(timespec="seconds")}
        if answer is not None:
            row.update(httpStatus=200, response=answer)
        if self.directory is not None:
            with (self.directory / "http.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        return answer

    def create(self):
        order = {"orderNo": "DEMO-" + uuid.uuid4().hex[:8], "amount": "12.50", "status": "CREATED"}
        self.orders[order["orderNo"]] = order
        return self.call("POST", "/orders", {"amount": "12.50", "appSecret": "never-shown"}, dict(order))

    def pay(self, number, respond):
        if not respond:
            self.call("POST", f"/orders/{number}/pay", {"channel": "demo"})
            cooperative_sleep(3600)
        self.orders[number]["status"] = "PAID"
        return self.call("POST", f"/orders/{number}/pay", {"channel": "demo"}, dict(self.orders[number]))

    def query(self, number):
        return self.call("GET", f"/orders/{number}", None, dict(self.orders[number]))


def _run(case, steps, service):
    number = "DEMO-1"
    if case["mode"] == "live":
        with steps.step("创建订单"):
            number = service.create()["orderNo"]
        with steps.step("支付订单"):
            service.pay(number, respond=case["id"] != "FLOW-W02")
    else:
        with steps.step("查询订单"):
            service.query(number)
    with steps.step("核对订单与账本"):
        order = service.query(number)
        assert order["status"] == "PAID", "订单状态不是 PAID"


def exec_case(case_id):
    case = CAT[case_id]
    reference = "runs/" + uuid.uuid4().hex
    directory = artifact_path(reference)
    if directory is not None:
        directory.mkdir(parents=True)
    rows = []
    steps = recorder.StepRecorder(lambda error: isinstance(error, (JobCancelled, JobTimedOut)))

    def result():
        statuses = {row["status"] for row in rows}
        status = "failed" if "failed" in statuses else "incomplete" if "incomplete" in statuses else "passed"
        value = {"id": case_id, "ok": {"passed": True, "failed": False}.get(status), "status": status,
                 "subs": recorder.subs(rows, "符合预期")}
        return {**value, "evidenceRef": reference} if directory is not None else value

    try:
        with steps.section(rows, "订单流程", case["plan"]):
            _run(case, steps, OrderService(directory, steps.attribution))
    except (JobCancelled, JobTimedOut) as error:
        error.partial_result = result()  # 平台据此把已走完的步骤写进历史
        raise
    except Exception:
        pass  # 失败原因已记在对应步骤里
    return result()
