"""resources/pack.schema.json and the registry describe the same manifest."""

from __future__ import annotations

import ast
import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths
import create_project_pack
import gen_pack_manifest_reference
import manifest_schema
import pack_registry
import platform_capabilities
import project_doctor
from trust_kit import hooks

ROOT = Path(__file__).resolve().parents[1]
# Keys the registry adds to a loaded Pack; they are not manifest fields.
RUNTIME_KEYS = {"root", "manifest_path"}
MANIFEST_READERS = (
    "test-platform/pack_registry.py",
    "test-platform/resource_pool_config.py",
    "platform_capabilities.py",
    "platform_protocol.py",
    "test-platform/trust_kit/hooks.py",
)


def fields_read(source):
    """String keys looked up on a variable named pack or manifest."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        subject, key = None, None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
        ):
            subject, key = node.func.value, node.args[0]
        elif isinstance(node, ast.Subscript):
            subject, key = node.value, node.slice
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            subject, key = node.comparators[0], node.left
        if (
            isinstance(subject, ast.Name)
            and subject.id in ("pack", "manifest")
            and isinstance(key, ast.Constant)
            and isinstance(key.value, str)
        ):
            found.add(key.value)
    return found


def platform_copy(directory):
    root = Path(directory).resolve() / "platform"
    for folder in ("test-platform", "examples", "resources", "scripts"):
        shutil.copytree(ROOT / folder, root / folder, ignore=shutil.ignore_patterns("__pycache__"))
    for name in (
        "platform_config.py",
        "platform_paths.py",
        "timezone_config.py",
        "platform_protocol.py",
        "platform_capabilities.py",
    ):
        shutil.copyfile(ROOT / name, root / name)
    return root


class SchemaShapeTests(unittest.TestCase):
    def setUp(self):
        self.schema = manifest_schema.load_schema()

    def test_every_field_is_described(self):
        for name, child in self.schema["properties"].items():
            with self.subTest(name):
                self.assertTrue(child.get("description", "").strip())

    def test_registry_reads_no_field_the_schema_omits(self):
        read = set()
        for relative in MANIFEST_READERS:
            read |= fields_read((ROOT / relative).read_text(encoding="utf-8"))
        self.assertEqual(read - RUNTIME_KEYS - set(self.schema["properties"]), set())

    def test_schema_documents_no_field_the_platform_never_reads(self):
        sources = "\n".join(
            path.read_text(encoding="utf-8")
            for folder in ("test-platform", "test-platform/trust_kit", "scripts", "")
            for path in (ROOT / folder).glob("*.py")
        )
        literals = {
            node.value
            for node in ast.walk(ast.parse(sources))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        self.assertEqual(set(self.schema["properties"]) - {"$schema"} - literals, set())

    def test_enumerations_follow_the_code(self):
        items = self.schema["properties"]["capability_adoption"]["properties"]["items"]
        entry = items["additionalProperties"]["properties"]
        self.assertEqual(items["propertyNames"]["enum"], list(platform_capabilities.CAPABILITIES))
        self.assertEqual(set(entry["mode"]["enum"]), set(platform_capabilities.MODES))
        self.assertEqual(set(entry["required_scope"]["enum"]), set(platform_capabilities.SCOPES))
        self.assertEqual(
            set(self.schema["properties"]["diagnostic_capabilities"]["items"]["enum"]),
            pack_registry.DIAGNOSTIC_CAPABILITIES,
        )

    def test_generated_reference_is_current(self):
        reference = gen_pack_manifest_reference.REFERENCE.read_text(encoding="utf-8")
        self.assertEqual(reference, gen_pack_manifest_reference.render())
        for name in self.schema["properties"]:
            if name != "$schema":
                self.assertIn(f"| `{name}` |", reference)


class ValidatorTests(unittest.TestCase):
    def check(self, value, schema):
        return manifest_schema._errors(value, schema, schema, "value")

    def test_json_true_is_not_a_number_and_one_is_not_a_boolean(self):
        self.assertTrue(self.check(True, {"type": "number"}))
        self.assertTrue(self.check(1, {"type": "boolean"}))
        self.assertTrue(self.check(True, {"const": 1}))
        self.assertFalse(self.check(1, {"const": 1}))

    def test_recursion_alternatives_uniqueness_and_bounds(self):
        tree = {
            "$defs": {
                "node": {
                    "type": "object",
                    "required": ["id"],
                    "properties": {"children": {"type": "array", "items": {"$ref": "#/$defs/node"}}},
                }
            },
            "$ref": "#/$defs/node",
        }
        self.assertFalse(manifest_schema._errors({"id": "a", "children": [{"id": "b"}]}, tree, tree, "tree"))
        self.assertTrue(manifest_schema._errors({"id": "a", "children": [{}]}, tree, tree, "tree"))
        either = {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
        self.assertFalse(self.check("a", either))
        self.assertFalse(self.check(["a"], either))
        self.assertTrue(self.check([1], either))
        self.assertTrue(self.check(["a", "a"], {"type": "array", "uniqueItems": True}))
        self.assertTrue(self.check(0, {"type": "number", "exclusiveMinimum": 0}))
        self.assertTrue(self.check(3601, {"type": "number", "maximum": 3600}))

    def test_an_unknown_keyword_is_an_error_not_a_silent_pass(self):
        with self.assertRaisesRegex(ValueError, "unsupported schema keyword"):
            self.check("a", {"format": "uri"})


class AgreementTests(unittest.TestCase):
    """Whatever the generator writes fits the schema; what the registry rejects, the schema flags too."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = platform_copy(cls.directory.name)
        recipe = cls.root / "examples/http_pack_template/contract.example.json"
        with patch.dict("os.environ"):
            __import__("os").environ.pop("PLATFORM_PACKS_ROOT", None)
            create_project_pack.create("plain_app", "离线项目", 18951, root=cls.root)
            create_project_pack.create("http_app", "HTTP 项目", 18952, root=cls.root, contract_file=recipe)

    def manifest(self, pack_id="plain_app"):
        return json.loads((self.root / "packs" / pack_id / "pack.json").read_text(encoding="utf-8"))

    def registry_error(self, manifest, pack_id="plain_app"):
        path = self.root / "packs" / pack_id / "pack.json"
        with patch.object(pack_registry, "REPO_ROOT", self.root), patch.dict("os.environ"):
            __import__("os").environ.pop("PLATFORM_PACKS_ROOT", None)
            try:
                pack_registry._validate_manifest(copy.deepcopy(manifest), path)
            except (RuntimeError, ValueError) as error:
                return str(error)
        return None

    def test_shipped_and_generated_manifests_fit_the_schema(self):
        samples = {
            "demo": json.loads((ROOT / "examples/demo_pack/pack.json").read_text(encoding="utf-8")),
            "offline": self.manifest("plain_app"),
            "http": self.manifest("http_app"),
            "flow": json.loads((ROOT / "examples/flow_steps/packs/flow_demo/pack.json").read_text(encoding="utf-8")),
        }
        for label, manifest in samples.items():
            with self.subTest(label):
                self.assertEqual(manifest_schema.validate(manifest), [])
                self.assertEqual(manifest_schema.unknown_fields(manifest), [])
        self.assertEqual(self.manifest()["$schema"], "../../resources/pack.schema.json")
        self.assertIsNone(self.registry_error(self.manifest()))
        self.assertIsNone(self.registry_error(self.manifest("http_app"), "http_app"))

    def test_trust_hooks_follow_the_loader(self):
        fields = manifest_schema.load_schema()["properties"]["trust_kit"]["properties"]
        self.assertEqual(tuple(fields), hooks.NAMES)
        for declared in ({"proof": "packs.plain_app.trust"}, {"proof": 1}, {"other": "packs.plain_app.trust:host"}, []):
            with self.subTest(declared=declared):
                manifest = {**self.manifest(), "trust_kit": declared}
                self.assertTrue(manifest_schema.validate(manifest), "schema accepted it")
                with self.assertRaises(ValueError):
                    hooks.load(manifest, "proof")

    def test_registry_rejections_are_also_schema_findings(self):
        def changed(**fields):
            return {**self.manifest(), **fields}

        adoption = self.manifest()["capability_adoption"]
        cases = {
            "default must be a boolean": changed(default="yes"),
            "case_dirs must be an array": changed(case_dirs="packs/plain_app/cases"),
            "platform_api takes no extra key": changed(platform_api={"min": "1.1", "max_exclusive": "2.0", "level": 3}),
            "platform_api versions are major.minor": changed(platform_api={"min": "1", "max_exclusive": "2.0"}),
            "diagnostic capability must be known": changed(diagnostic_capabilities=["tracing"]),
            "isolated timeout must be positive": changed(execution_policy={"case_timeout_seconds": 0}),
            "isolated timeout has a ceiling": changed(execution_policy={"case_timeout_seconds": 3601}),
            "isolated timeout is not a boolean": changed(execution_policy={"case_timeout_seconds": True}),
            "execution_policy takes no extra key": changed(execution_policy={"retries": 2}),
            "selector cannot be a default": changed(config_defaults={"PLATFORM_PACKS": "other"}),
            "default values are strings": changed(config_defaults={"PLATFORM_PANEL_PORT": 18951}),
            "environment names are upper case": changed(required_environment=["service_token"]),
            "navigation nodes need a name": changed(navigation=[{"id": "demo"}]),
            "bootstrap is module:function": changed(bootstrap="packs.plain_app.install"),
            "catalog_policy takes no extra key": changed(catalog_policy={"naming": "strict"}),
            "adoption format version is 1": changed(capability_adoption={**adoption, "version": 2}),
            "adoption capability must be known": changed(
                capability_adoption={"version": 1, "items": {"telemetry": {"required": False}}}
            ),
            "resource category id is lower snake case": changed(
                resource_pool={"enabled": True, "categories": [{"id": "Device"}]}
            ),
            "resource storage must be known": changed(
                resource_pool={"enabled": True, "categories": [{"id": "device", "storage": "queue"}]}
            ),
            "panel service is a module path": changed(panel_services={"history": "run history"}),
            "contract source is a config key": changed(execution_contract_sources={"http": "http contract"}),
            "cli tool is a module path": changed(cli_tools={"audit": "packs/plain_app/audit.py"}),
        }
        for label, manifest in cases.items():
            with self.subTest(label):
                self.assertIsNotNone(self.registry_error(manifest), "registry accepted it")
                self.assertTrue(manifest_schema.validate(manifest), "schema accepted it")

    def test_doctor_names_a_misspelled_field_without_blocking(self):
        path = self.root / "packs/plain_app/pack.json"
        original = path.read_text(encoding="utf-8")
        self.addCleanup(path.write_text, original, encoding="utf-8")
        path.write_text(json.dumps({**json.loads(original), "requierd_environment": ["TOKEN"]}), encoding="utf-8")
        with patch.dict("os.environ"):
            __import__("os").environ.pop("PLATFORM_PACKS_ROOT", None)
            report = project_doctor.diagnose("plain_app", root=self.root, mock_case="PLAIN_APP-R01")
        check = next(item for item in report["checks"] if item["name"] == "manifest-fields")
        self.assertEqual(check["status"], "warning")
        self.assertIn("requierd_environment", check["detail"])
        self.assertEqual(report["status"], "ready", report["checks"])


if __name__ == "__main__":
    unittest.main()
