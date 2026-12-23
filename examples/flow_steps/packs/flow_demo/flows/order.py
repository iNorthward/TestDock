"""下单、付款、对账：一条流程一个文件，放进本目录就会出现在流程页。"""

from flow_kit import Amount, Choice, Flow, Step

from ..orders import SHOPS


def create(ctx):
    ctx.order = ctx.service.create(ctx.subject, ctx.params["amount"])
    SHOPS[ctx.subject]["stock"] -= 1
    return "订单 " + ctx.order["orderNo"]


def pay(ctx):
    ctx.service.pay(ctx.order["orderNo"], ctx.params["channel"])
    return "已付 " + ctx.params["amount"]


def reconcile(ctx):
    found = ctx.service.query(ctx.order["orderNo"])
    assert (found["status"], found["amount"]) == ("PAID", ctx.params["amount"]), "订单状态或金额不对"
    return "状态和金额一致"


FLOWS = [
    Flow(
        id="FLOW-F01",
        name="下单、付款、对账",
        group="订单",
        summary="在所选店铺买一件商品，付款后核对订单",
        needs=["stock"],
        params=[
            Amount("amount", "订单金额", "12.50", maximum="1000"),
            Choice("channel", "付款方式", [("cash", "现金"), ("card", "刷卡")], "cash"),
        ],
        steps=[Step("下单", create), Step("付款", pay), Step("对账", reconcile)],
    )
]
