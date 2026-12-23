"""下单、付款、对账：一条流程一个文件，放进本目录就会出现在流程页。"""

from flow_kit import Amount, Card, Choice, Flow, Review, Step

from ..orders import SHOPS


STATES = {"PAID": ("已付款", "good"), "CREATED": ("待付款", "warn")}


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


def review(ctx):
    """跑完给人复核的信息。失败或取消时也会调用，这时可能还没有订单。"""
    look, expected = "金额和付款方式与填写的一致，订单已付款", "订单 已付款 1 笔"
    if getattr(ctx, "order", None) is None:
        return Review(look, expected, "没有订单")
    order = ctx.service.orders[ctx.order["orderNo"]]
    state, tone = STATES[order["status"]]
    rows = [("店铺", SHOPS[ctx.subject]["name"]), ("金额", order["amount"]),
            ("付款方式", {"cash": "现金", "card": "刷卡"}.get(order.get("channel")))]
    checks = [("金额等于填写的 " + ctx.params["amount"], order["amount"] == ctx.params["amount"])]
    return Review(look, expected, "订单 %s 1 笔" % state,
                  [Card("订单", rows, number=order["orderNo"], state=state, tone=tone, checks=checks)])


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
        review=review,
    )
]
