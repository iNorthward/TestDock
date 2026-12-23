#!/usr/bin/env python3
"""One-command selected Pack health report with explicit next actions, no secrets."""

from __future__ import annotations
import argparse
import contextlib
import json
import os
import re
import socket
import shlex
from pathlib import Path
import _platform_paths
import platform_paths
from manifest_schema import unknown_fields, validate
from platform_protocol import compatibility
from platform_capabilities import adoption_report
from timezone_config import parse_env_value
from verify_project_pack import SmokeCaseUnavailable, verify

ROOT = Path(__file__).resolve().parents[1]


def environment(path):
    result = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", key):
            result[key] = parse_env_value(value)
    return result


@contextlib.contextmanager
def _packs_location(root, pack_id, env_file):
    """Apply PLATFORM_PACKS_ROOT from the project's environment file when the shell has not set it."""
    key = platform_paths.PACKS_ROOT_KEY
    candidate = Path(env_file) if env_file else root / (".env." + pack_id)
    if not candidate.is_absolute():
        candidate = root / candidate
    value = "" if os.environ.get(key, "").strip() or not candidate.is_file() else environment(candidate).get(key, "")
    if not value.strip():
        yield
        return
    os.environ[key] = value
    try:
        yield
    finally:
        os.environ.pop(key, None)


def diagnose(pack_id, *, root=ROOT, env_file=None, mock_case=None, probe_port=False):
    root = Path(root).resolve()
    if not re.fullmatch("[a-z][a-z0-9_]*", pack_id):
        raise ValueError("invalid pack id")
    with _packs_location(root, pack_id, env_file):
        return _diagnose(pack_id, root=root, env_file=env_file, mock_case=mock_case, probe_port=probe_port)


