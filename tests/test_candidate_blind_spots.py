"""T3a–i 在合成的 OAS 声明上验证生成、排除、降级与历史键。"""

import unittest
from unittest.mock import Mock, patch

import _platform_paths
import candidate_rules as rules
import gen_e_series_candidates as e
import gen_f_series_candidates as f
import gen_r_series_candidates as r
from openapi_contract import OpenAPIContract, operation_elements


def param(where, name, type_, required=False, **constraints):
    return {"in": where, "name": name, "required": required, "schema": {"type": type_, **constraints}}


def body(properties, required=(), media="application/json"):
    return {
        "requestBody": {
            "content": {
                media: {
                    "schema": {
                        "type": "object",
                        "properties": properties,
                        "required": list(required),
                    }
                }
            }
        }
    }


def candidates(spec, method="POST", generator=e, path="/items/page"):
    result = generator.derive_for_op(method, path, spec, {})
    return {(c["kind"], c.get("param")): c for c in (result or {}).get("candidates", [])}


class BlindSpotTests(unittest.TestCase):
    def setUp(self):
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)

    def test_entire_required_body_is_one_omission_across_media(self):
        spec = body({"label": {"type": "string"}}, ["label"])
        request = spec["requestBody"]
        request["content"]["application/x-www-form-urlencoded"] = request["content"]["application/json"]
        spec["responses"] = {"422": {"description": "invalid"}}
        for value in (False, None, "true", 1):
            with self.subTest(value=value):
                request["required"] = value
                self.assertNotIn(("body_missing", None), candidates(spec))
        self.assertNotIn(("body_missing", None), candidates({}))
        request["required"] = True
        with patch.object(e, "ERROR_CONTRACT", None):
            cs = candidates(spec)
            missing = cs["body_missing", None]
            self.assertIs(missing["omitBody"], True)
            self.assertEqual(missing["key"], "POST /items/page|body_missing")
            self.assertEqual(
                set(missing["elements"]),
                {
                    "POST /items/page|body|required",
                    "POST /items/page|form|required",
                    "POST /items/page|response.422|declared",
                },
            )
            self.assertEqual((missing["tier"], missing["mode"]), ("confirm", "live"))
            self.assertIs(missing["errorExpect"]["contractRequired"], True)
            self.assertIn(("body_missing_required", "label"), cs)
        rules.use_profile(rules.build_profile([{"read_post_paths": ["/page$"]}]))
        contract = Mock(expectations={}, declared_categories=lambda: {"validation": ["framework"]})
        with patch.object(e, "ERROR_CONTRACT", contract):
            read = candidates(spec)["body_missing", None]
        self.assertEqual((read["tier"], read["mode"]), ("mechanical", "safe"))

    def test_duplicate_items_target_the_declaring_array_and_only_true(self):
        root = {
            "type": "array",
            "uniqueItems": True,
            "items": {
                "type": "object",
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                    "opt": {"type": "array", "uniqueItems": False},
                    "notArray": {"type": "string", "uniqueItems": True},
                    "untypedFlag": {"type": "array", "uniqueItems": 1},
                },
            },
        }
        spec = {"requestBody": {"content": {"application/json": {"schema": root}}}}
        contract = Mock(expectations={}, declared_categories=lambda: {"validation": ["framework"]})
        with patch.object(e, "ERROR_CONTRACT", contract):
            cs = candidates(spec)
            linked = {p: c for (k, p), c in cs.items() if k == "body_array_unique"}
            self.assertEqual(set(linked), {"[]", "[].tags"})
            for p, location in (("[]", "body"), ("[].tags", "body.[].tags")):
                c = linked[p]
                self.assertEqual(c["elements"], [f"POST /items/page|{location}|uniqueItems"])
                self.assertEqual(
                    (c["constraints"], c["tier"], c["mode"]), ({"uniqueItems": True}, "mechanical", "live")
                )
                self.assertIs(c["errorExpect"]["contractRequired"], True)
            root["maxItems"] = 1
            gap = candidates(spec)["body_array_unique", "[]"]
            self.assertEqual(gap["tier"], "confirm")
            self.assertIn("不能单独验证", gap["inputGaps"][0])
        form = body({"tags": {"type": "array", "uniqueItems": True}}, media="multipart/form-data")
        with patch.object(e, "ERROR_CONTRACT", None):
            c = candidates(form, method="PUT")["body_array_unique", "tags"]
            self.assertEqual(c["elements"], ["PUT /items/page|form.tags|uniqueItems"])
            self.assertEqual(c["tier"], "confirm")
        rules.use_profile(rules.build_profile([{"read_post_paths": ["/page$"]}]))
        self.assertEqual(candidates(spec)["body_array_unique", "[]"]["mode"], "safe")

    def test_root_array_bounds_do_not_claim_item_bounds_or_emit_an_unresolved_hint(self):
        root = {
            "type": "array",
            "minItems": 2,
            "maxItems": 5,
            "items": {"type": "object", "required": ["sku"], "properties": {"sku": {"type": "string"}}},
        }
        spec = {"requestBody": {"content": {"application/json": {"schema": root}}}}
        contract = Mock(expectations={}, declared_categories=lambda: {"validation": ["framework"]})
        with patch.object(e, "ERROR_CONTRACT", contract):
            result = e.derive_for_op("POST", "/batch", spec, {})
        cs = {(c["kind"], c.get("param")): c for c in result["candidates"]}
        bounds = cs["body_array_size", "[]"]
        self.assertEqual(bounds["constraints"], {"minItems": 2, "maxItems": 5})
        self.assertEqual(set(bounds["elements"]), {"POST /batch|body|minItems", "POST /batch|body|maxItems"})
        self.assertEqual((bounds["mode"], bounds["tier"]), ("live", "mechanical"))
        self.assertIn(("body_missing_required", "[].sku"), cs)
        self.assertNotIn(("request_schema_unresolved", None), cs)
        (old,) = result["historicalCandidates"]
        self.assertEqual(
            (old["key"], old["tier"], old["mode"], old["elements"], old["inputGaps"]),
            ("POST /batch|request_schema_unresolved", "hint", "live", [], []),
        )
        self.assertEqual(result["candidateCount"], len(result["candidates"]))
        root.update(minItems=0, maxItems=0, items={})
        self.assertEqual(candidates(spec)["body_array_size", "[]"]["constraints"], {"maxItems": 0})
        del root["maxItems"]
        self.assertNotIn(("body_array_size", "[]"), candidates(spec))

    def test_array_of_arrays_preserves_the_preexisting_item_key_and_reports_real_gaps(self):
        root = {"type": "array", "minItems": 1, "items": {"type": "array", "maxItems": 3, "items": {"type": "string"}}}
        spec = {"requestBody": {"content": {"application/json": {"schema": root}}}}
        cs = candidates(spec)
        self.assertEqual(cs["body_array_size", "[]"]["elements"], ["POST /items/page|body.[]|maxItems"])
        self.assertEqual(cs["body_array_size", "$"]["elements"], ["POST /items/page|body|minItems"])
        spec["requestBody"]["content"]["application/xml"] = {"schema": {"type": "string"}}
        result = e.derive_for_op("POST", "/items/page", spec, {})
        self.assertNotIn("historicalCandidates", result)
        unresolved = next(c for c in result["candidates"] if c["kind"] == "request_schema_unresolved")
        self.assertIn("application/xml", " ".join(unresolved["inputGaps"]))
        self.assertNotIn("POST /items/page|body|minItems", unresolved["elements"])
        del spec["requestBody"]["content"]["application/xml"]
        root["items"] = {"$ref": "#/missing"}
        self.assertIn("引用不存在", " ".join(candidates(spec)["request_schema_unresolved", None]["inputGaps"]))
        root["items"] = {"oneOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "string"}]}
        unresolved = candidates(spec)["request_schema_unresolved", None]
        self.assertIn("POST /items/page|body.[][]|type", unresolved["elements"])
        self.assertLessEqual(set(unresolved["elements"]), operation_elements("POST /items/page", spec))

    def test_headers_cookies_scheme_and_location_collisions(self):
        ps = [
            param("header", "count", "integer", True),
            param("cookie", "count", "integer", True, enum=[1, 2]),
            param("query", "count", "integer", True),
            param("header", "x-signed", "string", True),
            param("header", "X-Scope", "integer", True),
            param("header", "X-Key", "string", True),
            param("cookie", "optional", "string"),
        ]
        document = {
            "security": [{"key": []}],
            "components": {"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "x-key"}}},
            "paths": {"/items/page": {"get": {"parameters": ps}}},
        }
        _, _, spec = next(OpenAPIContract(document).operations())
        auth = {"scheme": "signature", "tenant": True, "auth_headers": {"x-signed"}, "tenant_headers": {"x-scope"}}
        with patch.object(e, "auth_of", return_value=auth):
            cs = e.derive_for_op("GET", "/items/page", spec, {})["candidates"]
        missing = {c["in"]: c["key"] for c in cs if c["kind"] == "missing_required"}
        self.assertEqual(set(missing), {"header", "cookie", "query"})
        self.assertEqual(missing["query"], "GET /items/page|missing_required|count")
        self.assertEqual(len({c["key"] for c in cs}), len(cs))
        self.assertFalse(any(c.get("param") in ("x-signed", "X-Scope", "X-Key", "optional") for c in cs))
        self.assertIn(
            "GET /items/page|header.X-Key|required", next(c for c in cs if c["kind"] == "sign_missing")["elements"]
        )
        self.assertEqual({c["in"] for c in cs if c["kind"] == "invalid_type"}, {"header", "cookie", "query"})
        self.assertEqual({c["in"] for c in cs if c["kind"] == "invalid_enum"}, {"cookie"})
        self.assertFalse(f.derive_for_op("GET", "/items/page", {"parameters": [ps[0], ps[1]]}, {}))
        for names in ("x", ["X", "x"], ["bad name"]):
            with self.assertRaisesRegex(ValueError, "auth_headers"):
                e.role_headers({"prefix": "/", "auth_headers": names}, "auth_headers")

    def test_nested_constraints_and_conditional_required(self):
        spec = body(
            {
                "opt": {
                    "type": "object",
                    "required": ["name"],
                    "properties": {
                        "name": {"type": "string", "maxLength": 4, "minLength": 1, "pattern": "^a", "enum": ["abc"]}
                    },
                },
                "lines": {
                    "type": "array",
                    "maxItems": 0,
                    "minItems": 0,
                    "items": {
                        "type": "object",
                        "properties": {"qty": {"type": "number", "minimum": 0}, "flag": {"type": "boolean"}},
                    },
                },
            }
        )
        cs = candidates(spec)
        self.assertIn("父字段 opt", cs["body_missing_required", "opt.name"]["desc"])
        for kind in (
            "body_enum_violation",
            "body_type_violation",
            "body_maxlength",
            "body_minlength",
            "body_pattern_violation",
        ):
            self.assertIn((kind, "opt.name"), cs)
        self.assertIn(("body_number_boundary", "lines[].qty"), cs)
        self.assertNotIn(("body_missing_required", "lines[].qty"), cs)
        self.assertEqual(cs["body_array_size", "lines"]["constraints"], {"maxItems": 0})
        self.assertNotIn(("body_array_size", "opt"), cs)

    def test_types_null_format_and_error_contract(self):
        props = {k: {"type": k} for k in ("string", "boolean", "object", "array", "number", "integer")}
        props.update(
            {
                "maybe": {"type": ["string", "null"]},
                "maybe30": {"type": "string", "nullable": True},
                "custom": {"type": "string", "format": "local"},
            }
        )
        for fmt in ("date", "date-time", "email", "uuid", "uri"):
            props[fmt] = {"type": "string", "format": fmt}
        spec = body(props, ["string", "boolean", "maybe", "maybe30"])
        with patch.object(e, "ERROR_CONTRACT", None):
            cs = candidates(spec)
        for kind in ("string", "boolean", "object", "array", "number", "integer"):
            self.assertEqual(cs["body_type_violation", kind]["mode"], "live")
        for fmt in ("date", "date-time", "email", "uuid", "uri"):
            self.assertIn("inputGaps", cs["body_format_violation", fmt])
        self.assertNotIn(("body_format_violation", "custom"), cs)
        for field in ("object", "maybe", "maybe30"):
            self.assertNotIn(("body_null_required", field), cs)
        contract = Mock(expectations={}, declared_categories=lambda: {"validation": ["framework"]})
        with patch.object(e, "ERROR_CONTRACT", contract):
            cs = candidates(spec)
        self.assertEqual(cs["body_type_violation", "string"]["tier"], "confirm")
        self.assertIn("转换", cs["body_type_violation", "string"]["confirmation"])
        self.assertEqual(cs["body_null_required", "boolean"]["tier"], "mechanical")
        self.assertEqual(cs["body_format_violation", "email"]["tier"], "mechanical")

    def test_string_parameters_exclude_new_fuzzy_plans(self):
        ps = [
            param(loc, loc, "string", minLength=1, maxLength=3, pattern="^a", format="uuid")
            for loc in ("query", "path", "header", "cookie")
        ]
        ps += [param("query", "email", "string", format="email"), param("query", "keyword", "string")]
        cs = candidates({"parameters": ps}, method="GET")
        for loc in ("query", "path", "header"):
            for kind in ("param_minlength", "param_maxlength", "param_pattern_violation", "param_format_violation"):
                self.assertEqual(cs[kind, loc]["in"], loc)
        self.assertNotIn(("param_maxlength", "cookie"), cs)
        fs = candidates({"parameters": ps}, method="GET", generator=f)
        self.assertIn(("exact_match", "email"), fs)
        for kind in ("fuzzy_match_positive", "fuzzy_match_negative"):
            self.assertEqual(fs[kind, "email"]["tier"], "hint")
            self.assertEqual(fs[kind, "email"]["elements"], [])
            self.assertNotIn("supersededBy", fs[kind, "keyword"])

    def test_numeric_path_bounds_only_when_declared(self):
        spec = {
            "parameters": [
                param("path", "n", "integer", minimum=0),
                param("path", "x", "number"),
                param("path", "label", "string"),
            ]
        }
        cs = candidates(spec)
        self.assertEqual(cs["invalid_type", "n"]["in"], "path")
        self.assertEqual(cs["number_boundary", "n"]["constraints"], {"minimum": 0})
        self.assertNotIn(("number_boundary", "x"), cs)
        self.assertNotIn(("invalid_type", "label"), cs)

    def test_array_filter_and_numeric_item(self):
        ps = [
            param("query", "ids", "array", items={"type": "integer"}),
            param("query", "words", "array", items={"type": "string"}),
            param("query", "id", "integer"),
        ]
        fs = candidates({"parameters": ps}, method="GET", generator=f)
        self.assertIn("[样本值]", fs["exact_match", "ids"]["rules"])
        self.assertEqual(fs["exact_match", "ids"]["key"], "GET /items/page|exact_match|ids")
        self.assertEqual(fs["multi_value_match", "ids"]["tier"], "confirm")
        self.assertIn("并集", fs["multi_value_match", "words"]["rules"])
        self.assertNotIn(("multi_value_match", "id"), fs)
        cs = candidates({"parameters": ps}, method="GET")
        self.assertEqual(
            set(cs["invalid_type", "ids"]["elements"]),
            {"GET /items/page|query.ids[]|type", "GET /items/page|query.ids|declared"},
        )
        self.assertNotIn(("invalid_type", "words"), cs)

    def test_nested_response_enums_relative_to_row(self):
        row = {
            "type": "object",
            "properties": {
                "owner": {"type": "object", "properties": {"level": {"type": "string", "enum": ["A"]}}},
                "tags": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"code": {"type": "integer", "enum": [0]}, "label": {"type": "string"}},
                    },
                },
            },
        }
        spec = {"responses": {"200": {"content": {"application/json": {"schema": {"type": "array", "items": row}}}}}}
        enum = candidates(spec, method="GET", generator=r)["enum_field_contract", None]
        self.assertEqual([item["name"] for item in enum["fields"]], ["owner.level", "tags[].code"])
        self.assertIn("GET /items/page|response.200.[].tags[].code|enum", enum["elements"])

    def test_free_text_only_on_writes(self):
        spec = body(
            {
                "memo": {"type": "string"},
                "code": {"type": "string", "enum": ["a"]},
                "id": {"type": "string"},
                "when": {"type": "string", "format": "date"},
                "count": {"type": "number"},
            }
        )
        cs = candidates(spec)
        self.assertEqual([p for k, p in cs if k == "body_injection"], ["memo"])
        self.assertEqual(
            (cs["body_injection", "memo"]["tier"], cs["body_injection", "memo"]["mode"]), ("confirm", "live")
        )
        rules.use_profile(rules.build_profile([{"read_post_paths": ["/page$"]}]))
        self.assertFalse(any(k == "body_injection" for k, _ in candidates(spec)))

    def test_forms_binary_and_other_media(self):
        props = {
            "file": {"type": "string", "format": "binary"},
            "note": {"type": "string", "maxLength": 0, "enum": [""]},
        }
        for media in ("multipart/form-data", "application/x-www-form-urlencoded"):
            cs = candidates(body(props, props, media))
            self.assertEqual([k for k, p in cs if p == "file"], ["body_missing_required"])
            for k in ("body_missing_required", "body_enum_violation", "body_type_violation", "body_maxlength"):
                self.assertEqual(cs[k, "note"]["mediaType"], media)
                self.assertTrue(all("|form.note|" in eid for eid in cs[k, "note"]["elements"]))
        other = candidates(body(props, props, "application/xml"))
        self.assertFalse(any(p == "note" for k, p in other))
        self.assertTrue(other["request_schema_unresolved", None]["inputGaps"])
