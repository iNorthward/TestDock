"""wire_type_profile: OAS/sample evidence, suggestions, conflicts, and the R wire candidates."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _platform_paths
import candidate_rules as rules
import gen_r_series_candidates as gen_r
import wire_profile as wp
import wire_type_profile as tool

ROOT = Path(__file__).resolve().parents[1]


def envelope(data):
    return {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "code": {"type": "integer"},
            "msg": {"type": "string"},
            "data": data,
        },
    }


ROW = {
    "type": "object",
    "required": ["id", "amount"],
    "properties": {
        "id": {"type": "integer", "format": "int64"},
        "amount": {"type": "number"},
        "name": {"type": "string"},
        "createTime": {"type": "string", "format": "date-time"},
        "status": {"type": "integer", "format": "int32", "enum": [1, 2]},
    },
}


def document():
    page = envelope(
        {
            "type": "object",
            "properties": {"records": {"type": "array", "items": ROW}, "total": {"type": "integer", "format": "int64"}},
        }
    )
    detail = envelope({"type": "object", "properties": {"id": {"type": "string"}, "amount": {"type": "number"}}})
    return {
        "openapi": "3.0.0",
        "paths": {
            "/v1/items": {
                "get": {
                    "parameters": [{"name": "current", "in": "query", "schema": {"type": "integer"}}],
                    "responses": {"200": {"content": {"application/json": {"schema": page}}}},
                }
            },
            "/v1/items/{id}": {"get": {"responses": {"200": {"content": {"application/json": {"schema": detail}}}}}},
            "/v1/items/create": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": {"amount": {"type": "number"}}}
                            }
                        }
                    },
                    "responses": {"200": {"content": {"application/json": {"schema": envelope({"type": "boolean"})}}}},
                }
            },
        },
    }


def ops(doc):
    from candidate_inputs import iter_openapi_operations

    return {f"{method} {path}": spec for method, path, spec in iter_openapi_operations(doc)}


def rule(**fields):
    return {"direction": "response", "empty": [], "evidence": "单测", **fields}


class OasWalkTests(unittest.TestCase):
    def test_fields_cover_nested_paths_and_attention_uses_type_and_format_only(self):
        fields = {(item["operation"], item["direction"], item["path"]): item for item in tool.oas_fields(document())}
        row = fields[("GET /v1/items", "response", "data.records[].id")]
        self.assertTrue(row["required"])
        self.assertIn("int64", row["attention"])
        self.assertIn("小数", fields[("GET /v1/items", "response", "data.records[].amount")]["attention"])
        self.assertIn("时间", fields[("GET /v1/items", "response", "data.records[].createTime")]["attention"])
        self.assertIn("format", fields[("GET /v1/items", "response", "code")]["attention"])
        # 字段名叫 id 但 OAS 是 string：不因为名字就要求确认
        self.assertIsNone(fields[("GET /v1/items/{id}", "response", "data.id")]["attention"])
        self.assertIsNone(fields[("GET /v1/items", "response", "data.records[].status")]["attention"])
        self.assertIn(("POST /v1/items/create", "request", "amount"), fields)

    def test_numeric_string_formats_and_unions_need_confirmation(self):
        self.assertIsNotNone(tool.wire_attention({"type": "string", "format": "decimal"}))
        self.assertIsNotNone(tool.wire_attention({"oneOf": [{"type": "string"}, {"type": "integer"}]}))
        self.assertIsNone(tool.wire_attention({"type": "string"}))


class SuggestTests(unittest.TestCase):
    def analyse(self, samples, declaration=None):
        profile = wp.build_wire_profile(declaration) if declaration else None
        return tool.analyse(document(), profile, samples)

    def sample(self, op, body):
        return (op, body, "inline")

    def test_value_classes_are_raw_syntax_evidence(self):
        from json_wire_types import lossless_json_loads

        decoded = lossless_json_loads('[1, 1.50, "1", "1.5", "1e3", "", "x", true, null]')
        self.assertEqual(
            [tool.value_class(value) for value in decoded],
            [
                "integer",
                "number",
                "string-int",
                "string-decimal",
                "string-exp",
                "string-empty",
                "string",
                "boolean",
                "null",
            ],
        )

    def test_suggestions_follow_samples_and_oas_together(self):
        page = {
            "code": 0,
            "data": {
                "total": "2",
                "records": [
                    {"id": "9007199254740993", "amount": "1.50", "name": "a", "status": 1},
                    {"id": "2", "amount": None, "status": 2},
                ],
            },
        }
        detail = {"code": 0, "data": {"id": "5", "amount": "3.00"}}
        report = self.analyse([self.sample("GET /v1/items", page), self.sample("GET /v1/items/{id}", detail)])
        suggested = report["suggestedRules"]
        by_field = {
            (tuple(item.get("operations", [])), item.get("field") or item.get("name")): item for item in suggested
        }
        record_id = by_field[(("GET /v1/items",), "data.records[].id")]
        self.assertEqual(record_id["wire"], "int64_string")
        self.assertEqual(record_id["empty"], [])
        self.assertTrue(record_id["evidence"].startswith("待核实"))
        # detail 的 id 在 OAS 是 string：只建议 json_string，不因字段名升级成 int64_string
        self.assertEqual(by_field[(("GET /v1/items/{id}",), "data.id")]["wire"], "json_string")
        self.assertEqual(by_field[(("GET /v1/items",), "data.records[].amount")]["empty"], ["null"])
        # 同名字段 code 在两个接口建议一致 → 一条 name 规则
        self.assertEqual(by_field[((), "^code$")]["wire"], "json_integer")
        self.assertEqual(by_field[(("GET /v1/items",), "data.records[].name")]["empty"], ["absent"])
        types = {(item["type"], item.get("path") or item.get("key")) for item in report["conflicts"]}
        self.assertIn(("oas_sample_mismatch", "data.records[].id"), types)
        self.assertIn(("oas_sample_mismatch", "data.total"), types)
        self.assertIn(("same_name_mismatch", "id"), types)

    def test_mixed_samples_are_reported_without_a_suggestion(self):
        page = {"code": 0, "data": {"records": [{"id": 1, "amount": 1}, {"id": "9007199254740993", "amount": 2}]}}
        report = self.analyse([self.sample("GET /v1/items", page)])
        self.assertTrue(
            any(item["type"] == "sample_mixed" and item["path"] == "data.records[].id" for item in report["conflicts"])
        )
        self.assertTrue(any(item["path"] == "data.records[].id" for item in report["unsuggested"]))
        self.assertFalse(any(item.get("field") == "data.records[].id" for item in report["suggestedRules"]))

    def test_time_text_needs_a_pack_rule(self):
        page = {"code": 0, "data": {"records": [{"id": "1", "amount": 1, "createTime": "2026-01-01 10:00:00"}]}}
        report = self.analyse([self.sample("GET /v1/items", page)])
        reasons = {item["path"]: item["reason"] for item in report["unsuggested"]}
        self.assertIn("Pack 注册", reasons["data.records[].createTime"])

    def test_profile_is_checked_against_samples_and_oas(self):
        declaration = {
            "rules": [
                rule(id="ids", name="^id$", wire="int64_string"),
                rule(id="amount", operations=["GET /v1/items"], field="data.records[].amount", wire="decimal_string"),
                rule(id="ghost", operations=["GET /v1/none"], field="x", wire="json_string"),
            ]
        }
        page = {"code": 0, "data": {"records": [{"id": 1, "amount": None}]}}
        report = self.analyse([self.sample("GET /v1/items", page)], declaration)
        notes = {(item["type"], item.get("ruleId")): item["note"] for item in report["conflicts"]}
        self.assertIn("不符合 int64_string", notes[("profile_sample_mismatch", "ids")])
        self.assertIn("null", notes[("profile_sample_mismatch", "amount")])
        self.assertIn(("profile_unmatched", "ghost"), notes)
        self.assertGreater(report["covered"], 0)
        self.assertFalse(any(item["path"] == "data.records[].amount" for item in report["needsConfirmation"]))

    def test_without_samples_nothing_is_guessed(self):
        report = self.analyse([])
        self.assertEqual(report["suggestedRules"], [])
        paths = {item["path"] for item in report["needsConfirmation"]}
        self.assertTrue({"data.records[].id", "data.records[].amount", "code"} <= paths)

    def test_sample_loading_validates_operation_and_shape(self):
        with tempfile.TemporaryDirectory() as directory:
            body = Path(directory) / "items.json"
            body.write_text('{"code": 0, "data": {"amount": 0.10}}', encoding="utf-8")
            samples = tool.load_samples([f"GET /v1/items={body}"], None)
            self.assertEqual(samples[0][1]["data"]["amount"].json_token, "0.10")
            folder = Path(directory) / "dir"
            folder.mkdir()
            (folder / "a.json").write_text(json.dumps({"operation": "GET /v1/items", "body": {}}), encoding="utf-8")
            self.assertEqual(len(tool.load_samples([], folder)), 1)
            (folder / "b.json").write_text(json.dumps({"body": {}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "operation"):
                tool.load_samples([], folder)
            for bad in (f"{body}", f"/v1/items={body}"):
                with self.assertRaises(ValueError):
                    tool.load_samples([bad], None)


class RCandidateTests(unittest.TestCase):
    def setUp(self):
        rules.use_profile(rules.build_profile([]))
        self.addCleanup(rules.use_profile, None)
        self.spec = ops(document())["GET /v1/items"]

    def kinds(self, result):
        return {item["kind"]: item for item in result["candidates"]}

    def test_without_profile_every_attention_field_is_an_input_gap(self):
        result = gen_r.derive_for_op("GET", "/v1/items", self.spec, {}, None)
        candidates = self.kinds(result)
        self.assertNotIn("wire_field_contract", candidates)
        gap = candidates["wire_profile_gap"]
        self.assertEqual(gap["tier"], "confirm")
        self.assertTrue(gap["uncertain"])
        self.assertIn("未声明 wire_profile", gap["confirmation"])
        self.assertTrue(any("data.records[].id" in item for item in gap["inputGaps"]))
        self.assertEqual(candidates["field_contract"]["tier"], "confirm")

    def test_declared_fields_become_mechanical_assertions(self):
        profile = wp.build_wire_profile(
            {
                "rules": [
                    rule(id="ids", name="^id$", wire="int64_string"),
                    rule(id="money", name="^amount$", wire="decimal_string", empty=["null"]),
                    rule(id="time", path="^/v1/", name="^createTime$", wire="epoch_millis"),
                    rule(id="ints", name="^(code|total)$", wire="json_integer"),
                ]
            }
        )
        result = gen_r.derive_for_op("GET", "/v1/items", self.spec, {}, profile)
        candidates = self.kinds(result)
        contract = candidates["wire_field_contract"]
        self.assertEqual(contract["tier"], "mechanical")
        self.assertEqual(contract["key"], "GET /v1/items|wire_field_contract")
        fields = {item["path"]: item for item in contract["wireFields"]}
        self.assertEqual(fields["data.records[].id"]["wire"], "int64_string")
        self.assertEqual(fields["data.records[].id"]["oasDeclared"], "integer/int64")
        self.assertEqual(fields["data.records[].amount"]["empty"], ["null"])
        self.assertNotIn("wire_profile_gap", candidates)
        # 行字段契约的线型待确认项都被画像覆盖，回到可直接落地
        field_contract = candidates["field_contract"]
        self.assertEqual(field_contract["tier"], "mechanical")
        self.assertNotIn("wirePolicyFields", field_contract)
        by_name = {item["name"]: item for item in field_contract["fields"]}
        self.assertEqual(by_name["id"]["wireProfile"]["ruleId"], "ids")

    def test_partial_profile_keeps_the_rest_as_gaps_and_conflicts_never_assert(self):
        profile = wp.build_wire_profile(
            {
                "rules": [
                    rule(id="ids", name="^id$", wire="int64_string"),
                    rule(id="a", name="^amount$", wire="decimal_string"),
                    rule(id="b", name="^am.*$", wire="json_number"),
                ]
            }
        )
        result = gen_r.derive_for_op("GET", "/v1/items", self.spec, {}, profile)
        candidates = self.kinds(result)
        gaps = {item["path"]: item["reason"] for item in candidates["wire_profile_gap"]["wireGaps"]}
        self.assertIn("同一优先级", gaps["data.records[].amount"])
        self.assertIn("data.records[].createTime", gaps)
        self.assertNotIn("data.records[].id", gaps)
        self.assertEqual(candidates["field_contract"]["wirePolicyFields"], ["amount", "createTime"])

    def test_spec_gaps_merge_with_wire_gaps(self):
        spec = json.loads(json.dumps(self.spec))
        spec[rules.UNRESOLVED_INPUTS_KEY] = ["入参 query 未解析"]
        result = gen_r.derive_for_op("GET", "/v1/items", spec, {}, None)
        gap = self.kinds(result)["wire_profile_gap"]
        self.assertIn("入参 query 未解析", gap["inputGaps"])
        self.assertTrue(any(item.startswith("线型未确认") for item in gap["inputGaps"]))

    def test_new_kinds_are_registered(self):
        self.assertEqual(rules.KIND_META["wire_field_contract"][0], "mechanical")
        self.assertEqual(rules.KIND_META["wire_profile_gap"][0], "confirm")


class CliTests(unittest.TestCase):
    def run_cli(self, directory, *arguments):
        oas = Path(directory) / "oas.json"
        oas.write_text(json.dumps(document()), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/wire_type_profile.py"), *arguments],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "PLATFORM_ENV_FILE": "/dev/null", "PLATFORM_OAS_BASELINE": str(oas)},
            timeout=60,
        )

    def test_suggest_reads_samples_and_reports_json(self):
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory) / "items.json"
            sample.write_text('{"code": 0, "data": {"records": [{"id": "1", "amount": "2.50"}]}}', encoding="utf-8")
            completed = self.run_cli(directory, "--suggest", "--json", "--sample", f"GET /v1/items={sample}")
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads(completed.stdout)
            wires = {item.get("field"): item["wire"] for item in report["suggestedRules"]}
            self.assertEqual(wires["data.records[].id"], "int64_string")
            completed = self.run_cli(directory, "--show")
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("未声明 wire_profile", completed.stdout)

    def test_bad_sample_argument_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as directory:
            completed = self.run_cli(directory, "--suggest", "--sample", "no-equals")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("--sample", completed.stderr)


if __name__ == "__main__":
    unittest.main()
