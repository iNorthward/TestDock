"""Contract-element traceability using the review fixtures and additional synthetic shapes."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

import _platform_paths
import candidate_rules as rules
import contract_element_inventory as inventory
import gen_e_series_candidates as gen_e
import gen_f_series_candidates as gen_f
import gen_r_series_candidates as gen_r
from openapi_contract import operation_elements
from wire_profile import build_wire_profile

FIXTURES = Path(__file__).parent / "fixtures"


def param(name, kind="string", where="query", **constraints):
    return {"name": name, "in": where, "schema": {"type": kind, **constraints}}


def success(schema):
    return {"responses": {"200": {"content": {"application/json": {"schema": schema}}}}}


def wrapped(data):
    return {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "msg": {"type": "string"},
            "success": {"type": "boolean"},
            "data": data,
        },
    }


def extra_shapes():
    union = {"oneOf": [{"type": "string"}, {"type": "integer"}]}
    row = {"type": "object", "properties": {"flag": {"type": "boolean"}}}
    array = {"type": "array", "items": row}
    bounds = {"minLength": 1, "maxLength": 8, "pattern": "^a", "format": "email"}
    parameters = [
        param("current", "integer", minimum=1),
        param("size", "integer", maximum=100),
        param("cursor"),
        param("enabled", "boolean"),
        param("sort"),
        param("title", **bounds),
        param("startTime"),
        param("endTime"),
        param("minPrice", "number"),
        param("maxPrice", "number"),
        param("ownerId", "integer"),
        param("X-Scope", where="header"),
        param("unclassified"),
    ]
    page = wrapped({"type": "object", "properties": {"records": array, "total": {"type": "integer"}}})
    paths = {
        f"/shape/{index}": {"get": success(schema)}
        for index, schema in enumerate(
            [array, row, union, {"type": "string"}, wrapped({"type": "string"}), wrapped(union), wrapped(array)]
        )
    }
    paths.update(
        {
            "/signed/page": {"get": {**success(page), "parameters": parameters}},
            "/opaque": {"get": {"responses": {"200": {}}}},
            "/file": {"get": {"responses": {"200": {"content": {"application/pdf": {}}}}}},
            "/empty": {"get": {"responses": {"204": {}}}},
            "/invalid": {"post": {"requestBody": {"content": {"application/xml": {"schema": row}}}}},
            "/write": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["text"],
                                    "properties": {"text": {"type": "string", "enum": ["aa"], **bounds}},
                                }
                            }
                        }
                    }
                }
            },
        }
    )
    return {"paths": paths, "security": [{"example": []}]}


class CandidateElementTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(rules.use_profile, None)
        self.addCleanup(rules.use_contract_source, {})
        rules.use_profile(rules.build_profile([{"cursor_params": ["cursor"]}]))

    def test_registered_kinds_have_a_real_link_or_an_explicit_business_reason(self):
        docs = [
            json.loads((FIXTURES / name).read_text())
            for name in ("coverage_trust_oas.json", "coverage_trust_probe_oas.json", "coverage_trust_probe3_oas.json")
        ]
        docs.append(extra_shapes())
        role = ("reader", "另一个身份", True)
        auth = {
            "/signed": {"scheme": "signature", "tenant": True, "tenant_headers": {"x-scope"}},
            "/opaque": {"scheme": "none", "tenant": False},
        }
        wire = build_wire_profile(
            {
                "rules": [
                    {
                        "direction": "response",
                        "name": "flag",
                        "wire": "json_boolean",
                        "empty": [],
                        "evidence": "合成字段",
                    }
                ]
            }
        )
        linked, emitted = set(), set()
        with (
            patch.object(gen_e, "ROLE_MAP", [(prefix, role) for prefix in auth]),
            patch.object(gen_e, "ROLE_AUTH", auth),
            patch.object(gen_e, "SELF_SERVICE_ROLES", {"reader"}),
            patch.object(gen_r, "active_wire_profile", return_value=wire),
        ):
            for doc in docs:
                for ep, declarations, _, results in inventory.plan_operations(doc, schema_tables={}):
                    for result in results:
                        self.assertEqual(ep, result["endpoint"])
                        for c in result["candidates"]:
                            self.assertLessEqual(set(c["elements"]), declarations, c["key"])
                            emitted.add(c["kind"])
                            if c["elements"]:
                                linked.add(c["kind"])
        exceptions = rules.ELEMENTLESS_REASONS
        self.assertTrue(all(isinstance(why, str) and why.strip() for why in exceptions.values()))
        self.assertLessEqual(exceptions.keys(), rules.KIND_META.keys())
        self.assertEqual(set(rules.KIND_META) - (linked | exceptions.keys()), set())
        self.assertLessEqual(linked | emitted, rules.KIND_META.keys())

    def test_filter_and_pagination_use_the_actual_parameters(self):
        spec = extra_shapes()["paths"]["/signed/page"]["get"]
        rows = gen_f.derive_for_op("GET", "/signed/page", spec, {})["candidates"]
        for c in rows:
            if c.get("supersededBy"):
                self.assertEqual(c["elements"], [])
                continue
            for name in c.get("params", [c["param"]] if "param" in c else []):
                self.assertIn(f"GET /signed/page|query.{name}|declared", c["elements"], c["key"])
        rows = {c["kind"]: c for c in gen_e.derive_for_op("GET", "/signed/page", spec, {})["candidates"]}
        self.assertIn("GET /signed/page|query.size|maximum", rows["page_size_abuse"]["elements"])
        self.assertNotIn("GET /signed/page|query.size|maximum", rows["page_abuse"]["elements"])
        self.assertIn("GET /signed/page|query.current|type", rows["page_abuse"]["elements"])
        self.assertIn("GET /signed/page|query.cursor|declared", rows["cursor_abuse"]["elements"])

    def test_tenant_header_can_be_optional_and_resource_links_to_the_lookup_key(self):
        spec = {
            "parameters": [param("X-Scope", where="header"), param("id", "integer", "path")],
            "responses": {"404": {}, "500": {}},
        }
        with patch.object(
            gen_e, "auth_of", return_value={"scheme": "token", "tenant": True, "tenant_headers": {"x-scope"}}
        ):
            cs = {c["kind"]: c for c in gen_e.derive_for_op("GET", "/items/{id}", spec, {})["candidates"]}
        self.assertEqual(cs["bad_tenant"]["elements"], ["GET /items/{id}|header.X-Scope|declared"])
        self.assertEqual(
            set(cs["resource_not_found"]["elements"]),
            {"GET /items/{id}|path.id|declared", "GET /items/{id}|response.404|declared"},
        )

    def test_wrong_content_type_claims_body_or_form_declaration(self):
        content = {
            media: {"schema": {"type": "object", "properties": {"id": {"type": "string"}}}}
            for media in ("application/json", "multipart/form-data")
        }
        spec = {"requestBody": {"content": content}}
        cs = gen_e.derive_for_op("POST", "/x", spec, {})["candidates"]
        linked = next(c["elements"] for c in cs if c["kind"] == "wrong_content_type")
        self.assertEqual(
            set(linked), {f"POST /x|{where}|{check}" for where in ("form", "body") for check in ("declared", "type")}
        )
        self.assertTrue(set(linked) <= operation_elements("POST /x", spec))

    def test_http_text_and_implicit_path_presence_are_not_counted_as_checks(self):
        parameters = [
            {**param("label", where=where, minLength=1), "required": True}
            for where in ("query", "path", "header", "cookie")
        ]
        parameters.append({**param("id", "integer", "path"), "required": True})
        spec = {**success(wrapped({"type": "string"})), "parameters": parameters}
        ids = operation_elements("GET /x", spec)
        for p in parameters:
            prefix = f"GET /x|{p['in']}.{p['name']}|"
            self.assertIn(prefix + "declared", ids)
            self.assertEqual(prefix + "required" in ids, p["in"] != "path")
            self.assertEqual(prefix + "type" in ids, p["schema"]["type"] != "string")
        for c in gen_r.derive_for_op("GET", "/x", spec, {})["candidates"]:
            if c["kind"] in ("contract_base", "data_type"):
                self.assertIn("GET /x|response.200|type", c["elements"])
        for method, path, op in (
            ("PUT", "/json", {"application/json": {"schema": {"type": "string", "example": ""}}}),
            ("POST", "/form", {"multipart/form-data": {"schema": {"type": "object"}}}),
        ):
            spec = {"requestBody": {"content": op}, "responses": {"204": {}}}
            plan = inventory.gen_live.derive_for_op(method, path, spec, {})
            write = next(c for c in plan["candidates"] if c["kind"] == "write_success")
            field = "form" if path == "/form" else "body"
            self.assertTrue({f"{method} {path}|{field}|{k}" for k in ("type", "declared")} <= set(write["elements"]))

    def test_nested_and_top_level_bounds_have_their_own_key_for_reads_and_writes(self):
        row = {
            "type": "object",
            "properties": {
                "title": {"type": "string", "format": "email", "minLength": 0, "maxLength": 30, "pattern": "@"},
                "lines": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4,
                    "uniqueItems": True,
                    "items": {
                        "type": "object",
                        "required": ["sku"],
                        "properties": {
                            "sku": {"type": "string", "enum": ["A"], "pattern": "^[A-Z]$"},
                            "qty": {"type": "integer", "format": "int32", "exclusiveMinimum": 0, "maximum": 9},
                        },
                    },
                },
                "owner": {"type": "object", "required": ["uid"], "properties": {"uid": {"type": "integer"}}},
            },
        }
        spec = success(wrapped({"type": "object", "properties": {"records": {"type": "array", "items": row}}}))
        spec["responses"]["201"] = spec["responses"]["200"]
        for method, generator, old_kind in (
            ("GET", gen_r, "field_contract"),
            ("PUT", inventory.gen_live, "write_response_contract"),
        ):
            ep = f"{method} /items"
            candidates = generator.derive_for_op(method, "/items", spec, {})["candidates"]
            by_kind = {c["kind"]: c for c in candidates}
            new = by_kind["nested_field_contract"]
            self.assertEqual(
                (new["tier"], new["sample"], new["mode"]),
                ("mechanical", "baseline", "safe" if method == "GET" else "live"),
            )
            self.assertIn("为空", new["incompleteWhen"])
            fields = {f["name"]: f for f in new["fields"]}
            self.assertEqual(
                fields["title"]["constraints"], {"minLength": 0, "maxLength": 30, "format": "email", "pattern": "@"}
            )
            self.assertEqual(fields["lines[].qty"]["constraints"]["exclusiveMinimum"], 0)
            self.assertEqual(fields["lines[].sku"]["path"], "data.records[].lines[].sku")
            for status in ("200", "201"):
                base = f"{ep}|response.{status}.data.records[]"
                for field in (
                    "|type",
                    ".lines|minItems",
                    ".lines|uniqueItems",
                    ".lines[].sku|required",
                    ".lines[].sku|pattern",
                    ".lines[].qty|maximum",
                    ".owner.uid|required",
                    ".title|format",
                ):
                    self.assertIn(base + field, new["elements"])
                    self.assertNotIn(base + field, by_kind[old_kind]["elements"])
                self.assertIn(base + ".owner.uid|type", new["gapElements"])
                self.assertNotIn(base + ".owner.uid|required", new["gapElements"])
                ids = operation_elements(ep, spec)
                for keys, expected in (({by_kind[old_kind]["key"]}, False), ({new["key"]}, True)):
                    items = inventory.inventory_for_op(ep, ids, {}, candidates, keys)["elements"]
                    entry = next(i for i in items if i["id"] == base + ".lines[].sku|pattern")
                    self.assertEqual((entry["status"], entry["implemented"]), ("candidate", expected))

    def test_empty_or_unresolved_response_does_not_invent_nested_checks(self):
        for spec in (
            {"responses": {"204": {}}},
            success({"x-platform-unresolved": "cycle"}),
            success({"type": "object", "properties": {"simple": {"type": "string"}}}),
        ):
            self.assertNotIn(
                "nested_field_contract", [c["kind"] for c in gen_r.derive_for_op("GET", "/x", spec, {})["candidates"]]
            )

    def test_scalar_value_bounds_keep_their_own_evidence_and_name_the_scalar_sample(self):
        ep = "GET /stats"
        for schema, type_kind, element in (
            ({"type": "integer", "format": "int32", "minimum": 0}, "raw_response_type", f"{ep}|response.200|minimum"),
            (wrapped({"type": "string", "maxLength": 0}), "data_type", f"{ep}|response.200.data|maxLength"),
        ):
            spec = success(schema)
            cs = gen_r.derive_for_op("GET", "/stats", spec, {})["candidates"]
            by_kind = {c["kind"]: c for c in cs}
            basic, bounds = by_kind[type_kind], by_kind["nested_field_contract"]
            self.assertEqual(basic["valueConstraintsKey"], bounds["key"])
            self.assertEqual(bounds["key"], ep + "|nested_field_contract")
            self.assertIn("标量", bounds["desc"])
            self.assertIn("标量样本", bounds["incompleteWhen"])
            self.assertEqual(bounds["scope"], "scalar")
            self.assertIn(element, bounds["elements"])
            self.assertNotIn(element, basic["elements"])
            for key, expected in ((basic["key"], False), (bounds["key"], True)):
                items = inventory.inventory_for_op(ep, operation_elements(ep, spec), {}, cs, {key})["elements"]
                target = next(i for i in items if i["id"] == element)
                self.assertEqual((target["status"], target["implemented"]), ("candidate", expected))
        value = wrapped({"type": "integer", "minimum": 0})
        value["properties"]["meta"] = {"type": "object", "properties": {"label": {"type": "string", "maxLength": 1}}}
        mixed = gen_r.derive_for_op("GET", "/stats", success(value), {})["candidates"]
        extra = next(c for c in mixed if c["kind"] == "nested_field_contract")
        self.assertNotEqual(extra.get("scope"), "scalar")

    def test_only_declared_statuses_match_the_effective_rejection_category(self):
        codes = ("400", "401", "403", "404", "405", "409", "415", "422", "500", "4XX", "default")
        spec = {
            "security": [{"user": []}],
            "parameters": [param("id", "integer", "path"), param("qty", "integer")],
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "required": ["qty"], "properties": {"qty": {"type": "integer"}}}
                    }
                }
            },
            "responses": {code: {"description": "synthetic"} for code in codes},
        }
        with patch.object(gen_e, "SELF_SERVICE_ROLES", {"other"}):
            cs = gen_e.derive_for_op("POST", "/items/create/{id}", spec, {})["candidates"]
        by_kind = {c["kind"]: c for c in cs}
        expected = {
            "no_token": ["401"],
            "bad_token": ["401"],
            "cross_side": ["403"],
            "cross_user": ["403"],
            "bad_tenant": ["403"],
            "resource_not_found": ["404"],
            "method_not_allowed": ["405"],
            "wrong_content_type": ["415"],
            "duplicate_submit": ["409"],
            "invalid_type": ["400", "422"],
            "body_missing_required": ["400", "422"],
        }
        for kind, statuses in expected.items():
            c = by_kind[kind]
            self.assertEqual(c["declaredErrorStatuses"], statuses)
            self.assertEqual(
                {eid for eid in c["elements"] if "|response." in eid},
                {f"POST /items/create/{{id}}|response.{code}|declared" for code in statuses},
            )
        for c in cs:
            self.assertFalse({"500", "4XX", "default"} & set(c.get("declaredErrorStatuses", [])))
        # A Pack can narrow/change the expected rejection. Its effective category wins.
        c = {"kind": "no_token", "elements": [], "errorExpect": {"categories": ["forbidden"]}}
        rules.link_rejection_statuses("GET /x", [c], {"401": {}})
        self.assertEqual(c["elements"], [])
        rules.link_rejection_statuses("GET /x", [c], {"401": {}, "403": {}, "500": {}})
        self.assertEqual(c["declaredErrorStatuses"], ["403"])

    def test_query_text_retains_historical_tier_and_fuzzy_exclusions(self):
        parameters = [param("email", format="email"), param("site", format="uri"), param("codeword", pattern="^A")]
        parameters += [param("p" + str(i), format=fmt) for i, fmt in enumerate(("date", "date-time", "time", "uuid"))]
        spec = {"parameters": parameters}
        cs = gen_e.derive_for_op("GET", "/items/page", spec, {})["candidates"]
        linked = {c["param"]: c for c in cs if c["kind"] == "injection"}
        self.assertEqual(set(linked), {"email", "site", "codeword"})
        for name, c in linked.items():
            self.assertEqual((c["tier"], c["mode"]), ("mechanical", "safe"))
            self.assertEqual(c["elements"], [f"GET /items/page|query.{name}|declared"])
        fs = gen_f.derive_for_op("GET", "/items/page", spec, {})["candidates"]
        fuzzy = [c for c in fs if c.get("param") == "email" and c["kind"].startswith("fuzzy_match_")]
        self.assertEqual([c["tier"] for c in fuzzy], ["hint", "hint"])
        self.assertTrue(all(c["supersededBy"].endswith("|exact_match|email") and not c["elements"] for c in fuzzy))

    def test_query_and_body_filters_with_the_same_name_keep_distinct_evidence(self):
        rules.use_profile(rules.build_profile([{"read_post_paths": ["/search$"]}]))
        spec = {
            **success({"type": "array", "items": {"type": "object"}}),
            "parameters": [param("email", format="email")],
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "properties": {"email": {"type": "string", "format": "email"}}}
                    }
                }
            },
        }
        cs = gen_f.derive_for_op("POST", "/search", spec, {})["candidates"]
        exact = {c["in"]: c for c in cs if c["kind"] == "exact_match"}
        self.assertEqual(exact["query"]["elements"], ["POST /search|query.email|declared"])
        self.assertEqual(exact["body"]["elements"], ["POST /search|body.email|type"])
        self.assertEqual(exact["query"]["key"], "POST /search|exact_match|email")
        self.assertEqual(len(cs), len({c["key"] for c in cs}))
        for c in cs:
            if c["kind"].startswith("fuzzy_match_"):
                self.assertEqual(c["supersededBy"], exact[c["in"]]["key"])
