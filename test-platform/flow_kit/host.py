"""宿主在启动时交给本模块的执行能力；没有宿主时（例如单独跑测试）全部什么都不做。"""
from contextlib import nullcontext

signals = ()  # 取消、超时这类必须原样抛出的异常类型


def checkpoint():
    """收到取消或超时时抛出 signals 中的异常。"""


def lock(keys):
    """占用资源的上下文管理器；被别人占用时抛异常。"""
    return nullcontext()


def configure(**abilities):
    unknown = set(abilities) - {"signals", "checkpoint", "lock"}
    if unknown:
        raise TypeError("不认识的宿主能力：" + "、".join(sorted(unknown)))
    globals().update(abilities)


def is_signal(error):
    return isinstance(error, tuple(signals)) or not isinstance(error, Exception)


def is_incomplete(error):
    """平台约定：异常带 case_status="incomplete" 表示前置不具备或结果未知，不是失败。"""
    return getattr(error, "case_status", None) == "incomplete"
