"""跑前检查：报价服务能用才跑冒烟；说不清是哪个提交只提示。"""

import catalog
from packs.flow_demo.quotes import send
from packs.flow_demo.trust import source_version
from trust_kit.preflight import Check, Plan, met, unknown, unmet
from trust_kit.table_cases import NoReply


def service():
    try:
        reply = send("GET", "/goods", "clerk", {})
    except NoReply as error:
        return unmet(str(error), "把 PLATFORM_DEMO_SOURCE 指到放着 quote.py 的目录")
    return met("有 %d 种商品" % len(reply.data))


def version():
    found = source_version.current()
    return met(found[0][:10]) if found else unknown("说不清是哪个提交", "提交改动后再跑，结果才能当验收证据")


def plan(allow_live=False):
    return Plan([Check("报价服务", service), Check("被测版本", version, required=False)], ["FLOW-R02", "FLOW-R03"])


def run_case(case_id):
    return catalog.exec_case(case_id)
