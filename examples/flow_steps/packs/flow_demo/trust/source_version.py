"""被测源码是哪个提交。真实项目要证明的是正在运行的服务由哪个提交编译，例如服务自己的版本接口或构建记录。"""

import subprocess

from packs.flow_demo.quotes import FILE, git


def current(case_ids=()):
    """源码文件归 Git 管理、又没有未提交的改动时，测到的就是当前提交；否则证明不了。"""
    try:
        git("ls-files", "--error-unmatch", FILE)
        if git("status", "--porcelain", "--", FILE):
            return None
        return git("rev-parse", "HEAD"), "demo-source"
    except subprocess.CalledProcessError:
        return None
