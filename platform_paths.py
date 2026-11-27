"""The one definition of where importable platform code lives.

Entry points and tests import the sibling ``_platform_paths`` stub, which finds this module and
calls :func:`install`. Platform-owned code does not edit ``sys.path`` for these directories itself.
Module names are unique across them, so their relative order never selects between two modules.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
CORE_DIRECTORY = "test-platform"
COMMON_DIRECTORY = "test-platform/common"
SCRIPTS_DIRECTORY = "scripts"
# Lookup order; "." is the repository root holding the platform_* modules and the packs namespace.
IMPORT_DIRECTORIES = (".", CORE_DIRECTORY, COMMON_DIRECTORY, SCRIPTS_DIRECTORY)
PACKS_DIRECTORY = "packs"
PACKS_ROOT_KEY = "PLATFORM_PACKS_ROOT"


def import_paths(root=ROOT):
    """Absolute import directories of the platform copy rooted at ``root``."""
    base = Path(root).resolve()
    return tuple(base if relative == "." else base / relative for relative in IMPORT_DIRECTORIES)


def install(root=ROOT):
    """Make platform modules importable. Idempotent; entries already present keep their position."""
    for path in reversed(import_paths(root)):
        entry = str(path)
        if entry not in sys.path:
            sys.path.insert(0, entry)


def packs_root(root=ROOT, environ=None):
    """Directory that holds ``<pack id>/pack.json``.

    It is ``<root>/packs`` unless ``PLATFORM_PACKS_ROOT`` relocates it, absolute or relative to
    ``root``. A relocated directory keeps the name ``packs`` and has no ``__init__.py``, so that
    ``packs.<id>`` stays an ordinary namespace import once its parent is on ``sys.path``.
    """
    configured = str((os.environ if environ is None else environ).get(PACKS_ROOT_KEY) or "").strip()
    if not configured:
        return Path(root) / PACKS_DIRECTORY
    path = Path(configured).expanduser()
    path = (path if path.is_absolute() else Path(root).resolve() / path).resolve()
    if path.name != PACKS_DIRECTORY:
        raise ValueError(f"{PACKS_ROOT_KEY} 必须指向名为 {PACKS_DIRECTORY} 的目录")
    if (path / "__init__.py").exists():
        raise ValueError(f"{PACKS_ROOT_KEY} 指向的目录不能包含 __init__.py")
    return path


def packs_relocated(root=ROOT, environ=None):
    """True when the packs directory is not the repository's own ``packs``."""
    return packs_root(root, environ).resolve() != (Path(root) / PACKS_DIRECTORY).resolve()


def pack_directory(pack_id, root=ROOT, environ=None):
    return packs_root(root, environ) / pack_id


def resolve(relative, root=ROOT, environ=None):
    """Location of a repository-relative path; ``packs/...`` follows :func:`packs_root`."""
    parts = PurePosixPath(str(relative).replace(os.sep, "/")).parts
    if parts[:1] == (PACKS_DIRECTORY,):
        return packs_root(root, environ).joinpath(*parts[1:])
    return Path(root).joinpath(*parts)


def logical(path, root=ROOT, environ=None):
    """Inverse of :func:`resolve`: ``packs/<id>/...`` or a repository-relative POSIX path, else None."""
    resolved = Path(path).resolve()
    packs = packs_root(root, environ).resolve()
    if resolved == packs or packs in resolved.parents:
        return (PurePosixPath(PACKS_DIRECTORY) / resolved.relative_to(packs).as_posix()).as_posix()
    base = Path(root).resolve()
    if resolved == base or base in resolved.parents:
        return resolved.relative_to(base).as_posix()
    return None


def install_packs(root=ROOT, environ=None):
    """Make ``packs.<id>`` importable when the packs directory lives outside the repository.

    The parent goes last on ``sys.path``: only its ``packs`` namespace is wanted, and nothing else
    in that directory may shadow platform or third-party modules.
    """
    if packs_relocated(root, environ):
        parent = str(packs_root(root, environ).parent)
        if parent not in sys.path:
            sys.path.append(parent)
