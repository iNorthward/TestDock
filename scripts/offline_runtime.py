"""Inherited Python guards for explicitly selected offline test processes."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

_INSTALLED = False
LOOPBACK_KEY = "PLATFORM_OFFLINE_LOOPBACK"
LOOPBACK_NAMES = frozenset({"localhost", "localhost.", "ip6-localhost"})


def loopback_phase():
    """True only in the registered second phase that may talk to its own loopback services."""
    return os.environ.get(LOOPBACK_KEY) == "1"


def is_loopback_host(host):
    if host is None:
        return True  # getaddrinfo(None, port) resolves to the local wildcard/loopback only
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if not isinstance(host, str):
        return False
    if host.lower() in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def is_loopback_address(address):
    return isinstance(address, tuple) and bool(address) and is_loopback_host(address[0])


def installed():
    return _INSTALLED


def read_context(path=None):
    return json.loads(Path(path or os.environ["PLATFORM_OFFLINE_CONTEXT"]).read_text())


def record(context, kind, source):
    line = json.dumps({"kind": kind, "source": source, "pid": os.getpid()}) + "\n"
    descriptor = os.open(context["attempt_log"], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(descriptor, line.encode())
    finally:
        os.close(descriptor)


def child_environment(environment, context):
    supplied = dict(os.environ if environment is None else environment)
    result = dict(supplied)
    for key in ("PLATFORM_OFFLINE_CONTEXT", "PYTHONDONTWRITEBYTECODE"):
        result[key] = supplied.get(key) or os.environ[key]
    # Children keep the parent's phase and may only narrow it: an explicit "0"
    # (a nested regression runner) is strict, a strict parent never widens.
    narrowed = supplied.get(LOOPBACK_KEY) == "0"
    result.pop(LOOPBACK_KEY, None)
    if loopback_phase() and not narrowed:
        result[LOOPBACK_KEY] = "1"
    selected = read_context(result["PLATFORM_OFFLINE_CONTEXT"])
    result["PYTHONPATH"] = os.pathsep.join(
        [selected["startup_dir"], selected["scripts"], supplied.get("PYTHONPATH", "")]
    )
    result["NODE_OPTIONS"] = "--require " + json.dumps(selected["node_guard"])
    # A child that supplies its own synthetic env may change Pack/config inputs,
    # but cannot accidentally return to the real data or environment selector.
    # The loopback phase launches generated launchers that must pick their own
    # synthetic env file; there the native sandbox denies reading every real
    # env file instead (see offline_process.loopback_env_reads).
    if not loopback_phase():
        result["PLATFORM_ENV_FILE"] = "/dev/null"
    for key, name in (("PLATFORM_PACK_DATA_DIR", "data"), ("PLATFORM_ARTIFACT_ROOT", "artifacts")):
        value = supplied.get(key)
        if not value or any(Path(value).resolve().is_relative_to(Path(root)) for root in selected["protected_roots"]):
            result[key] = str(Path(selected["directory"]) / name)
    return result


def platform_root_for(code_root):
    """The platform copy this process runs: a child started from an export or a
    generated launcher imports, and gets guards on, its own copy's modules."""
    script = sys.argv[0] if sys.argv else ""
    if script.endswith(".py"):
        for parent in Path(script).resolve().parents:
            if (parent / "test-platform").is_dir() and (parent / "scripts").is_dir():
                return parent
    return code_root


def install():
    global _INSTALLED
    if _INSTALLED or not os.environ.get("PLATFORM_OFFLINE_CONTEXT"):
        return
    context = read_context()
    _INSTALLED = True
    code_root = platform_root_for(Path(context["code_root"]))
    sys.path[:0] = [str(code_root), str(code_root / "test-platform"), str(code_root / "test-platform/common")]

    def blocked(*args, **kwargs):
        record(context, "network", "python.socket")
        raise AssertionError("离线回归禁止网络连接（含子进程）")

    loopback = loopback_phase()
    if loopback:
        _install_loopback_only(blocked)
    else:
        for method in ("connect", "connect_ex", "sendto", "sendmsg"):
            if hasattr(socket.socket, method):
                setattr(socket.socket, method, blocked)
        for method in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
            setattr(socket, method, blocked)
    protected_roots = [Path(value).resolve() for value in context["protected_roots"]]
    protected_reads = {Path(value).resolve() for value in context["protected_reads"]}

    def audit(event, args):
        if event == "socket.connect" and not (loopback and len(args) > 1 and is_loopback_address(args[1])):
            blocked()
        if event != "open" or not args or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        mode, flags = args[1], args[2]
        writing = (isinstance(mode, str) and any(letter in mode for letter in "wax+")) or bool(
            flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        if path in protected_reads or writing and any(path == root or root in path.parents for root in protected_roots):
            record(context, "filesystem", "python.open")
            raise PermissionError("离线回归禁止访问真实凭据/账号池或写入源码目录")

    sys.addaudithook(audit)
    original_popen = subprocess.Popen

    class OfflinePopen(original_popen):
        def __init__(self, *args, **kwargs):
            kwargs["env"] = child_environment(kwargs.get("env"), context)
            super().__init__(*args, **kwargs)

    subprocess.Popen = OfflinePopen
    # Preserve selected-Pack validation while redirecting only offline pool IO.
    import identity_pool

    original_pool_path = identity_pool.pool_path

    def pool_path(pack_id=None):
        original_pool_path(pack_id)
        return Path(context["directory"]) / "data/identity_pool.json"

    identity_pool.pool_path = pool_path
    import execution_guard

    execution_guard.lock_directory = lambda: Path(context["directory"]) / "data/locks"


def _install_loopback_only(blocked):
    """Loopback phase: own 127.0.0.1/::1 services are reachable, every other address stays blocked."""

    def guard_address(original, position):
        def guarded(self, *args, **kwargs):
            if len(args) > position and not is_loopback_address(args[position]):
                blocked()
            return original(self, *args, **kwargs)

        return guarded

    socket.socket.connect = guard_address(socket.socket.connect, 0)
    socket.socket.connect_ex = guard_address(socket.socket.connect_ex, 0)
    original_sendto = socket.socket.sendto

    def sendto(self, *args):
        if not is_loopback_address(args[-1]):
            blocked()
        return original_sendto(self, *args)

    socket.socket.sendto = sendto
    if hasattr(socket.socket, "sendmsg"):
        socket.socket.sendmsg = guard_address(socket.socket.sendmsg, 3)

    def guard_host(original):
        def guarded(host, *args, **kwargs):
            if not is_loopback_host(host):
                blocked()
            return original(host, *args, **kwargs)

        return guarded

    for method in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        setattr(socket, method, guard_host(getattr(socket, method)))
