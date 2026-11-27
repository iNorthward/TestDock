"""The one definition of where importable platform code lives.

Entry points and tests import the sibling ``_platform_paths`` stub, which finds this module and
calls :func:`install`. Platform-owned code does not edit ``sys.path`` for these directories itself.
Module names are unique across them, so their relative order never selects between two modules.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CORE_DIRECTORY = "test-platform"
COMMON_DIRECTORY = "test-platform/common"
SCRIPTS_DIRECTORY = "scripts"
# Lookup order; "." is the repository root holding the platform_* modules and the packs namespace.
IMPORT_DIRECTORIES = (".", CORE_DIRECTORY, COMMON_DIRECTORY, SCRIPTS_DIRECTORY)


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
