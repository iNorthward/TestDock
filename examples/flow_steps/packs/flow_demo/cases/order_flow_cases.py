"""一笔虚构订单的完整流程：直接写成案例的，和在 flows/ 里登记的，都从这里进目录。"""

from execution_jobs import JobCancelled, JobTimedOut
from flow_kit import stepping
from flow_steps import recorder
from packs.flow_demo.flow_registry import FLOW_OPTIONS, REGISTRY
from packs.flow_demo.orders import OrderService

PLAN = ["创建订单", "支付订单", "核对订单与账本"]
SUITES = [{"id": "order-flow", "name": "订单流程", "parent": "流程"}]
RUNNER_API = {None: "POST /orders"}  # 一条流程走多个接口，这里写主接口
CATALOG = [
    {"id": "FLOW-R01", "suite": "order-flow", "group": "已有案例", "mode": "safe", "desc": "读一笔已完成的订单并核对账本",
     "expected": "两步都通过", "flow": True, "plan": ["查询订单", "核对订单与账本"]},
    {"id": "FLOW-W01", "suite": "order-flow", "group": "已有案例", "mode": "live", "desc": "下单、付款、对账，每次生成新订单",
     "expected": "三步都通过", "flow": True, "plan": PLAN},
    {"id": "FLOW-W02", "suite": "order-flow", "group": "已有案例", "mode": "live", "desc": "付款一直没有回应，用来试取消和超时",
     "expected": "停在第二步，标为未完成", "flow": True, "plan": PLAN},
    *REGISTRY.catalog("order-flow"),
]
CAT = {case["id"]: case for case in CATALOG}


def _run(case, steps, service):
    number = "DEMO-1"
    if case["mode"] == "live":
        with steps.step("创建订单"):
            number = service.create((FLOW_OPTIONS.get() or {}).get("subject", "S1"))["orderNo"]
        with steps.step("支付订单"):
            service.pay(number, respond=case["id"] != "FLOW-W02")
    else:
        with steps.step("查询订单"):
            service.query(number)
    with steps.step("核对订单与账本"):
        order = service.query(number)
        assert order["status"] == "PAID", "订单状态不是 PAID"


def exec_case(case_id):
    if "plan" not in CAT[case_id]:  # 在 flows/ 里登记的流程
        return REGISTRY.run(case_id, FLOW_OPTIONS.get())
    case, rows = CAT[case_id], []
    steps = recorder.StepRecorder(
        lambda error: isinstance(error, (JobCancelled, JobTimedOut)), watch=stepping.current()
    )
    service = OrderService(steps.attribution)

    def result():
        statuses = {row["status"] for row in rows}
        status = "failed" if "failed" in statuses else "incomplete" if "incomplete" in statuses else "passed"
        value = {"id": case_id, "ok": {"passed": True, "failed": False}.get(status), "status": status,
                 "subs": recorder.subs(rows, "符合预期")}
        return {**value, "evidenceRef": service.evidence_ref} if service.evidence_ref else value

    try:
        with steps.section(rows, "订单流程", case["plan"]):
            _run(case, steps, service)
    except (JobCancelled, JobTimedOut) as error:
        error.partial_result = result()  # 平台据此把已走完的步骤写进历史
        raise
    except Exception:
        pass  # 失败原因已记在对应步骤里
    return result()
