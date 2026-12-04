"""Fresh Python/Node offline workers with native network and source protection."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import _platform_paths
import offline_runtime
import platform_paths

CODE_ROOT = Path(__file__).resolve().parents[1]


def clean_environment(directory, pack_id, fixtures):
    safe_keys = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "SYSTEMROOT", "WINDIR", "TMPDIR", "TMP", "TEMP")
    environment = {key: os.environ[key] for key in safe_keys if key in os.environ}
    environment.update(
        {
            "PLATFORM_PACKS": pack_id,
            "PLATFORM_ENV_FILE": "/dev/null",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PLATFORM_PACK_DATA_DIR": str(directory / "data"),
            "PLATFORM_ARTIFACT_ROOT": str(directory / "artifacts"),
            "PLATFORM_API_BASE": "https://offline.invalid",
            "PLATFORM_AUTH_BASE": "https://offline.invalid",
            "PLATFORM_NODE_API_BASE": "https://offline.invalid",
            # Strict by default, also when a loopback-phase test starts a nested runner.
            offline_runtime.LOOPBACK_KEY: "0",
        }
    )
    if platform_paths.packs_relocated(CODE_ROOT):
        environment[platform_paths.PACKS_ROOT_KEY] = str(platform_paths.packs_root(CODE_ROOT))
    environment.update(fixtures)
    return environment


def loopback_env_reads(roots):
    """Real env files the loopback phase must not read, since it keeps the child's env selector."""
    found = set()
    for root in roots:
        for path in Path(root).glob(".env*"):
            if path.is_file() and path.name != ".env.example":
                found.add(str(path.resolve()))
    return sorted(found)


def system_command(command, profile, *, extra_reads=()):
    if offline_runtime.installed():
        return command, "inherited-native-sandbox"
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        return ["/usr/bin/sandbox-exec", "-f", str(profile), *command], "macOS-sandbox-exec"
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        # A network namespace alone leaves non-Python descendants able to write
        # real data. Bubblewrap supplies a read-only root and private temp space.
        context = json.loads((profile.parent / "context.json").read_text())
        arguments = ["bwrap", "--die-with-parent", "--unshare-net", "--ro-bind", "/", "/", "--tmpfs", "/tmp"]
        for value in sorted(context["protected_roots"], key=lambda item: len(Path(item).parts)):
            arguments.extend(["--ro-bind", value, value])
        arguments.extend(["--bind", str(profile.parent), str(profile.parent), "--proc", "/proc", "--dev", "/dev"])
        for value in [*context["protected_reads"], *extra_reads]:
            if Path(value).is_file():
                arguments.extend(["--ro-bind", "/dev/null", value])
        return [*arguments, "--", *command], "Linux-bubblewrap"
    raise ValueError("[incomplete] 当前系统缺少可用的离线网络隔离后端，停止执行测试")


def sandbox_rules(roots, protected_reads, *, loopback=False):
    rules = ["(version 1)", "(allow default)", "(deny network*)"]
    if loopback:
        # Second phase only: the registered tests start and reach their own services on this host.
        rules += ['(allow network* (local ip "localhost:*"))', '(allow network* (remote ip "localhost:*"))']
    rules += ["(deny file-write* (subpath " + json.dumps(value) + "))" for value in roots]
    rules += ["(deny file-read* (literal " + json.dumps(value) + "))" for value in protected_reads]
    return "\n".join(rules)


def run_python_worker(root, directory, tests, environment, profile, name, *, extra_reads=()):
    """One fresh sandboxed unittest process; a missing or inconsistent result is never a pass."""
    payload = directory / f"{name}-plan.json"
    payload.write_text(json.dumps({"python": tests}))
    destination = directory / f"{name}-result.json"
    command, backend = system_command(
        [sys.executable, str(CODE_ROOT / "scripts/offline_test_worker.py"), str(payload), str(destination)],
        profile,
        extra_reads=extra_reads,
    )
    completed = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=300)
    if completed.stdout:
        print(completed.stdout, end="")
    if completed.stderr:
        print(completed.stderr, end="", file=sys.stderr)
    if not destination.is_file():
        raise ValueError("[incomplete] 离线 worker 未生成结果；系统隔离或启动失败，不能报告通过")
    result = json.loads(destination.read_text())
    if (completed.returncode == 0) != bool(result["ok"]):
        raise ValueError("离线 worker 退出码与结果不一致")
    return result, backend


def covered_by(test_id, selected):
    return any(test_id == item or test_id.startswith(item + ".") for item in selected)


