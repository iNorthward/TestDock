"""被测源项目版本：运行记录 metadata 里的两个字段。

``sourceCommit`` 是 40 位小写提交号，``sourceCommitFrom`` 是项目自定的简短来源名；证明不了版本时两个都是 null。
没有这两个字段的是接入之前的旧记录，和“证明不了”不是一回事。

项目钩子的写法是 ``current(case_ids)``，返回 (提交号, 来源名)，证明不了返回 None。
case_ids 是本次记录的案例；开始执行时还不知道，传空元组。个别案例连的不是默认服务时，钩子据此多核对。
"""
import logging
import re

FIELDS = ("sourceCommit", "sourceCommitFrom")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def unknown():
    return dict.fromkeys(FIELDS)


def valid(commit, name):
    if commit is None and name is None:
        return True
    return (isinstance(commit, str) and isinstance(name, str)
            and bool(_COMMIT.fullmatch(commit)) and bool(_NAME.fullmatch(name)))


def query(hook, case_ids=()):
    """调用项目钩子。钩子出错或返回格式不对都按版本不明处理，不影响案例执行。"""
    try:
        answer = hook(tuple(case_ids))
        if answer is None:
            return unknown()
        commit, name = answer
        if not valid(commit, name):
            raise ValueError("提交号须为 40 位小写十六进制，来源名须为简短标识")
    except Exception as exc:
        logging.getLogger(__name__).warning("查不到被测源项目版本，按版本不明记录：%s: %s", type(exc).__name__, exc)
        return unknown()
    return {"sourceCommit": commit, "sourceCommitFrom": name}


def read(metadata):
    """取出两个字段。旧记录没有字段时返回 None；内容不合格按版本不明处理。"""
    if not isinstance(metadata, dict) or any(key not in metadata for key in FIELDS):
        return None
    commit, name = (metadata[key] for key in FIELDS)
    return {"sourceCommit": commit, "sourceCommitFrom": name} if valid(commit, name) else unknown()


def settle(metadata, finished):
    """执行结束时定下版本：开始时记下的和结束时查到的一致才保留，否则写 null。返回新的 metadata。"""
    return {**metadata, **(finished if read(metadata) == finished else unknown())}
