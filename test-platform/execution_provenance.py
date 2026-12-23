"""Reproducible, credential-free execution metadata for the selected Pack."""

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path

from identity_pool import pool_path, redact_secrets
from pack_registry import REPO_ROOT, case_source_files, load_packs, logical_path, resolve_path
from platform_config import project_path
from trust_kit import hooks, source_version


_RUNTIME_LOCK = threading.RLock()
_RUNTIME_SNAPSHOTS = {}
_ENVIRONMENT_PROVIDER = None


def register_environment_provider(provider):
    """The catalog registers how to read the selected Pack's ``run_environment()`` hook."""
    global _ENVIRONMENT_PROVIDER
    _ENVIRONMENT_PROVIDER = provider


def environment_fields():
    """History fields naming the environment this process runs against; empty when the Pack declares none.

    A Pack returns ``{"name": "...", "target": "..."}``. Credentials inside the target are removed,
    so the stored value and the later comparison use the same text.
    """
    value = _ENVIRONMENT_PROVIDER() if _ENVIRONMENT_PROVIDER is not None else None
    if value is None:
        return {}
    name = value.get("name") if isinstance(value, dict) else None
    target = value.get("target", "") if isinstance(value, dict) else None
    for text, maximum in ((name, 64), (target, 512)):
        if not isinstance(text, str) or len(text) > maximum or any(ord(char) < 32 for char in text):
            raise ValueError("run_environment() 须返回 name（非空，最多 64 字符）和 target（最多 512 字符）")
    if not name.strip():
        raise ValueError("run_environment() 的 name 不能为空")
    target = redact_secrets(re.sub(r"(?<=://)[^/?#\s]*@", "", target))
    return {"environment": redact_secrets(name), "environmentTarget": target}


def file_fingerprint(path):
    path = Path(path)
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _project_sources(pack):
    """Hash selected project code using the same declared ownership boundaries."""
    root = REPO_ROOT.resolve()
    directories = [Path(pack["root"]), root / "adapters" / pack["id"]]
    directories.extend(
        value if isinstance(value, Path) and value.is_absolute() else resolve_path(value)
        for value in pack.get("case_dirs", [])
    )
    sources = {resolve_path(value) for value in pack.get("adapter_files", [])}
    for directory in directories:
        for path in directory.rglob("*"):
            if (
                path.suffix in (".py", ".js", ".cjs", ".mjs", ".html")
                and "data" not in path.relative_to(directory).parts
            ):
                sources.add(path)
    for path in sources:
        if logical_path(path) is None:
            raise ValueError("执行版本指纹的项目源码须位于仓库内")
    return {path.resolve() for path in sources}


def _revision():
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=3, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _snapshot_key(pack):
    # A fork must establish its own load boundary rather than inherit evidence.
    return (os.getpid(), str(REPO_ROOT.resolve()), pack["id"])


def _fingerprint(sources):
    digest = hashlib.sha256()
    for name, value in sorted(sources.items()):
        digest.update(name.encode())
        digest.update((value or "missing").encode())
    return digest.hexdigest()


def _source_names(paths):
    names = set()
    for path in paths:
        name = logical_path(path)
        if name is None:
            raise ValueError("执行版本指纹的项目源码须位于仓库内")
        names.add(name)
    return names


def capture_code_snapshot():
    """Capture declared sources before the catalog load/reload boundary.

    This is a source inventory, not a measurement of Python's loaded bytecode.
    Callers publish it only after the corresponding load succeeds.
    """
    pack = load_packs()[0]
    core = json.loads((REPO_ROOT / "resources/platform-core-files.json").read_text(encoding="utf-8"))
    sources = {REPO_ROOT / name for name in core}
    sources.update(_project_sources(pack))
    sources.add(pack["manifest_path"])
    sources.update((REPO_ROOT / "assets").glob("*.js"))
    values = {name: file_fingerprint(resolve_path(name)) for name in _source_names(sources)}
    cases = case_source_files([{**pack, "case_dirs": pack.get("case_dirs", [])}])
    return {"key": _snapshot_key(pack), "sources": values, "revision": _revision(), "caseSources": _source_names(cases)}


def _changed_sources(before, after):
    return {
        name
        for name in before.keys() | after.keys()
        if name not in before or name not in after or before[name] != after[name]
    }