def execute(root, plan, *, fixtures=None, inputs=None):
    platform_paths.install(CODE_ROOT)
    from pack_registry import load_packs
    from timezone_config import configured_env_file

    pack = load_packs()[0]
    roots = {str(Path(root).resolve()), str(CODE_ROOT.resolve())}
    if platform_paths.packs_relocated(CODE_ROOT):
        # Pack sources outside the repository get the same write protection as the checkout.
        roots.add(str(platform_paths.packs_root(CODE_ROOT)))
    roots = sorted(roots)
    pool = (pack["root"] / str(pack.get("identity_pool_file") or "data/identity_pool.json")).resolve()
    protected_reads = sorted(
        {str(pool), str((CODE_ROOT / ".env.local").resolve()), str(configured_env_file().resolve())} - {"/dev/null"}
    )
    python_result = {"testsRun": 0, "failures": 0, "errors": 0, "skipped": 0, "skippedTests": [], "ok": True}
    loopback_result = None
    node = None
    with tempfile.TemporaryDirectory(prefix="platform-offline-") as temporary:
        directory = Path(temporary).resolve()
        for name in ("data", "artifacts", "startup"):
            (directory / name).mkdir()
        context = {
            "root": str(Path(root).resolve()),
            "code_root": str(CODE_ROOT),
            "scripts": str(CODE_ROOT / "scripts"),
            "directory": str(directory),
            "startup_dir": str(directory / "startup"),
            "node_guard": str(CODE_ROOT / "scripts/offline_guard.cjs"),
            "attempt_log": str(directory / "attempts.jsonl"),
            "protected_roots": roots,
            "protected_reads": protected_reads,
        }
        config = directory / "context.json"
        config.write_text(json.dumps(context))
        config.chmod(0o600)
        (directory / "startup/sitecustomize.py").write_text("from offline_runtime import install\ninstall()\n")
        environment = clean_environment(directory, pack["id"], fixtures or {})
        environment.update(inputs or {})
        environment.update(
            {
                "PLATFORM_OFFLINE_CONTEXT": str(config),
                "PYTHONPATH": os.pathsep.join([str(directory / "startup"), str(CODE_ROOT / "scripts")]),
                "NODE_OPTIONS": "--require " + json.dumps(context["node_guard"]),
            }
        )
        profile = directory / "sandbox.sb"
        profile.write_text(sandbox_rules(roots, protected_reads))
        backend = None
        if plan["python"]:
            python_result, backend = run_python_worker(root, directory, plan["python"], environment, profile, "python")
        loopback_tests = [item for item in plan.get("loopback", []) if plan["python"]]
        if loopback_tests:
            loopback_profile = directory / "sandbox-loopback.sb"
            env_reads = loopback_env_reads(roots)
            loopback_profile.write_text(sandbox_rules(roots, sorted({*protected_reads, *env_reads}), loopback=True))
            loopback_result, backend = run_python_worker(
                root,
                directory,
                loopback_tests,
                {**environment, offline_runtime.LOOPBACK_KEY: "1"},
                loopback_profile,
                "loopback",
                extra_reads=env_reads,
            )
            loopback_result["tests"] = loopback_tests
        if plan["javascript"]:
            command, backend = system_command(["node", "--test", "--test-reporter=tap", *plan["javascript"]], profile)
            node = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=120)
            if node.returncode:
                print(node.stdout)
                if node.stderr:
                    print(node.stderr, file=sys.stderr)
        attempts_path = directory / "attempts.jsonl"
        attempts = (
            [json.loads(line) for line in attempts_path.read_text().splitlines()] if attempts_path.exists() else []
        )
        node_tests = re.search(r"^# tests (\d+)$", node.stdout, re.M) if node else None
        # A skip is settled only when the loopback phase ran that test; everything else stays visible.
        unresolved = [
            item
            for item in python_result.get("skippedTests", [])
            if not (loopback_result and covered_by(item["id"], loopback_result["tests"]))
        ]
        unresolved += (loopback_result or {}).get("skippedTests", [])
        output = {
            **plan,
            **python_result,
            "loopbackPhase": loopback_result,
            "unresolvedSkips": unresolved,
            "blockedConnectionAttempts": sum(item["kind"] == "network" for item in attempts),
            "blockedFilesystemAttempts": sum(item["kind"] == "filesystem" for item in attempts),
            "nodeExitCode": node.returncode if node else None,
            "nodeTests": int(node_tests[1]) if node_tests else 0,
            "offlineIsolation": {
                "backend": backend,
                "freshProcesses": True,
                "environmentCleared": True,
                "temporaryData": True,
                "descendantGuards": True,
            },
            "ok": python_result["ok"]
            and (loopback_result is None or loopback_result["ok"])
            and not attempts
            and (node is None or node.returncode == 0),
        }
    output["offlineIsolation"]["temporaryDataRemoved"] = not directory.exists()
    return output
