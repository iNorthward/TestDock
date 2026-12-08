"""离线契约盘点与跨阶段稳定键回归。"""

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

FIXTURES = Path(__file__).parent / "fixtures"
OAS = FIXTURES / "coverage_trust_oas.json"
BLIND_SPOTS = (
    "GET /v1/items|header.X-Batch|required",
    "GET /v1/items|cookie.view|enum",
    "PUT /v1/items/{id}|body.contact.email|format",
    "POST /v1/items|body.enabled|type",
    "PATCH /v1/items/{id}|body.lines[].sku|pattern",
    "POST /v1/uploads|form.file|required",
    "GET /v1/items|response.200.[].owner.level|enum",
)


class ContractInventoryTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads(OAS.read_text())
        self.addCleanup(rules.use_profile, None)
        self.addCleanup(rules.use_contract_source, {})
        rules.use_profile(rules.build_profile())

    def rows(self, document=None, prefix="", covers=()):
        plans = inv.plan_operations(document or self.document, prefix, schema_tables={})
        return inv.build_inventory(plans, set(covers))

    @staticmethod
    def indexed(result):
        return {item["id"]: item for op in result["operations"] for item in op["elements"]}

    def test_all_four_states_links_covers_and_waiver_reasons(self):
        waiver = "POST /v1/items|body.lines[].sku|pattern"
        self.document["paths"]["/v1/items"]["get"]["responses"]["500"] = {"description": "Unclassified"}
        self.document["paths"]["/v1/items"]["get"]["responses"]["503"] = {"description": "Uncovered"}
        rules.use_profile(
            rules.build_profile(
                [
                    {
                        "element_waivers": [
                            {"element": waiver, "reason": "由上游合成夹具核对"},
                            {"element": r"GET /v1/items\|response\.500\|declared", "reason": "独立拒绝契约验收"},
                        ]
                    }
                ]
            )
        )
        key = "GET /v1/items|raw_response_array"
        result = self.rows(covers={key, "GET /else|raw_response_array"})
        self.assertTrue(all(result["totals"][s] for s in inv.STATUSES))
        items = self.indexed(result)
        covered = items["GET /v1/items|response.200|declared"]
        self.assertEqual(covered["status"], "candidate")
        self.assertIn(key, covered["candidateKeys"])
        self.assertEqual(covered["coveredKeys"], [key])
        self.assertFalse(items[waiver]["implemented"])
        self.assertEqual(items["GET /v1/items|response.503|declared"]["status"], "uncovered")
        self.assertEqual(items["GET /v1/items|response.500|declared"]["waiverReasons"], ["独立拒绝契约验收"])
        self.assertEqual(result["totals"]["implemented"], sum(e["implemented"] for e in items.values()))
        self.assertEqual(len(items), sum(result["totals"][s] for s in inv.STATUSES))

    def test_waivers_validate_reason_regex_and_full_snapshot_before_prefix(self):
        for waiver, message in (
            ({"element": ".*"}, "reason"),
            ({"element": ".", "reason": " "}, "reason"),
            ({"element": "bad[", "reason": "sample"}, "正则"),
        ):
            with self.subTest(waiver=waiver), self.assertRaisesRegex(ValueError, message):
                rules.build_profile([{"element_waivers": [waiver]}])
        for pattern in ("response", r"PUT /missing.*"):
            rules.use_profile(rules.build_profile([{"element_waivers": [{"element": pattern, "reason": "test"}]}]))
            with self.assertRaisesRegex(ValueError, "未匹配任何"):
                self.rows()
        rules.use_profile(
            rules.build_profile(
                [{"element_waivers": [{"element": "GET /v1/items|response.422|declared", "reason": "test"}]}]
            )
        )
        self.assertEqual(len(self.rows(prefix="/v1/uploads")["operations"]), 1)

    def test_blind_spots_and_original_keys(self):
        items = self.indexed(self.rows())
        for eid in BLIND_SPOTS:
            with self.subTest(eid=eid):
                self.assertIn(items[eid]["status"], ("candidate", "gap"))
        for eid, element in items.items():
            if not eid.startswith("GET ") and eid.endswith("|operation|success"):
                self.assertEqual(element["status"], "candidate", eid)
        old = set(json.loads((FIXTURES / "coverage_trust_legacy_keys.json").read_text()))
        new = {
            c["key"]
            for _, _, _, results in inv.plan_operations(self.document)
            for result in results
            for c in result["candidates"]
        }
        self.assertFalse(old - new, sorted(old - new))

    def test_nested_error_fields_recursive_ref_and_unions(self):
        node = {
            "type": "object",
            "properties": {
                "children": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}},
                "choice": {"oneOf": [{"type": "string", "pattern": "^a"}, {"type": "integer", "maximum": 2}]},
            },
        }
        doc = {
            "components": {"schemas": {"Node": node}},
            "paths": {
                "/nodes": {
                    "get": {
                        "responses": {
                            code: {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Node"}}}}
                            for code in ("200", "409")
                        }
                    }
                }
            },
        }
        items = self.indexed(self.rows(doc))
        self.assertIn("GET /nodes|response.409.choice|maximum", items)
        self.assertIn("GET /nodes|response.409.choice|pattern", items)
        unresolved = items["GET /nodes|response.200.children|type"]
        self.assertEqual(unresolved["status"], "gap")
        self.assertIn("循环引用", " ".join(unresolved["gapReasons"]))
        self.assertLess(len(items), 40)

    def test_resolved_array_history_is_known_without_landing_the_new_candidate(self):
        fixture = FIXTURES / "coverage_trust_probe3_oas.json"
        ep = "POST /v2/orders/batch"
        old = ep + "|request_schema_unresolved"
        new = ep + "|body_array_size|[]"
        plans = inv.plan_operations(json.loads(fixture.read_text()), "/v2/orders/batch", schema_tables={})
        item = self.indexed(inv.build_inventory(plans, {old}))[ep + "|body|maxItems"]
        self.assertFalse(item["implemented"])
        self.assertIn(new, item["gapKeys"])
        self.assertNotIn(old, item["gapKeys"])
        with (
            patch.object(inv.gen_e, "LOCAL_OAS", fixture),
            patch.object(score, "collect_covers", return_value={"R": {old}}),
        ):
            card = score.build_scorecard("/v2/orders/batch", False)
        self.assertEqual(card["R"]["unknownCovers"], [])
        self.assertEqual(card["E"]["historicalCovers"], [old])
        self.assertEqual((card["E"]["kindRealized"], card["contractElements"]["implemented"]), (0, 0))
        with patch.object(inv.gen_e, "LOCAL_OAS", fixture):
            active = score.collect_candidates("/v2/orders/batch", False)["E"][ep]
        self.assertEqual(active["historicalKeys"], [old])
        self.assertNotIn(old, active["keys"])
        self.assertNotIn("request_schema_unresolved", active["byKind"])

    def test_probe3_six_reported_elements_have_their_own_evidence(self):
        doc = json.loads((FIXTURES / "coverage_trust_probe3_oas.json").read_text())
        with patch.object(inv.gen_e, "ERROR_CONTRACT", None):
            result = self.rows(doc)
        self.assertEqual(result["totals"]["uncovered"], 0)
        items = self.indexed(result)
        patch_ep, batch, download = "PATCH /v2/orders/{orderNo}", "POST /v2/orders/batch", "GET /v2/reports/export"
        for ep, element, key in (
            (patch_ep, "body|required", "body_missing"),
            (batch, "body|required", "body_missing"),
            (patch_ep, "body.tags|uniqueItems", "body_array_unique|tags"),
            (batch, "body|maxItems", "body_array_size|[]"),
        ):
            item = items[f"{ep}|{element}"]
            self.assertEqual(item["status"], "gap")
            self.assertIn(f"{ep}|{key}", item["gapKeys"])
            self.assertTrue(any("validation" in reason for reason in item["gapReasons"]))
        for field in ("type", "format"):
            item = items[f"{download}|response.200|{field}"]
            self.assertEqual(
                (item["status"], item["candidateKeys"]), ("candidate", [f"{download}|file_response_contract"])
            )

    def test_cli_fail_on_uncovered_and_scorecard_summary(self):
        def invoke(args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = inv.main(["--json", *args])
            return code, json.loads(out.getvalue())

        with patch.object(inv.gen_e, "LOCAL_OAS", OAS):
            code, report = invoke(["--fail-on-uncovered"])
            self.assertEqual((code, report["totals"]["uncovered"]), (0, 0))
            self.assertEqual(invoke([])[0], 0)
            card = score.build_scorecard("", False)
            self.assertEqual(card["contractElements"], report["totals"])
            self.assertIn("分母只含已生成的候选", card["R"]["kindDenominator"])
        clean = {"paths": {"/empty": {"get": {"security": [], "responses": {"204": {}}}}}}
        with patch.object(inv, "load_openapi_snapshot", return_value=clean):
            self.assertEqual(invoke(["--fail-on-uncovered"])[0], 0)
            clean["paths"]["/empty"]["get"]["responses"]["503"] = {"description": "Uncovered"}
            self.assertEqual(invoke(["--fail-on-uncovered"])[0], 1)
