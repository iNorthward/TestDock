import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import _platform_paths
import candidate_rules as rules
import contract_element_inventory as inv
import coverage_scorecard as score
import gen_live_series_candidates as live
from candidate_inputs import iter_openapi_operations
from insights_actions import build_action_sections

OAS = Path(__file__).parent / "fixtures" / "coverage_trust_oas.json"


def response(schema):
    return {"responses": {"201": {"content": {"application/json": {"schema": schema}}}}}


def by_kind(result):
    return {c["kind"]: c for c in result["candidates"]}


class LiveCandidateTests(unittest.TestCase):
    def setUp(self):
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)
        self.addCleanup(rules.use_contract_source, {})
        document = json.loads(OAS.read_text())
        operations = list(iter_openapi_operations(document))
        self.reads = live.read_index(operations)
        self.ops = {(m, p): spec for m, p, spec in operations}

    def test_all_write_methods_templates_and_same_resource_read_back(self):
        for (method, path), spec in self.ops.items():
            result = live.derive_for_op(method, path, spec, {}, self.reads)
            if method == "GET":
                self.assertIsNone(result)
                continue
            cs = by_kind(result)
            self.assertTrue(
                all(c["mode"] == "live" and c["series"] == "LIVE" and c["incompleteWhen"] for c in cs.values())
            )
            self.assertEqual((cs["write_persisted_db"]["sample"], cs["write_persisted_db"]["tier"]), ("db", "confirm"))
            success = cs["write_success"]
            self.assertIn(f"{method} {path}|operation|success", success["elements"])
            if path == "/v1/uploads":
                self.assertFalse(success["requestComplete"])
                self.assertIn("form.file", " ".join(success["inputGaps"]))
                self.assertIn("未找到", " ".join(success["inputGaps"]))
                self.assertNotIn("write_read_back", cs)
                continue
            self.assertTrue(success["requestComplete"])
            if method != "DELETE":
                self.assertEqual(success["request"]["body"], {"enabled": False, "lines": [{"sku": "A"}]})
            if "{id}" in path:
                self.assertEqual(success["request"]["parameters"]["path"]["id"], 1)
            read = cs["write_read_back"]
            self.assertEqual(read["readTarget"], {"endpoint": "GET /v1/items/{id}", "kind": "detail"})
            self.assertEqual(read["tier"], "confirm")
            self.assertIn("/v1/items", read["confirmation"])
            self.assertEqual("delete_then_not_found" in cs, method == "DELETE")

    def test_partial_template_preserves_raw_values_and_reports_fields(self):
        sample = {
            "type": "object",
            "required": ["count", "flag", "empty", "maybe", "id", "missing"],
            "properties": {
                "count": {"type": "integer", "example": 0},
                "flag": {"type": "boolean", "example": False},
                "empty": {"type": "string", "example": ""},
                "maybe": {"type": ["string", "null"], "example": None},
                "id": {"type": "string", "readOnly": True},
                "missing": {"type": "string", "enum": ["not-an-example"]},
            },
        }
        spec = {
            "requestBody": {"content": {"application/json": {"schema": sample}}},
            "parameters": [
                {"in": "query", "name": "limit", "required": True, "schema": {"type": "integer"}, "example": True}
            ],
            **response({"type": "boolean"}),
        }
        success = by_kind(live.derive_for_op("POST", "/things", spec, {}))["write_success"]
        self.assertEqual(success["request"]["body"], {"count": 0, "flag": False, "empty": "", "maybe": None})
        self.assertIs(type(success["request"]["body"]["count"]), int)
        self.assertIs(success["request"]["body"]["flag"], False)
        self.assertFalse(success["requestComplete"])
        self.assertIn("body.missing", " ".join(success["inputGaps"]))
        self.assertIn("query.limit", " ".join(success["inputGaps"]))

    def test_media_examples_and_constraints_select_valid_values(self):
        schema = {
            "type": "object",
            "required": ["tag"],
            "properties": {"tag": {"type": "string", "minLength": 1, "pattern": "^OK$", "enum": ["OK"]}},
        }
        media = {"schema": schema, "examples": {"bad": {"value": {"tag": False}}, "good": {"value": {"tag": "OK"}}}}
        request, missing = live.request_template(
            {
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"type": "integer", "minimum": 2, "example": 0}},
                        "application/x-www-form-urlencoded": media,
                    }
                }
            }
        )
        self.assertEqual(
            (request["mediaType"], request["body"], missing), ("application/x-www-form-urlencoded", {"tag": "OK"}, {})
        )
        for schema in (
            {"type": "array", "uniqueItems": True, "example": [1, 1]},
            {"type": "string", "format": "uuid", "example": "x"},
            {"type": "number", "multipleOf": 0.5, "example": 0.2},
        ):
            with self.subTest(schema=schema):
                _, gaps = live.request_template({"requestBody": {"content": {"application/json": {"schema": schema}}}})
                self.assertIn("body", gaps)

    def test_response_reuses_field_contract_and_keeps_per_element_gaps(self):
        spec = response(
            {
                "type": "object",
                "required": ["status"],
                "properties": {"status": {"type": "string", "enum": ["ok"]}, "amount": {"type": "number"}},
            }
        )
        c = by_kind(live.derive_for_op("PATCH", "/items/{id}", spec, {}))["write_response_contract"]
        kinds = {x["kind"] for x in c["contracts"]}
        self.assertTrue({"raw_response_object", "enum_field_contract", "wire_profile_gap"} <= kinds)
        self.assertIn("PATCH /items/{id}|response.201.status|enum", c["elements"])
        self.assertIn("PATCH /items/{id}|response.201.amount|type", c["gapElements"])
        self.assertNotIn("PATCH /items/{id}|response.201.status|required", c["gapElements"])
        self.assertEqual(c["successStatuses"], ["201"])

    def test_read_post_exclusion_ambiguous_paths_and_delete_with_list(self):
        rules.use_profile(rules.build_profile([{"read_post_paths": ["/search$"], "exclude_paths": ["/private"]}]))
        self.assertIsNone(live.derive_for_op("POST", "/items/search", {}, {}))
        self.assertIsNone(live.derive_for_op("DELETE", "/private", {}, {}))
        reads = live.read_index([("GET", "/items/{id}", {}), ("GET", "/items/{code}", {}), ("GET", "/other/{id}", {})])
        op = live.derive_for_op("DELETE", "/items", {"responses": {"204": {}}}, {}, reads)
        self.assertNotIn("delete_then_not_found", by_kind(op))
        self.assertIn("多个", " ".join(op["inputGaps"]))
        reads = live.read_index([("POST", "/items/search", {})])
        cs = by_kind(live.derive_for_op("DELETE", "/items/{id}", {}, {}, reads))
        self.assertEqual(cs["write_read_back"]["readTarget"]["endpoint"], "POST /items/search")
        self.assertIn("完整列表", cs["delete_then_not_found"]["expect"])

    def test_cli_scorecard_and_case_links(self):
        with patch.object(live, "LOCAL_OAS", OAS), contextlib.redirect_stdout(io.StringIO()) as out:
            live.main(["--prefix", "/v1/uploads", "--json"])
        self.assertEqual([o["endpoint"] for o in json.loads(out.getvalue())], ["POST /v1/uploads"])
        key = "DELETE /v1/items/{id}|write_success"
        with (
            patch.object(inv.gen_e, "LOCAL_OAS", OAS),
            patch.object(score, "collect_covers", return_value={"R": {key}}),
        ):
            card = score.build_scorecard("", False)
        self.assertEqual((card["LIVE"]["expectedEndpoints"], card["LIVE"]["kindRealized"]), (5, 1))
        self.assertEqual(score._series_bucket("X-LIVE-1"), "LIVE")
        groups = build_action_sections({}, card, [], {})["candidates"]["groups"]
        self.assertIn("LIVE", [g["series"] for g in groups])
        self.assertGreater(card["contractElements"]["implemented"], 0)