def initialize_runtime_snapshot(snapshot):
    """Bind the successful initial catalog load to its source snapshot.

    Sources changing across the load boundary make the evidence unknown. Core
    and helper snapshots remain fixed until a new process starts. The snapshot
    does not prove which optional files were imported or their bytecode bytes.
    """
    current = capture_code_snapshot()
    if snapshot["key"] != current["key"]:
        raise ValueError("运行源码快照不属于当前进程、仓库及 Pack")
    state = {
        "sources": dict(snapshot["sources"]),
        "revision": snapshot["revision"],
        "caseSources": set(snapshot["caseSources"]),
        "uncertainSources": _changed_sources(snapshot["sources"], current["sources"]),
    }
    with _RUNTIME_LOCK:
        _RUNTIME_SNAPSHOTS[current["key"]] = state


def refresh_case_runtime_snapshot(snapshot, case_paths):
    """Publish only the successfully reloaded case sources under catalog lock.

    A case reload does not reload its imported helpers, Adapter, or Core. Their
    original snapshots therefore stay in the runtime inventory even when the
    disk differs. Failed reloads must not call this function.
    """
    current = capture_code_snapshot()
    if snapshot["key"] != current["key"]:
        raise ValueError("运行源码快照不属于当前进程、仓库及 Pack")
    names = _source_names(case_paths)
    with _RUNTIME_LOCK:
        state = _RUNTIME_SNAPSHOTS.get(current["key"])
        if state is None:
            return  # A reload cannot establish a missing initial load boundary.
        previous_names = state["caseSources"]
        state["uncertainSources"].difference_update(previous_names | names)
        changed = _changed_sources(snapshot["sources"], current["sources"]) & names
        # Newly discovered case files must have been present in the pre-load snapshot.
        changed.update(name for name in names if name not in snapshot["sources"])
        state["uncertainSources"].update(changed)
        for name in previous_names - names:
            state["sources"].pop(name, None)
        for name in names:
            state["sources"][name] = snapshot["sources"].get(name)
        state["caseSources"] = names


def runtime_source_status():
    """Safe source drift status without reading contracts or identity-pool data."""
    disk = capture_code_snapshot()
    with _RUNTIME_LOCK:
        state = _RUNTIME_SNAPSHOTS.get(disk["key"])
        runtime = dict(state["sources"]) if state else None
        uncertain = sorted(state["uncertainSources"]) if state else []
        case_names = set(state["caseSources"]) if state else set()
    drift = sorted(_changed_sources(runtime, disk["sources"])) if runtime is not None else []
    return {
        "basis": "catalog-load-source-snapshot",
        "runtimeKnown": runtime is not None,
        "loadedBytecodeVerified": False,
        "diskDriftSources": drift,
        "restartRequired": runtime is None or bool(uncertain or (set(drift) - case_names)),
    }


def case_reload_pending():
    """Case sources that a successful case reload would bring up to date.

    Covers disk drift and load-boundary uncertainty on case files, including
    case files added or deleted since the loaded snapshot. Core, helpers and
    Adapter are excluded: a case reload never refreshes them.
    """
    disk = capture_code_snapshot()
    with _RUNTIME_LOCK:
        state = _RUNTIME_SNAPSHOTS.get(disk["key"])
        if state is None:
            return []
        runtime = dict(state["sources"])
        uncertain = set(state["uncertainSources"])
        case_names = set(state["caseSources"]) | set(disk["caseSources"])
    return sorted((_changed_sources(runtime, disk["sources"]) | uncertain) & case_names)


def stale_code_reason(metadata, *, limit=5):
    """Why this execution's loaded code cannot back a pass, or None.

    Only a process restart refreshes Core/helpers/Adapter, so drift there (or an
    unknown runtime snapshot) makes the run evidence stale. Metadata without
    code evidence (legacy callers) is not judged here.
    """
    evidence = (metadata or {}).get("codeEvidence")
    if not isinstance(evidence, dict):
        return None
    if not evidence.get("restartRequired") and evidence.get("status") != "unknown":
        return None
    names = list(evidence.get("uncertainSources") or []) + [
        name for name in evidence.get("diskDriftSources") or [] if name not in (evidence.get("uncertainSources") or [])
    ]
    shown = "、".join(names[:limit]) + (" 等 %d 个文件" % len(names) if len(names) > limit else "")
    if names:
        return (
            "运行中的 Core / helper / Adapter 源码与磁盘不一致（%s），需重启面板后重新执行；本次结果不计为通过" % shown
        )
    return "运行源码版本未知（目录未完成初始化或跨进程），需重启面板后重新执行；本次结果不计为通过"


