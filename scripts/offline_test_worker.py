"""Internal fresh-process worker; runs only module names in the supplied plan."""

import json
from pathlib import Path
import sys
import unittest

from offline_runtime import install, read_context

install()
context = read_context()
plan = json.loads(Path(sys.argv[1]).read_text())
sys.path[:0] = [str(Path(context["root"]) / "tests"), context["root"]]
import platform_paths  # noqa: E402 - importable once the offline runtime installed the code root

platform_paths.install_packs(context["root"])
suite = unittest.defaultTestLoader.loadTestsFromNames(plan["python"])
result = unittest.TextTestRunner(verbosity=1).run(suite)
summary = {
    "testsRun": result.testsRun,
    "failures": len(result.failures),
    "errors": len(result.errors),
    "skipped": len(result.skipped),
    "skippedTests": [{"id": test.id(), "reason": str(reason)} for test, reason in result.skipped],
    "ok": result.wasSuccessful(),
}
Path(sys.argv[2]).write_text(json.dumps(summary))
raise SystemExit(0 if summary["ok"] else 1)
