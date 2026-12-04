"""Synthetic child processes; fixtures never point at actual credentials/data."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import _platform_paths
import targeted_regression as gate

ROOT = Path(__file__).resolve().parents[1]
# Nested runs inherit the outer native sandbox, so real loopback needs the outer loopback phase.
NEEDS_LOOPBACK = unittest.skipIf(
    os.environ.get("PLATFORM_OFFLINE_CONTEXT") and os.environ.get("PLATFORM_OFFLINE_LOOPBACK") != "1",
    "real loopback runs in the regression's loopback phase",
)


class OfflineRegressionIsolationTests(unittest.TestCase):
    def run_node(self, code, root, **environment):
        probe = root / "test_probe.js"
        probe.write_text(code)
        plan = {
            "groups": [],
            "python": [],
            "javascript": [str(probe)],
            "unmappedSources": [],
            "sourceMapping": {},
            "businessCasesExecuted": 0,
        }
        with patch.object(gate, "ROOT", root), patch.dict(os.environ, environment):
            return gate.execute_plan(plan)

    def test_node_does_not_inherit_parent_credentials_or_environment_selector(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.run_node(
                "const assert=require('node:assert/strict');"
                "assert.equal(process.env.EXAMPLE_PROJECT_SYNTHETIC_PARENT_SECRET,undefined);"
                "assert.equal(process.env.PLATFORM_ENV_FILE,'/dev/null');",
                root,
                EXAMPLE_PROJECT_SYNTHETIC_PARENT_SECRET="synthetic-parent",
                PLATFORM_ENV_FILE=str(root / "parent.env"),
            )
        self.assertTrue(result["ok"])

    def test_node_uses_temporary_data_until_process_finishes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            data, artifacts = root / "parent-data", root / "parent-artifacts"
            data.mkdir()
            artifacts.mkdir()
            result = self.run_node(
                "const fs=require('node:fs');const path=require('node:path');"
                "fs.writeFileSync(path.join(process.env.PLATFORM_PACK_DATA_DIR,'probe'),'synthetic');"
                "fs.writeFileSync(path.join(process.env.PLATFORM_ARTIFACT_ROOT,'probe'),'synthetic');",
                root,
                PLATFORM_PACK_DATA_DIR=str(data),
                PLATFORM_ARTIFACT_ROOT=str(artifacts),
            )
            self.assertTrue(result["ok"])
            self.assertFalse((data / "probe").exists())
            self.assertFalse((artifacts / "probe").exists())
            self.assertTrue(result["offlineIsolation"]["temporaryDataRemoved"])

    def test_caught_node_network_attempt_still_fails_gate(self):
        with TemporaryDirectory() as directory:
            result = self.run_node(
                "const assert=require('node:assert/strict');"
                "assert.throws(()=>require('node:net').connect({host:'127.0.0.1',port:9}),/离线/);",
                Path(directory),
            )
        self.assertFalse(result["ok"])
        self.assertEqual(result["nodeExitCode"], 0)
        self.assertEqual(result["blockedConnectionAttempts"], 1)

    def test_node_child_with_empty_env_keeps_network_and_data_guards(self):
        import json

        with TemporaryDirectory() as directory:
            root = Path(directory)
            child = (
                "const assert=require('node:assert/strict');const fs=require('node:fs');const path=require('node:path');"
                "assert.equal(process.env.PLATFORM_ENV_FILE,'/dev/null');"
                "fs.writeFileSync(path.join(process.env.PLATFORM_PACK_DATA_DIR,'child'),'synthetic');"
                "assert.throws(()=>require('node:net').connect({host:'127.0.0.1',port:9}),/离线/);"
            )
            code = (
                "const assert=require('node:assert/strict');const cp=require('node:child_process');"
                "const child=cp.spawnSync(process.execPath,['-e'," + json.dumps(child) + "],{env:{},encoding:'utf8'});"
                "assert.equal(child.status,0,child.stderr);"
            )
            result = self.run_node(code, root)
        self.assertFalse(result["ok"])
        self.assertEqual(result["blockedConnectionAttempts"], 1)
        self.assertEqual(result["nodeExitCode"], 0)

    def test_python_spawned_by_node_keeps_guard_with_empty_env(self):
        import json

        with TemporaryDirectory() as directory:
            child = (
                "import os,socket; assert os.environ['PLATFORM_ENV_FILE']=='/dev/null'\n"
                "try: socket.socket().connect(('127.0.0.1',9))\n"
                "except AssertionError: pass\n"
                "else: raise AssertionError('missing offline guard')\n"
            )
            code = (
                "const assert=require('node:assert/strict');const cp=require('node:child_process');"
                "const child=cp.spawnSync("
                + json.dumps(sys.executable)
                + ",['-c',"
                + json.dumps(child)
                + "],{env:{},encoding:'utf8'});"
                "assert.equal(child.status,0,child.stderr);"
            )
            result = self.run_node(code, Path(directory))
        self.assertFalse(result["ok"])
        self.assertEqual(result["blockedConnectionAttempts"], 1)
        self.assertEqual(result["nodeExitCode"], 0)

    def test_node_cannot_read_parent_env_or_write_protected_source_fixture(self):
        import json

        with TemporaryDirectory() as directory:
            root = Path(directory)
            env_file, source = root / "parent.env", root / "source.txt"
            env_file.write_text("SYNTHETIC=synthetic-offline-value")
            source.write_text("original")
            code = (
                "const assert=require('node:assert/strict');const fs=require('node:fs');"
                "assert.throws(()=>fs.readFileSync(" + json.dumps(str(env_file)) + "),/离线/);"
                "assert.throws(()=>fs.writeFileSync(" + json.dumps(str(source)) + ",'changed'),/离线/);"
            )
            result = self.run_node(code, root, PLATFORM_ENV_FILE=str(env_file))
            self.assertEqual(source.read_text(), "original")
        self.assertFalse(result["ok"])
        self.assertEqual(result["blockedFilesystemAttempts"], 2)
        self.assertEqual(result["nodeExitCode"], 0)

    def test_fresh_python_worker_and_descendant_do_not_inherit_parent_secret(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests/test_probe.py").write_text(
                "import os, subprocess, sys, unittest\n"
                "class Probe(unittest.TestCase):\n"
                " def test_env(self):\n"
                "  self.assertNotIn('EXAMPLE_PROJECT_SYNTHETIC_PARENT_SECRET',os.environ)\n"
                "  self.assertEqual(os.environ['PLATFORM_ENV_FILE'],'/dev/null')\n"
                "  child=subprocess.run([sys.executable,'-c',\"import os; assert 'EXAMPLE_PROJECT_SYNTHETIC_PARENT_SECRET' not in os.environ; assert os.environ['PLATFORM_ENV_FILE']=='/dev/null'\"],capture_output=True,text=True)\n"
                "  self.assertEqual(child.returncode,0,child.stderr)\n"
            )
            plan = {
                "groups": [],
                "python": ["test_probe"],
                "javascript": [],
                "unmappedSources": [],
                "sourceMapping": {},
                "businessCasesExecuted": 0,
            }
            with (
                patch.object(gate, "ROOT", root),
                patch.dict(os.environ, EXAMPLE_PROJECT_SYNTHETIC_PARENT_SECRET="synthetic-parent"),
            ):
                result = gate.execute_plan(plan)
        self.assertTrue(result["ok"])
        self.assertEqual(result["testsRun"], 1)

    def run_python(self, root, sources, loopback=()):
        (root / "tests").mkdir(exist_ok=True)
        for name, code in sources.items():
            (root / "tests" / (name + ".py")).write_text(code)
        plan = {
            "groups": [],
            "python": sorted(sources),
            "javascript": [],
            "loopback": list(loopback),
            "unmappedSources": [],
            "sourceMapping": {},
            "businessCasesExecuted": 0,
        }
        with patch.object(gate, "ROOT", root):
            return gate.execute_plan(plan)

    LOOPBACK_PROBE = (
        "import os, socket, threading, unittest, urllib.request, http.server\n"
        "BLOCKED = os.environ.get('PLATFORM_OFFLINE_CONTEXT') and os.environ.get('PLATFORM_OFFLINE_LOOPBACK') != '1'\n"
        "@unittest.skipIf(BLOCKED, 'loopback phase only')\n"
        "class Loopback(unittest.TestCase):\n"
        " def test_own_service(self):\n"
        "  httpd = http.server.HTTPServer(('127.0.0.1', 0), http.server.SimpleHTTPRequestHandler)\n"
        "  threading.Thread(target=httpd.serve_forever, daemon=True).start()\n"
        "  try:\n"
        "   opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
        "   with opener.open('http://127.0.0.1:%d/' % httpd.server_address[1], timeout=5) as response:\n"
        "    self.assertEqual(response.status, 200)\n"
        "  finally:\n"
        "   httpd.shutdown(); httpd.server_close()\n"
        " def test_external_address_stays_blocked(self):\n"
        "  with self.assertRaises((AssertionError, OSError)):\n"
        "   socket.create_connection(('192.0.2.1', 80), timeout=1)\n"
        "  with self.assertRaises((AssertionError, OSError)):\n"
        "   socket.getaddrinfo('example.invalid', 80)\n"
    )

    @NEEDS_LOOPBACK
    def test_registered_loopback_tests_run_in_second_phase_with_only_loopback_network(self):
        with TemporaryDirectory() as directory:
            result = self.run_python(Path(directory), {"test_probe": self.LOOPBACK_PROBE}, ["test_probe.Loopback"])
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["loopbackPhase"]["testsRun"], 2)
        self.assertEqual(result["loopbackPhase"]["skipped"], 0)
        self.assertEqual(result["unresolvedSkips"], [])
        # The caught external attempts are still recorded, so the gate does not pass silently.
        self.assertGreaterEqual(result["blockedConnectionAttempts"], 2)
        self.assertFalse(result["ok"])

    @NEEDS_LOOPBACK
    def test_loopback_phase_passes_only_with_loopback_traffic_and_reports_failures(self):
        own_only = self.LOOPBACK_PROBE.split(" def test_external_address_stays_blocked")[0]
        failing = own_only + " def test_broken(self):\n  self.fail('synthetic loopback failure')\n"
        with TemporaryDirectory() as directory:
            passed = self.run_python(Path(directory), {"test_probe": own_only}, ["test_probe.Loopback"])
        with TemporaryDirectory() as directory:
            failed = self.run_python(Path(directory), {"test_probe": failing}, ["test_probe.Loopback"])
        self.assertTrue(passed["ok"], passed)
        self.assertEqual(passed["blockedConnectionAttempts"], 0)
        self.assertEqual(passed["loopbackPhase"]["testsRun"], 1)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["loopbackPhase"]["failures"], 1)

    def test_unregistered_skip_stays_visible_and_strict_phase_blocks_loopback(self):
        with TemporaryDirectory() as directory:
            result = self.run_python(Path(directory), {"test_probe": self.LOOPBACK_PROBE})
        self.assertIsNone(result["loopbackPhase"])
        self.assertEqual(
            sorted(item["id"] for item in result["unresolvedSkips"]),
            ["test_probe.Loopback.test_external_address_stays_blocked", "test_probe.Loopback.test_own_service"],
        )
        with TemporaryDirectory() as directory:
            result = self.run_python(
                Path(directory),
                {
                    "test_probe": "import socket, unittest\n"
                    "class Strict(unittest.TestCase):\n"
                    " def test_loopback_blocked(self):\n"
                    "  with self.assertRaises((AssertionError, OSError)):\n"
                    "   socket.create_connection(('127.0.0.1', 9), timeout=1)\n"
                },
            )
        self.assertGreaterEqual(result["blockedConnectionAttempts"], 1)
        self.assertFalse(result["ok"])

    def test_loopback_children_keep_phase_and_env_selector_only_there(self):
        import offline_runtime

        with TemporaryDirectory() as directory:
            context_path = Path(directory) / "context.json"
            context = {
                "startup_dir": directory,
                "scripts": directory,
                "node_guard": directory + "/guard.cjs",
                "directory": directory,
                "protected_roots": [str(ROOT)],
            }
            context_path.write_text(json.dumps(context))
            base = {"PLATFORM_OFFLINE_CONTEXT": str(context_path), "PYTHONDONTWRITEBYTECODE": "1"}
            supplied = {"PLATFORM_ENV_FILE": ".env.synthetic_launch", "PLATFORM_OFFLINE_LOOPBACK": "1"}
            with patch.dict(os.environ, base):
                strict = offline_runtime.child_environment(supplied, context)
            with patch.dict(os.environ, {**base, "PLATFORM_OFFLINE_LOOPBACK": "1"}):
                loopback = offline_runtime.child_environment({"PLATFORM_ENV_FILE": ".env.synthetic_launch"}, context)
                nested = offline_runtime.child_environment({"PLATFORM_OFFLINE_LOOPBACK": "0"}, context)
        self.assertEqual(strict["PLATFORM_ENV_FILE"], "/dev/null")
        self.assertNotIn("PLATFORM_OFFLINE_LOOPBACK", strict)
        self.assertEqual(loopback["PLATFORM_ENV_FILE"], ".env.synthetic_launch")
        self.assertEqual(loopback["PLATFORM_OFFLINE_LOOPBACK"], "1")
        self.assertNotIn("PLATFORM_OFFLINE_LOOPBACK", nested)

    def test_loopback_profile_denies_real_env_files_and_allows_only_localhost(self):
        import offline_process

        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (".env.example", ".env.local", ".env.synthetic_real"):
                (root / name).write_text("SYNTHETIC=1")
            reads = offline_process.loopback_env_reads([str(root)])
            rules = offline_process.sandbox_rules([str(root)], reads, loopback=True)
            strict = offline_process.sandbox_rules([str(root)], [])
        self.assertEqual([Path(item).name for item in reads], [".env.local", ".env.synthetic_real"])
        self.assertIn('(allow network* (remote ip "localhost:*"))', rules)
        self.assertNotIn("allow network", strict)

    def test_child_of_another_platform_copy_imports_its_own_code(self):
        import offline_runtime

        with TemporaryDirectory() as directory:
            copy = Path(directory).resolve() / "release/platform"
            (copy / "test-platform").mkdir(parents=True)
            (copy / "scripts").mkdir()
            script = copy / "test-platform/server.py"
            script.write_text("")
            with patch.object(sys, "argv", [str(script)]):
                self.assertEqual(offline_runtime.platform_root_for(ROOT), copy)
            with patch.object(sys, "argv", ["-c"]):
                self.assertEqual(offline_runtime.platform_root_for(ROOT), ROOT)
            with patch.object(sys, "argv", [str(ROOT / "scripts/offline_test_worker.py")]):
                self.assertEqual(offline_runtime.platform_root_for(ROOT), ROOT.resolve())

    def test_unavailable_native_backend_cannot_be_reported_as_passing(self):
        with (
            TemporaryDirectory() as directory,
            patch("offline_process.system_command", side_effect=ValueError("[incomplete] synthetic unavailable")),
        ):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                self.run_node('throw new Error("should not execute")', Path(directory))


if __name__ == "__main__":
    unittest.main()
