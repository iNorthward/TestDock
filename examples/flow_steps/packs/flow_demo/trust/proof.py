"""改错验证的宿主：源码副本放临时目录，让案例改读副本，结束后还原。不写运行历史。"""

import os
import runpy
import subprocess
from pathlib import Path

import catalog
from packs.flow_demo.quotes import FILE, git

MUTATIONS = Path(__file__).with_name("mutations")
KEY = "PLATFORM_DEMO_SOURCE"


class Host:
    interface_errors = system_errors = ()

    def __init__(self, workspace):
        self.workspace, self.running, self.previous = workspace, False, None

    def case_code(self):
        folder = Path(__file__).resolve().parents[1]
        try:
            commit, changed = (
                subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=True).stdout
                for args in (("rev-parse", "HEAD"), ("status", "--porcelain", "--", ".")))
        except (OSError, subprocess.CalledProcessError):
            return {"commit": "不明", "changed": []}
        return {"commit": commit.strip(), "changed": [line[3:] for line in changed.splitlines()]}

    def export(self, commit, folder):
        folder.mkdir(parents=True)
        (folder / FILE).write_text(git("show", "%s:./%s" % (commit, FILE)) + "\n", encoding="utf-8")

    def start(self, folder, version):
        runpy.run_path(str(folder / FILE))  # 语法写坏时在这里就报错，不算案例发现了问题
        self.previous, self.running = os.environ.get(KEY), True
        os.environ[KEY] = str(folder)
        return []

    def run(self, case_id):
        return catalog.exec_case(case_id)

    def stop(self):
        if self.running:
            self.running = False
            os.environ.pop(KEY)
            if self.previous is not None:
                os.environ[KEY] = self.previous
