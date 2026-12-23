"""虚构的报价服务，充当“被测源码”：改错验证只改它的副本。只有一个入口 handle，不联网。"""

GOODS = [{"id": "G1", "name": "铅笔", "price": 3}, {"id": "G2", "name": "拿铁", "price": 18}]


def total(price, count):
    return price * count


def handle(method, path, user, params):
    """返回 (HTTP 状态, 响应体)。"""
    if not user:
        return 401, {"code": 401, "msg": "请先登录", "data": None}
    if (method, path) == ("GET", "/goods"):
        return 200, {"code": 200, "msg": "", "data": GOODS}
    if (method, path) == ("GET", "/quote"):
        if not str(params.get("count", "")).isdecimal():
            return 400, {"code": 400, "msg": "数量必须是整数", "data": None}
        goods = next((row for row in GOODS if row["id"] == params.get("id")), None)
        data = goods and {**goods, "total": total(goods["price"], int(params["count"]))}
        return 200, {"code": 200, "msg": "", "data": data}
    return 404, {"code": 404, "msg": "没有这个接口", "data": None}
