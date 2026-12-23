"""调用虚构的报价服务。每次请求都重新读源码文件，所以测到的总是磁盘上的那一份。"""

import os
import runpy
import subprocess

from project_paths import project_path
from trust_kit.table_cases import NoReply, Reply

FILE = "quote.py"


def source_folder():
    return project_path("PLATFORM_DEMO_SOURCE", required=True)


def git(*args, folder=None):
    """执行只读的 git 命令，默认在被测源码目录里。GIT_OPTIONAL_LOCKS=0 让 git status 不顺手改写索引。"""
    done = subprocess.run(["git", "-C", str(folder or source_folder()), *args], capture_output=True, text=True,
                          check=True, timeout=10, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return done.stdout.strip()


def send(method, path, user, params, body=None):
    source = source_folder() / FILE
    if not source.is_file():
        raise NoReply("报价服务没有就绪，找不到源码 %s" % FILE)
    status, answer = runpy.run_path(str(source))["handle"](method, path, user, params)
    return Reply(status, answer["code"], answer["msg"], answer["data"])