def _diagnose(pack_id, *, root, env_file, mock_case, probe_port):
    checks = []

    def add(name, status, detail, action=""):
        checks.append({"name": name, "status": status, "detail": detail, "nextAction": action})

    try:
        folder = platform_paths.pack_directory(pack_id, root)
    except ValueError as exc:
        add("manifest", "failed", str(exc), "Point PLATFORM_PACKS_ROOT at a directory named packs")
        return {"pack": pack_id, "ok": False, "status": "failed", "checks": checks, "realBusinessVerified": False}
    manifest_path = folder / "pack.json"
    if not manifest_path.is_file() or folder.resolve() != folder or not manifest_path.resolve().is_relative_to(folder):
        add(
            "manifest",
            "failed",
            "Missing or escaping selected Pack",
            "Generate an owned Pack with create_project_pack.py",
        )
        return {"pack": pack_id, "ok": False, "status": "failed", "checks": checks, "realBusinessVerified": False}
    manifest = json.loads(manifest_path.read_text())
    # Advisory only: the registry decides at load time, in the catalog-adapter check below.
    notes = validate(manifest) + ["未知字段 " + name for name in unknown_fields(manifest)]
    add(
        "manifest-fields",
        "warning" if notes else "passed",
        "; ".join(notes[:8]) if notes else "Fields match resources/pack.schema.json",
        "Compare with docs/guides/Pack清单字段参考.md; an unknown field is usually a misspelled name" if notes else "",
    )
    try:
        protocol = compatibility(manifest)
        add(
            "platform-api",
            "passed" if protocol["explicit"] else "warning",
            "Compatible API " + protocol["version"],
            "" if protocol["explicit"] else "Declare platform_api min/max_exclusive/features in pack.json",
        )
    except ValueError as exc:
        add("platform-api", "failed", str(exc), "Update the Pack or use a compatible platform release")
    capabilities = None
    try:
        capabilities = adoption_report(manifest, root=root, pack_id=pack_id)
        capability_status = capabilities["status"]
        add(
            "capability-adoption",
            "passed" if capability_status == "ready" else capability_status,
            "Capability choices and scoped evidence projected; declarations are not runtime verification",
            "Declare missing choices and explicitly record scoped evidence; never probe business services automatically"
            if capabilities["needsMigration"] or capability_status != "ready"
            else "",
        )
    except (OSError, ValueError, TypeError):
        add(
            "capability-adoption",
            "failed",
            "Invalid capability declaration or owned evidence state",
            "Fix selected Pack capability_adoption or evidence receipts; see docs/guides/能力采用清单.md",
        )
    default_env = root / (".env." + pack_id)
    if not default_env.exists() and manifest.get("default") is True:
        default_env = root / ".env.local"
    env_path = Path(env_file) if env_file else default_env
    if not env_path.is_absolute():
        env_path = root / env_path
    values = {}
    if env_path.is_file():
        values = environment(env_path)
        add(
            "environment",
            "passed" if values.get("PLATFORM_PACKS") == pack_id else "failed",
            "Selected environment matches Pack"
            if values.get("PLATFORM_PACKS") == pack_id
            else "Environment selects another Pack",
            "" if values.get("PLATFORM_PACKS") == pack_id else "Set PLATFORM_PACKS to " + pack_id,
        )
    else:
        add(
            "environment",
            "warning",
            "No project environment file",
            "Create .env." + pack_id + " with separate port/data/artifacts",
        )
    defaults = manifest.get("config_defaults", {})
    if not isinstance(defaults, dict):
        add("manifest", "failed", "config_defaults must be an object", "Fix selected Pack manifest")
        defaults = {}
    for key in ("PLATFORM_PACK_DATA_DIR", "PLATFORM_ARTIFACT_ROOT"):
        value = values.get(key, defaults.get(key, ""))
        add(
            key,
            "passed" if value else "incomplete",
            "Project path declared" if value else "Missing project path",
            "" if value else "Declare " + key + " for this project",
        )
    required = manifest.get("required_environment", [])
    if not isinstance(required, list) or any(
        not isinstance(k, str) or not re.fullmatch("[A-Z][A-Z0-9_]*", k) for k in required
    ):
        add(
            "manifest",
            "failed",
            "required_environment must be an array of uppercase key names",
            "Fix selected Pack manifest",
        )
        required = []
    if required:
        missing = [key for key in required if not values.get(key, "").strip()]
        add(
            "declared-environment",
            "incomplete" if missing else "passed",
            "Missing keys: " + ", ".join(missing) if missing else "Declared key names present; values hidden",
            "" if not missing else "Configure only this project private environment",
        )
    recipe = folder / "http-contract.json"
    if recipe.is_file():
        contract = json.loads(recipe.read_text())
        keys = list(dict.fromkeys([contract["base_env"], *(v["env"] for v in contract.get("headers", {}).values())]))
        missing = [key for key in keys if not values.get(key, "").strip()]
        add(
            "business-configuration",
            "incomplete" if missing else "passed",
            "Missing keys: " + ", ".join(missing) if missing else "Required key names present; values hidden",
            "" if not missing else "Fill these keys in the selected private environment file; never in source",
        )
    port = str(values.get("PLATFORM_PANEL_PORT", defaults.get("PLATFORM_PANEL_PORT", "")))
    if not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
        add("port", "failed", "Invalid project port", "Set PLATFORM_PANEL_PORT to a decimal port from 1 to 65535")
    elif probe_port:
        try:
            with socket.socket() as stream:
                stream.bind(("127.0.0.1", int(port)))
            add("port", "passed", "Port available")
        except OSError:
            add(
                "port",
                "warning",
                "Port occupied or unavailable",
                "Use this environment with ./start.sh status; otherwise choose another port",
            )
    else:
        add("port", "passed", "Port configuration valid; availability not probed")
    try:
        verify(pack_id, root=root, smoke=mock_case)
        add("catalog-adapter", "passed", "Catalog and bootstrap load in a clean offline process")
        if mock_case:
            add("mock-smoke", "passed", "Selected offline SAFE case passed")
        else:
            add(
                "mock-smoke",
                "not_run",
                "No explicit mock case supplied",
                "Repeat with --mock-case <owned offline SAFE id>",
            )
    except SmokeCaseUnavailable as exc:
        add("catalog-adapter", "passed", "Catalog and bootstrap load in a clean offline process")
        add("mock-smoke", "failed", str(exc), "Choose an available owned SAFE ID and rerun --mock-case")
    except (ValueError, RuntimeError) as exc:
        # A trusted bootstrap may include configured values in its own exception.
        detail = str(exc).replace(str(root), "[platform]")
        for value in sorted((str(v) for v in values.values() if len(str(v)) >= 4), key=len, reverse=True):
            detail = detail.replace(value, "[redacted]")
        add(
            "catalog-adapter",
            "failed",
            detail[:1200],
            "Fix owned manifest/bootstrap/case/trust_kit errors, then rerun the doctor",
        )
    statuses = {item["status"] for item in checks}
    status = "failed" if "failed" in statuses else "incomplete" if "incomplete" in statuses else "ready"
    return {
        "pack": pack_id,
        "ok": True if status == "ready" else False if status == "failed" else None,
        "status": status,
        "checks": checks,
        "realBusinessVerified": False,
        "capabilityAdoption": capabilities,
        "nextCommand": "PLATFORM_ENV_FILE=" + shlex.quote(str(env_path)) + " ./start.sh start"
        if env_path.is_file()
        else None,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pack", required=True)
    p.add_argument("--env-file")
    p.add_argument("--mock-case")
    p.add_argument("--probe-port", action="store_true")
    p.add_argument("--report", type=Path)
    a = p.parse_args()
    try:
        d = diagnose(a.pack, env_file=a.env_file, mock_case=a.mock_case, probe_port=a.probe_port)
        if a.report:
            a.report.parent.mkdir(parents=True, exist_ok=True)
            a.report.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 0 if d["ok"] else 2
    except (ValueError, OSError, KeyError) as exc:
        p.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
