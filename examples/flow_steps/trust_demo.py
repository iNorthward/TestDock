#!/usr/bin/env python3
"""跑示例 Pack 登记的跑前检查和改错验证。不联网，报告默认写到 artifacts/flow_demo/。

python3 examples/flow_steps/trust_demo.py preflight --smoke
python3 examples/flow_steps/trust_demo.py proof
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import platform_paths  # noqa: E402 - the repository root must be importable first

platform_paths.install()


def hook(name):
    from pack_registry import load_packs
    from trust_kit import hooks

    return hooks.load(load_packs()[0], name)


def run_preflight(argv):
    from packs.flow_demo.trust.preflight import run_case
    from project_paths import artifact_path
    from trust_kit import preflight

    make_plan = hook("preflight")
    output = artifact_path("preflight", "latest.json", required=True)
    return preflight.main(lambda args: make_plan(args.allow_live), run_case, argv, output=output)


def run_proof(argv):
    parser = argparse.ArgumentParser(description="改错验证；退出码 0 已发现，3 没发现，4 无效或原因不符，2 定义写错")
    parser.add_argument("--mutation", action="append", help="改错编号，可重复；不写就跑全部")
    args = parser.parse_args(argv)
    from packs.flow_demo.quotes import git
    from packs.flow_demo.trust.proof import MUTATIONS
    from project_paths import artifact_path
    from trust_kit import proof

    try:
        found = proof.load_mutations(MUTATIONS)
        unknown = [name for name in args.mutation or [] if name not in found]
        if unknown:
            raise proof.DefinitionError("没有这个改错定义：" + "、".join(unknown))
        commit = git("rev-parse", "HEAD")
        trials = [proof.broken(commit, found[name]) for name in args.mutation or found]
        with tempfile.TemporaryDirectory() as workspace:
            report = proof.run(hook("proof")(workspace), commit, trials)
    except proof.DefinitionError as error:
        print("没有执行：%s" % error, file=sys.stderr)
        return 2
    except subprocess.CalledProcessError:
        print("没有执行：被测源码 quote.py 要先提交到 Git，才能取出没改过的那一份", file=sys.stderr)
        return 2
    path = proof.save(report, artifact_path("proof", required=True))
    print("\n" + path.read_text(encoding="utf-8") + "\n报告：%s" % path)
    return report["exitCode"]


COMMANDS = {"preflight": run_preflight, "proof": run_proof}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        print(__doc__)
        return 2
    os.environ.update(
        PLATFORM_ENV_FILE="/dev/null",
        PLATFORM_PACKS_ROOT=str(ROOT / "examples/flow_steps/packs"),
        PLATFORM_PACKS="flow_demo",
    )
    from pack_registry import load_packs

    load_packs()
    return COMMANDS[argv[0]](argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
