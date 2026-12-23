"""流程页的全部登记：店铺、要准备的数据、流程和测试环境。"""

import time
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace

from flow_kit import Adopted, DataItem, Missing, Ready, Registry, Subjects, discover

from .orders import SHOPS, OrderService

# 当前案例选中的对象和参数，由目录扩展的 case_context 写入；不是从流程页执行时为 None。
FLOW_OPTIONS = ContextVar("flow_demo_options", default=None)


def check_goods(shop):
    goods = SHOPS[shop]["goods"]
    return Ready("在售：" + goods) if goods else Missing("没有在售商品")


def prepare_goods(shop):
    SHOPS[shop]["goods"] = "笔记本"
    return "已上架笔记本"


def check_stock(shop):
    stock = SHOPS[shop]["stock"]
    return Ready("库存 %d 件" % stock) if stock > 0 else Missing("没有库存")


def prepare_stock(shop):
    SHOPS[shop]["stock"] = 5
    return "已补到 5 件"


@contextmanager
def open_context(shop, params, recorder):
    service = OrderService(recorder.attribution)
    yield SimpleNamespace(subject=shop, params=params, service=service, evidence_ref=service.evidence_ref)


class PretendEnvironment:
    """只演示环境卡片：不启动任何进程，点启动或停止后过两秒变成目标状态。"""

    def __init__(self):
        self.moving, self.settled, self.since = "stopping", "stopped", 0.0

    def _switch(self, moving, settled):
        self.moving, self.settled, self.since = moving, settled, time.monotonic()

    def start(self):
        self._switch("starting", "running")

    def stop(self):
        self._switch("stopping", "stopped")

    def status(self):
        busy = self.since and time.monotonic() - self.since < 2
        state = self.moving if busy else self.settled
        return {"name": "示例环境", "state": state, "detail": "只演示启停，流程不依赖它",
                "canStart": state == "stopped", "canStop": state == "running", "log": ["正在切换状态"] if busy else []}

    def capabilities(self):
        return {}


REGISTRY = Registry(
    flows=[
        *discover("packs.flow_demo.flows"),
        Adopted("FLOW-R01", group="已有案例", steps=["查询订单", "核对订单与账本"]),
        Adopted("FLOW-W01", group="已有案例", steps=["创建订单", "支付订单", "核对订单与账本"]),
    ],
    data=[
        DataItem("goods", "在售商品", check_goods, prepare_goods),
        DataItem("stock", "商品库存", check_stock, prepare_stock, needs=["goods"], help="每下一单用掉一件"),
    ],
    subjects=Subjects("店铺", lambda: [{"id": key, "name": shop["name"]} for key, shop in SHOPS.items()], lambda: "S1"),
    environment=PretendEnvironment(),
    open_context=open_context,
    prepare_locks=lambda shop: ["flow_demo:shop:" + shop],
)