def _options_metadata(options):
    """Redaction deletes sensitive keys without a trace, so record whether the stored options are complete."""
    plain = json.loads(json.dumps(options or {}, ensure_ascii=False, default=str))
    stored = redact_secrets(plain)
    return {"executionOptions": stored, **({} if stored == plain else {"executionOptionsRedacted": True})}


def _source_version_hook():
    """Pack 登记的版本钩子；没有登记返回 None。登记写错按版本不明处理，不让案例执行失败。"""
    try:
        return hooks.load(load_packs()[0], "source_version")
    except Exception as exc:
        logging.getLogger(__name__).warning("被测版本钩子加载失败，按版本不明记录：%s", exc)
        return lambda case_ids: None


def binds_source_version():
    """当前 Pack 有没有登记版本钩子。"""
    return _source_version_hook() is not None


def settle_source_version(metadata, case_ids, *, live):
    """写历史前定下被测源项目版本。没有登记钩子时原样返回。

    metadata 里是开始执行时查到的版本，这里再查一次，两次一致才保留。
    live 为 False 是事后补写：现在的服务不代表当时的服务，一律写 null。
    """
    hook = _source_version_hook()
    if hook is None:
        return metadata
    started = source_version.read(metadata)
    check = live and started is not None and started["sourceCommit"]
    return source_version.settle(metadata, source_version.query(hook, case_ids) if check else source_version.unknown())


def execution_metadata(options=None):
    """执行开始前调用；其中的被测源项目版本要到写历史时才最后确认。"""
    hook = _source_version_hook()
    pack = load_packs()[0]
    disk = capture_code_snapshot()
    with _RUNTIME_LOCK:
        state = _RUNTIME_SNAPSHOTS.get(disk["key"])
        runtime = dict(state["sources"]) if state else None
        uncertain = sorted(state["uncertainSources"]) if state else []
        revision = state["revision"] if state else None
        case_names = set(state["caseSources"]) if state else set()
    runtime_fingerprint = _fingerprint(runtime) if runtime is not None else None
    drift = sorted(_changed_sources(runtime, disk["sources"])) if runtime is not None else []
    available = runtime is not None and not uncertain
    contracts = {}
    for label, config_key in pack.get("execution_contract_sources", {}).items():
        path = project_path(config_key)
        contracts[label] = file_fingerprint(path) if path else None
    return {
        "packId": pack["id"],
        "codeRevision": revision,
        "codeFingerprint": runtime_fingerprint if available else None,
        "diskCodeRevision": disk["revision"],
        "diskCodeFingerprint": _fingerprint(disk["sources"]),
        "codeDrift": bool(drift) if runtime is not None else None,
        "codeEvidence": {
            "status": "captured" if available else "unknown",
            "basis": "catalog-load-source-snapshot",
            "loadedBytecodeVerified": False,
            "sourceSnapshotFingerprint": runtime_fingerprint,
            "uncertainSources": uncertain,
            "diskDriftSources": drift,
            "restartRequired": runtime is None or bool(uncertain or (set(drift) - case_names)),
            "note": (
                "Source snapshots are bound to catalog initialization and successful case reloads. "
                "They do not attest loaded bytecode; Core/helpers/Adapter need a process restart to refresh. "
                "Without catalog initialization the runtime version is unknown."
            ),
        },
        "contractFingerprints": contracts,
        "identityPoolFingerprint": file_fingerprint(pool_path()),
        "contractEvidence": {
            "basis": "disk-at-execution",
            "consumedSnapshotVerified": False,
            "note": "Disk fingerprints do not prove which contract snapshot the runner consumed.",
        },
        **_options_metadata(options),
        **environment_fields(),
        **({} if hook is None else source_version.query(hook)),
    }


def metadata_before_run(options):
    """登记了版本钩子的项目在执行前取元数据，因为版本要开始和结束一致才算数。

    没有登记返回 None，由写历史时再取，和原来一样。
    """
    return execution_metadata(options) if binds_source_version() else None
