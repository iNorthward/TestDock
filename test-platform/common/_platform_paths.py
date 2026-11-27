"""Find the repository root and install the platform import paths (see platform_paths.py).

Kept byte-identical in every directory that holds entry points, so whichever copy is imported
first has the same effect.
"""

import sys
from pathlib import Path

_ROOT = next(
    (str(parent) for parent in Path(__file__).resolve().parents if (parent / "platform_paths.py").is_file()), None
)
if _ROOT is None:
    raise ImportError(f"platform_paths.py not found above {__file__}; this platform copy is incomplete")
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import platform_paths  # noqa: E402 - the root must be importable first

platform_paths.install()
