"""虚构的订单服务和店铺数据，全部在内存里，不联网、不连库。"""

import json
import uuid
from datetime import datetime

from execution_jobs import cooperative_sleep
from flow_kit import stepping
from project_paths import artifact_path

SHOPS = {
    "S1": {"name": "晨光文具店", "goods": "铅笔", "stock": 5},
    "S2": {"name": "山脚咖啡店", "goods": "拿铁", "stock": 5},
    "S3": {"name": "街角书店", "goods": None, "stock": 0},
}


class OrderService:
    """把每次请求和响应写进这次运行的报文目录；attribution() 是当前步骤编号。"""

    def __init__(self, attribution):
        self.attribution, self.sequence = attribution, 0
        self.orders = {"DEMO-1": {"orderNo": "DEMO-1", "amount": "12.50", "status": "PAID"}}
        self.evidence_ref = "runs/" + uuid.uuid4().hex
        self.directory = artifact_path(self.evidence_ref)
        if self.directory is None:
            self.evidence_ref = None
            return
        self.directory.mkdir(parents=True)
        if stepping.current() is not None:
            stepping.current().evidence(self.evidence_ref)  # 执行途中就能看报文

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

    def create(self, shop="S1", amount="12.50"):
        order = {"orderNo": "DEMO-" + uuid.uuid4().hex[:8], "shop": shop, "amount": amount, "status": "CREATED"}
        self.orders[order["orderNo"]] = order
        return self.call("POST", "/orders", {"shop": shop, "amount": amount, "appSecret": "never-shown"}, dict(order))

    def pay(self, number, channel="cash", respond=True):
        if not respond:
            self.call("POST", f"/orders/{number}/pay", {"channel": channel})
            cooperative_sleep(3600)
        self.orders[number].update(status="PAID", channel=channel)
        return self.call("POST", f"/orders/{number}/pay", {"channel": channel}, dict(self.orders[number]))

    def query(self, number):
        return self.call("GET", f"/orders/{number}", None, dict(self.orders[number]))
