from __future__ import annotations

import unittest
from unittest.mock import patch

import _platform_paths  # noqa: F401
import candidate_rules as rules
import gen_d_series_candidates as d
import gen_e_series_candidates as e
import gen_f_series_candidates as f
import gen_r_series_candidates as r


def q(name, kind="string", **schema):
    return {"name": name, "in": "query", "schema": {"type": kind, **schema}}


def kinds(result, prefix=""):
    return [c["kind"] for c in (result or {}).get("candidates", []) if c["kind"].startswith(prefix)]


def by_kind(result, kind):
    return [c for c in result["candidates"] if c["kind"] == kind]


def json_response(properties):
    return {
        "responses": {
            "200": {"content": {"application/json": {"schema": {"type": "object", "properties": properties}}}}
        }
    }


class ProfileCase(unittest.TestCase):
    def setUp(self):
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)

    def declare(self, **declaration):
        rules.use_profile(rules.build_profile([declaration]))


class ProfileValidationTests(unittest.TestCase):
    def test_defaults_keep_the_previous_conventions(self):
        profile = rules.build_profile()
        self.assertEqual(profile.page_params, ("current",))
        self.assertEqual(profile.size_params, ("size",))
        self.assertEqual(profile.page_records_fields, ("records",))
        self.assertEqual(profile.envelope_fields, ("success", "code", "msg", "data"))
        self.assertEqual(profile.declared, frozenset())

    def test_declared_fields_replace_defaults_and_are_tracked(self):
        profile = rules.build_profile([{"page_params": ["pageNo"], "size_params": ["pageSize"]}])
        self.assertEqual(profile.page_params, ("pageNo",))
        self.assertEqual(profile.declared, frozenset({"page_params", "size_params"}))
        self.assertEqual(profile.page_records_fields, ("records",))

    def test_invalid_declarations_fail_closed(self):
        bad = [
            "not-an-object",
            {"pagination": {}},
            {"page_params": "pageNo"},
            {"page_params": []},
            {"page_params": ["a", "a"]},
            {"page_params": ["x"], "size_params": ["x"]},
            {"read_post_paths": ["("]},
            {"envelope_fields": ["code", "message"]},
            {"envelope_fields": ["code", "result"], "envelope_data_field": "data"},
            {"envelope_data_field": ""},
            {"owner_id_params": [1]},
        ]
        for declaration in bad:
            with self.subTest(declaration=declaration), self.assertRaises(rules.CandidateProfileError):
                rules.build_profile([declaration])

    def test_optional_lists_may_be_emptied(self):
        profile = rules.build_profile([{"sort_params": [], "page_total_fields": []}])
        self.assertEqual(profile.sort_params, ())


class NameRuleTests(unittest.TestCase):
    def test_words_split_camel_snake_and_acronyms(self):
        self.assertEqual(rules.words("createTimeStart"), ["create", "time", "start"])
        self.assertEqual(rules.words("order_no"), ["order", "no"])
        self.assertEqual(rules.words("userIDList"), ["user", "id", "list"])

    def test_range_pairs_cover_prefix_and_suffix_spellings(self):
        spellings = [
            ("startDate", "endDate"),
            ("beginTime", "endTime"),
            ("createTimeStart", "createTimeEnd"),
            ("createTimeFrom", "createTimeTo"),
            ("fromDate", "toDate"),
            ("createTimeBegin", "createTimeEnd"),
            ("historyDateStart", "historyDateEnd"),
        ]
        for start, end in spellings:
            with self.subTest(start=start):
                pairs = rules.range_pairs([q(start), q(end)])
                self.assertEqual([(p["from"], p["to"], p["kind"]) for p in pairs], [(start, end, "time")])

    def test_range_pairs_keep_several_groups_and_number_ranges(self):
        params = [
            q("createTimeStart"),
            q("createTimeEnd"),
            q("updateTimeStart"),
            q("updateTimeEnd"),
            q("minAmount", "number"),
            q("maxAmount", "number"),
        ]
        pairs = rules.range_pairs(params)
        self.assertEqual([p["kind"] for p in pairs], ["time", "time", "number"])
        self.assertEqual(pairs[1]["from"], "updateTimeStart")

    def test_range_pairs_ignore_ids_single_sides_and_untyped_text(self):
        self.assertEqual(rules.range_pairs([q("fromUserId", "integer"), q("toUserId", "integer")]), [])
        self.assertEqual(rules.range_pairs([q("startDate")]), [])
        self.assertEqual(rules.range_pairs([q("fromCity"), q("toCity")]), [])
        # format 也能说明这是时间区间，即使名字里没有 time/date
        pairs = rules.range_pairs([q("createdAfter", format="date-time"), q("createdBefore", format="date-time")])
        self.assertEqual([p["kind"] for p in pairs], ["time"])

    def test_enum_from_desc_skips_decimals_and_keeps_order(self):
        self.assertEqual(rules.enum_from_desc("0-禁用，1-启用，10-冻结"), ["0", "1", "10"])
        self.assertEqual(rules.enum_from_desc("精度 0.5-1.5"), [])

    def test_owner_id_uses_generic_nouns_and_pack_declared_names(self):
        default = rules.build_profile()
        self.assertTrue(rules.is_owner_id_param("userId", default))
        self.assertTrue(rules.is_owner_id_param("id", default))
        self.assertFalse(rules.is_owner_id_param("categoryId", default))
        self.assertFalse(rules.is_owner_id_param("shopId", default))
        declared = rules.build_profile([{"owner_id_params": ["shopId"]}])
        self.assertTrue(rules.is_owner_id_param("shopId", declared))


class ClassifyTests(ProfileCase):
    def test_path_words_are_matched_as_words_not_substrings(self):
        self.assertFalse(rules.classify("GET", "/shop/listing/config", {}).list_like)
        self.assertTrue(rules.classify("GET", "/shop/orderList", {}).list_like)
        self.assertFalse(rules.classify("GET", "/shop/pageant", {}).list_like)

    def test_sub_resource_collection_is_not_a_detail(self):
        shape = rules.classify("GET", "/users/{userId}/orders/list", {})
        self.assertTrue(shape.list_like)
        self.assertFalse(shape.detail)
        self.assertTrue(rules.classify("GET", "/orders/{id}", {}).detail)
        self.assertFalse(rules.classify("GET", "/orders/getList", {}).detail)
        self.assertTrue(rules.classify("GET", "/orders/detail", {}).detail)

    def test_pagination_names_come_from_the_profile(self):
        spec = {"parameters": [q("pageNo", "integer"), q("pageSize", "integer"), q("status", "integer")]}
        default = rules.classify("GET", "/orders", spec)
        self.assertFalse(default.paginated)
        self.declare(page_params=["pageNo"], size_params=["pageSize"])
        shape = rules.classify("GET", "/orders", spec)
        self.assertEqual((shape.page_param, shape.size_param), ("pageNo", "pageSize"))
        self.assertTrue(shape.list_like)
        self.assertEqual([p["name"] for p in shape.business_filters], ["status"])

    def test_read_post_is_only_what_the_pack_declares(self):
        body = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["status"],
                            "properties": {"status": {"type": "integer"}, "keyword": {"type": "string"}},
                        }
                    }
                }
            }
        }
        undeclared = rules.classify("POST", "/orders/search", body)
        self.assertFalse(undeclared.read)
        self.assertEqual(undeclared.filters, ())
        self.declare(read_post_paths=["/search$"])
        shape = rules.classify("POST", "/orders/search", body)
        self.assertTrue(shape.read and shape.read_post)
        self.assertEqual([(p["name"], p["in"], p["required"]) for p in shape.filters][0], ("status", "body", True))
        self.assertFalse(rules.classify("POST", "/orders/create", body).read)


class GeneratorIntegrationTests(ProfileCase):
    def test_every_business_filter_gets_at_least_one_f_candidate(self):
        spec = {
            "parameters": [
                q("channel"),
                q("isHot", "integer"),
                q("orderNo"),
                q("status", "integer", enum=[0, 1]),
                q("keyword"),
                q("current", "integer"),
                q("size", "integer"),
            ]
        }
        result = f.derive_for_op("GET", "/items/page", spec, {})
        covered = {c.get("param") for c in result["candidates"]}
        self.assertTrue({"channel", "isHot", "orderNo", "status", "keyword"} <= covered)
        self.assertEqual(by_kind(result, "filter_unclassified")[0]["param"], "channel")
        self.assertEqual(by_kind(result, "enum_each_value")[0]["enumSource"], "schema")
        keys = [c["key"] for c in result["candidates"]]
        self.assertEqual(len(keys), len(set(keys)))

    def test_several_time_ranges_keep_distinct_candidates_and_keys(self):
        spec = {
            "parameters": [
                q("createTimeStart"),
                q("createTimeEnd"),
                q("updateTimeStart"),
                q("updateTimeEnd"),
                q("minAmount", "number"),
                q("maxAmount", "number"),
                q("current", "integer"),
            ]
        }
        result = f.derive_for_op("GET", "/items/page", spec, {})
        self.assertEqual(len(by_kind(result, "time_window")), 2)
        self.assertEqual(kinds(result, "number_range"), ["number_range", "number_range_empty"])
        keys = [c["key"] for c in result["candidates"]]
        self.assertEqual(len(keys), len(set(keys)))
        abnormal = e.derive_for_op("GET", "/items/page", spec, {})
        self.assertEqual(len(by_kind(abnormal, "invalid_time_range")), 2)
        self.assertEqual(len(by_kind(abnormal, "invalid_number_range")), 1)
        self.assertEqual(kinds(abnormal, "injection"), [])
        reconcile = d.derive_for_op("GET", "/items/page", spec, {}, {})
        self.assertEqual(len(by_kind(reconcile, "time_window_reconcile")), 2)

    def test_declared_pagination_names_drive_f_and_e(self):
        spec = {"parameters": [q("pageNo", "integer"), q("pageSize", "integer"), q("status", "integer")]}
        self.assertIsNone(f.derive_for_op("GET", "/orders", spec, {}))
        self.assertEqual(kinds(e.derive_for_op("GET", "/orders", spec, {}), "page_"), [])
        self.declare(page_params=["pageNo"], size_params=["pageSize"])
        filtered = f.derive_for_op("GET", "/orders", spec, {})
        self.assertEqual(by_kind(filtered, "page_size_small")[0]["param"], "pageSize")
        self.assertEqual(by_kind(filtered, "page_dedup")[0]["params"], ["pageNo"])
        abnormal = e.derive_for_op("GET", "/orders", spec, {})
        self.assertEqual(kinds(abnormal, "page_"), ["page_abuse", "page_size_abuse"])
        self.assertIn("pageNo=0", by_kind(abnormal, "page_abuse")[0]["desc"])
        # 分页参数不再被当作业务参数生成非法值候选
        self.assertEqual([c["param"] for c in by_kind(abnormal, "invalid_type")], ["status"])

    def test_read_post_gets_read_candidates_and_no_write_candidates(self):
        spec = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["status"],
                            "properties": {
                                "status": {"type": "integer", "enum": [0, 1]},
                                "keyword": {"type": "string"},
                                "pageNo": {"type": "integer"},
                                "pageSize": {"type": "integer"},
                            },
                        }
                    }
                }
            },
            **json_response(
                {
                    "code": {"type": "integer"},
                    "message": {"type": "string"},
                    "data": {
                        "type": "object",
                        "properties": {
                            "items": {
                                "type": "array",
                                "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                            },
                            "total": {"type": "integer"},
                        },
                    },
                }
            ),
        }
        # 未声明：仍按写接口处理，读系列不生成
        self.assertIsNone(f.derive_for_op("POST", "/orders/search", spec, {}))
        self.assertIsNone(r.derive_for_op("POST", "/orders/search", spec, {}))
        self.assertIn("wrong_content_type", kinds(e.derive_for_op("POST", "/orders/search", spec, {})))

        self.declare(
            read_post_paths=["/search$"],
            page_params=["pageNo"],
            size_params=["pageSize"],
            envelope_fields=["code", "message", "data"],
            page_records_fields=["items"],
        )
        filtered = f.derive_for_op("POST", "/orders/search", spec, {})
        self.assertTrue(filtered["readPost"])
        self.assertEqual({c["in"] for c in filtered["candidates"]}, {"body"})
        self.assertIn("enum_each_value", kinds(filtered))
        contract = r.derive_for_op("POST", "/orders/search", spec, {})
        self.assertEqual(contract["respKind"], "page")
        self.assertEqual(by_kind(contract, "page_envelope")[0]["recordsField"], "items")
        self.assertIn("items", by_kind(contract, "field_contract")[0]["desc"])
        abnormal = e.derive_for_op("POST", "/orders/search", spec, {})
        self.assertEqual(
            kinds(abnormal)[4:],
            ["page_abuse", "page_size_abuse", "missing_required", "invalid_enum", "invalid_type", "injection"],
        )
        for write_only in ("method_not_allowed", "wrong_content_type", "duplicate_submit", "body_missing_required"):
            self.assertNotIn(write_only, kinds(abnormal))
        reconcile = d.derive_for_op("POST", "/orders/search", spec, {}, {})
        self.assertIn("total_reconcile", kinds(reconcile))

    def test_envelope_must_be_declared_before_a_different_shape_is_trusted(self):
        spec = json_response(
            {
                "code": {"type": "integer"},
                "message": {"type": "string"},
                "data": {"type": "object", "properties": {"id": {"type": "string"}}},
            }
        )
        unresolved = r.derive_for_op("GET", "/orders/detail", spec, {})
        self.assertEqual(unresolved["respKind"], "unresolved")
        self.assertIn("candidate_profile.envelope_fields", unresolved["candidates"][0]["expect"])
        self.declare(envelope_fields=["code", "message", "data"])
        self.assertEqual(r.derive_for_op("GET", "/orders/detail", spec, {})["respKind"], "object")

    def test_envelope_data_field_can_be_renamed(self):
        spec = json_response({"status": {"type": "integer"}, "result": {"type": "array", "items": {"type": "string"}}})
        self.declare(envelope_fields=["status", "result"], envelope_data_field="result")
        self.assertEqual(r.derive_for_op("GET", "/tags/list", spec, {})["respKind"], "array")

    def test_write_body_constraints_become_candidates(self):
        spec = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "amount": {"type": "number", "minimum": 0.01, "multipleOf": 0.01},
                                "remark": {"type": "string", "maxLength": 64, "minLength": 1},
                                "mobile": {"type": "string", "pattern": "^1\\d{10}$"},
                            },
                        }
                    }
                }
            }
        }
        result = e.derive_for_op("POST", "/orders/create", spec, {})
        self.assertEqual(
            by_kind(result, "body_number_boundary")[0]["constraints"], {"minimum": 0.01, "multipleOf": 0.01}
        )
        self.assertEqual(
            kinds(result, "body_m") + kinds(result, "body_p"),
            ["body_maxlength", "body_minlength", "body_pattern_violation"],
        )
        self.assertIn("duplicate_submit", kinds(result))

    def test_active_write_note_and_exclusions_are_pack_declared(self):
        spec = {"parameters": [q("current", "integer"), q("status", "integer")]}
        plain = d.derive_for_op("GET", "/ledger/page", spec, {}, {})
        self.assertFalse(plain["activeWrite"])
        self.assertNotIn("note", by_kind(plain, "total_reconcile")[0])
        self.declare(active_write_path_words=["ledger"], exclude_paths=["^/internal/"])
        noted = d.derive_for_op("GET", "/ledger/page", spec, {}, {})
        self.assertTrue(noted["activeWrite"])
        self.assertIn("稳定历史窗口", by_kind(noted, "total_reconcile")[0]["note"])
        self.assertIsNone(d.derive_for_op("GET", "/internal/ledger/page", spec, {}, {}))
        self.assertIsNone(f.derive_for_op("GET", "/internal/ledger/page", spec, {}))
        self.assertIsNone(r.derive_for_op("GET", "/internal/ledger/page", json_response({"a": {"type": "string"}}), {}))

    def test_tree_endpoints_get_filters_but_no_count_reconcile(self):
        spec = {"parameters": [q("status", "integer")]}
        self.assertIn("enum_each_value", kinds(f.derive_for_op("GET", "/dept/tree", spec, {})))
        self.assertIsNone(d.derive_for_op("GET", "/dept/tree", spec, {}, {}))


class EvidenceOrderTests(ProfileCase):
    """形态证据优先级：分页参数 > 成功响应 schema > 路径末段的词。"""

    def test_response_schema_overrides_path_words(self):
        single = json_response(
            {
                "success": {"type": "boolean"},
                "code": {"type": "integer"},
                "msg": {"type": "string"},
                "data": {"type": "object", "properties": {"id": {"type": "string"}}},
            }
        )
        shape = rules.classify("GET", "/tenants/query", single)
        self.assertTrue(shape.detail)
        self.assertFalse(shape.list_like)
        self.assertEqual(shape.shape_source, "response")
        self.assertIn("单对象", shape.conflict)
        self.assertIsNone(f.derive_for_op("GET", "/tenants/query", {**single, "parameters": [q("code")]}, {}))

        listing = json_response(
            {
                "success": {"type": "boolean"},
                "code": {"type": "integer"},
                "msg": {"type": "string"},
                "data": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
            }
        )
        shape = rules.classify("GET", "/rates", listing)
        self.assertTrue(shape.list_like)
        self.assertEqual(shape.shape_source, "response")
        self.assertEqual(rules.classify("GET", "/rates", {}).shape_source, "path")

    def test_only_the_last_literal_segment_names_the_shape(self):
        self.assertFalse(rules.classify("POST", "/open-count/refresh", {}).create_like)
        self.assertTrue(rules.classify("POST", "/orders/create", {}).create_like)
        self.assertFalse(rules.classify("GET", "/list/config", {}).list_like)
        self.assertTrue(rules.classify("GET", "/users/{id}/orders/list", {}).list_like)
        self.assertTrue(rules.classify("GET", "/dict/select", {}).list_like)

    def test_lone_size_is_a_count_cap_not_pagination(self):
        spec = {"parameters": [q("size", "integer"), q("symbol")]}
        shape = rules.classify("GET", "/kline", spec)
        self.assertFalse(shape.paginated)
        self.assertFalse(shape.list_like)
        abnormal = e.derive_for_op("GET", "/kline", spec, {})
        self.assertIn("page_size_abuse", kinds(abnormal))
        self.assertNotIn("page_abuse", kinds(abnormal))

    def test_cursor_pagination_and_missing_total(self):
        self.declare(cursor_params=["afterId"], size_params=["limit"], page_records_fields=["items"])
        spec = {
            "parameters": [q("afterId"), q("limit", "integer"), q("status", "integer")],
            **json_response(
                {
                    "success": {"type": "boolean"},
                    "code": {"type": "integer"},
                    "msg": {"type": "string"},
                    "data": {
                        "type": "object",
                        "properties": {
                            "items": {
                                "type": "array",
                                "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                            },
                            "hasMore": {"type": "boolean"},
                        },
                    },
                }
            ),
        }
        shape = rules.classify("GET", "/orders", spec)
        self.assertEqual((shape.cursor_param, shape.has_total), ("afterId", False))
        self.assertIn("cursor_advance", kinds(f.derive_for_op("GET", "/orders", spec, {})))
        abnormal = kinds(e.derive_for_op("GET", "/orders", spec, {}))
        self.assertIn("cursor_abuse", abnormal)
        self.assertNotIn("page_abuse", abnormal)
        reconcile = kinds(d.derive_for_op("GET", "/orders", spec, {}, {}))
        self.assertNotIn("total_reconcile", reconcile)
        self.assertIn("sample_in_records", reconcile)

    def test_filters_in_body_and_pagination_in_query_keep_their_own_location(self):
        self.declare(read_post_paths=["/deposits$"])
        spec = {
            "parameters": [q("current", "integer"), q("size", "integer")],
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "properties": {"status": {"type": "string", "enum": ["A", "B"]}}}
                    }
                }
            },
        }
        filtered = f.derive_for_op("POST", "/orders/deposits", spec, {})
        self.assertEqual(by_kind(filtered, "enum_each_value")[0]["in"], "body")
        self.assertEqual(by_kind(filtered, "page_size_small")[0]["in"], "query")
        self.assertEqual(by_kind(e.derive_for_op("POST", "/orders/deposits", spec, {}), "page_abuse")[0]["in"], "query")

    def test_several_success_statuses_with_the_same_body_are_one_shape(self):
        body = {"content": {"application/json": {"schema": {"type": "string"}}}}
        same = {"responses": {"200": body, "202": body}}
        result = r.derive_for_op("GET", "/jobs/status", same, {})
        self.assertEqual((result["respKind"], result["successStatuses"]), ("raw_scalar", ["200", "202"]))
        different = {
            "responses": {"200": body, "202": {"content": {"application/json": {"schema": {"type": "integer"}}}}}
        }
        self.assertEqual(r.derive_for_op("GET", "/jobs/status", different, {})["respKind"], "unresolved")


class LandingInfoTests(ProfileCase):
    def test_enum_names_in_description_are_hints_only(self):
        self.assertEqual(rules.enum_from_desc("DEPOSIT或WITHDRAW。"), ["DEPOSIT", "WITHDRAW"])
        self.assertEqual(rules.enum_from_desc("PENDING、PAID、CLOSED"), ["PENDING", "PAID", "CLOSED"])
        self.assertEqual(rules.enum_from_desc("见 API 文档"), [])
        spec = {"parameters": [{**q("orderType"), "description": "DEPOSIT或WITHDRAW。"}, q("current", "integer")]}
        candidate = by_kind(f.derive_for_op("GET", "/orders/page", spec, {}), "enum_each_value")[0]
        self.assertEqual((candidate["enumSource"], candidate["tier"]), ("description", "confirm"))
        invalid = by_kind(e.derive_for_op("GET", "/orders/page", spec, {}), "invalid_enum")[0]
        self.assertTrue(invalid["uncertain"])

    def test_every_candidate_carries_landing_info_and_known_kind(self):
        self.declare(read_post_paths=["/search$"], cursor_params=["afterId"])
        page = json_response(
            {
                "success": {"type": "boolean"},
                "code": {"type": "integer"},
                "msg": {"type": "string"},
                "data": {
                    "type": "object",
                    "properties": {
                        "records": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "integer", "format": "int64"},
                                    "amount": {"type": "number"},
                                    "status": {"type": "string", "enum": ["A"]},
                                    "createTime": {"type": "string", "format": "date-time"},
                                },
                            },
                        },
                        "total": {"type": "integer"},
                    },
                },
            }
        )
        read = {
            "parameters": [
                q("current", "integer"),
                q("size", "integer"),
                q("afterId"),
                q("userId", "integer", format="int64"),
                q("status", "integer", enum=[0, 1]),
                q("keyword"),
                q("channel"),
                q("isHot", "boolean"),
                q("sortField"),
                q("startTime"),
                q("endTime"),
                q("minAmount", "number"),
                q("maxAmount", "number"),
                {**q("orderNo"), "required": True},
            ],
            **page,
        }
        write = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["amount"],
                            "properties": {
                                "amount": {"type": "number", "minimum": 0},
                                "type": {"type": "string", "enum": ["A"]},
                                "remark": {"type": "string", "maxLength": 8, "minLength": 1, "pattern": "^a"},
                            },
                        }
                    }
                }
            }
        }
        results = [
            r.derive_for_op("GET", "/orders/page", read, {}),
            f.derive_for_op("GET", "/orders/page", read, {}),
            e.derive_for_op("GET", "/orders/page", read, {}),
            d.derive_for_op("GET", "/orders/page", read, {}, {}),
            d.derive_for_op("GET", "/orders/statistics", {}, {}, {}),
            d.derive_for_op("GET", "/orders/{id}", {}, {}, {}),
            e.derive_for_op("GET", "/orders/{id}", {"parameters": [{"name": "id", "in": "path"}]}, {}),
            e.derive_for_op("POST", "/orders/create", write, {}),
            e.derive_for_op("POST", "/orders/pay", {"requestBody": {"content": {}}}, {}),
        ]
        seen = set()
        for result in results:
            for candidate in result["candidates"]:
                seen.add(candidate["kind"])
                self.assertIn(candidate["kind"], rules.KIND_META, candidate["kind"])
                self.assertIn(candidate["tier"], rules.TIERS)
                self.assertIn(candidate["mode"], ("safe", "live"))
                self.assertIn(candidate["sample"], ("none", "baseline", "db", "identity"))
                self.assertTrue(candidate["key"].startswith(result["endpoint"] + "|"))
        self.assertGreater(len(seen), 40)

    def test_write_endpoint_candidates_default_to_live_with_a_stated_risk(self):
        spec = {
            "requestBody": {
                "content": {
                    "application/json": {"schema": {"type": "object", "required": ["a"], "properties": {"a": {}}}}
                }
            }
        }
        result = e.derive_for_op("POST", "/orders/pay", spec, {})
        modes = {c["kind"]: c["mode"] for c in result["candidates"]}
        self.assertEqual(modes["no_token"], "live")
        self.assertEqual(modes["body_missing_required"], "live")
        self.assertEqual(modes["method_not_allowed"], "safe")
        self.assertIn("未落库", by_kind(result, "no_token")[0]["writeRisk"])
        duplicate = by_kind(result, "duplicate_submit")[0]
        self.assertTrue(duplicate["uncertain"])
        self.assertNotIn("duplicate_submit", kinds(e.derive_for_op("POST", "/orders/remove", spec, {})))
        read = e.derive_for_op("GET", "/orders/page", {"parameters": [q("current", "integer")]}, {})
        self.assertEqual({c["mode"] for c in read["candidates"]}, {"safe"})

    def test_wire_policy_comes_from_type_and_format_only(self):
        self.assertIsNotNone(rules.wire_policy({"type": "integer", "format": "int64"}))
        self.assertIsNone(rules.wire_policy({"type": "integer", "format": "int32"}))
        self.assertIsNotNone(rules.wire_policy({"type": "number"}))
        self.assertIsNotNone(rules.wire_policy({"type": "string", "format": "date-time"}))
        self.assertIsNone(rules.wire_policy({"type": "string"}))
        spec = json_response(
            {
                "success": {"type": "boolean"},
                "code": {"type": "integer"},
                "msg": {"type": "string"},
                "data": {
                    "type": "object",
                    "properties": {"orderId": {"type": "integer", "format": "int64"}, "title": {"type": "string"}},
                },
            }
        )
        contract = by_kind(r.derive_for_op("GET", "/orders/detail", spec, {}), "field_contract")[0]
        self.assertEqual(contract["wirePolicyFields"], ["orderId"])
        self.assertEqual(contract["tier"], "confirm")
        plain = json_response(
            {
                "success": {"type": "boolean"},
                "code": {"type": "integer"},
                "msg": {"type": "string"},
                "data": {"type": "object", "properties": {"title": {"type": "string"}}},
            }
        )
        self.assertEqual(
            by_kind(r.derive_for_op("GET", "/orders/detail", plain, {}), "field_contract")[0]["tier"], "mechanical"
        )
        self.assertIn("线型", contract["confirmation"])

    def test_tier_filter_and_summary(self):
        spec = {"parameters": [q("channel"), q("keyword"), q("current", "integer"), q("size", "integer")]}
        results = [f.derive_for_op("GET", "/items/page", spec, {})]
        hints = rules.filter_tiers(results, ["hint"])
        self.assertEqual([c["kind"] for c in hints[0]["candidates"]], ["filter_unclassified"])
        self.assertEqual(hints[0]["candidateCount"], 1)
        self.assertEqual(rules.filter_tiers(results, None), results)
        self.assertEqual(rules.filter_tiers([{"candidates": [{"tier": "confirm", "kind": "x"}]}], ["hint"]), [])
        summary = rules.tier_summary(results)
        self.assertIn("可直接落地", summary)
        self.assertIn("filter_unclassified×1", summary)


class AuthSchemeTests(ProfileCase):
    def test_signature_side_gets_signature_candidates_instead_of_token_ones(self):
        role = ("merchant", "用其他商户身份调用", True)
        with (
            patch.object(e, "ROLE_MAP", [("/open", role)]),
            patch.object(e, "ROLE_AUTH", {"/open": {"scheme": "signature", "tenant": False}}),
            patch.object(e, "SELF_SERVICE_ROLES", {"merchant"}),
        ):
            spec = {
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {"type": "object", "properties": {"accountId": {"type": "string"}, "amount": {}}}
                        }
                    }
                }
            }
            result = e.derive_for_op("POST", "/open/withdraws", spec, {})
        found = kinds(result)
        self.assertEqual(found[:5], ["sign_missing", "sign_invalid", "sign_body_tamper", "sign_expired", "sign_replay"])
        for absent in ("no_token", "bad_token", "bad_tenant"):
            self.assertNotIn(absent, found)
        self.assertEqual(result["authScheme"], "signature")
        cross = by_kind(result, "cross_user")
        self.assertEqual([(c["param"], c["in"]) for c in cross], [("accountId", "body")])

    def test_public_operations_are_declared_one_by_one(self):
        with patch.object(e, "PUBLIC_OPERATIONS", {"GET /news/latest", "/health"}):
            self.assertTrue(e.is_public("/news/latest", "GET"))
            self.assertFalse(e.is_public("/news/latest", "POST"))
            self.assertTrue(e.is_public("/health", "POST"))
            self.assertEqual(kinds(e.derive_for_op("GET", "/news/latest", {}, {})), ["public_no_auth"])
        self.assertFalse(e.is_public("/news/latest", "GET"))


class ScorecardCoversTests(unittest.TestCase):
    def test_covers_that_match_no_candidate_are_listed(self):
        import coverage_scorecard as score

        candidates = {
            "R": {},
            "D": {},
            "E": {},
            "F": {
                "GET /items/page": {
                    "candidates": 2,
                    "byKind": {"baseline_no_filter": 1, "exact_match": 1},
                    "keys": ["GET /items/page|baseline_no_filter", "GET /items/page|exact_match|id"],
                }
            },
        }
        covers = {"F": {"GET /items/page|exact_match|id", "GET /items/page|exact_match|renamedParam"}}
        with (
            patch.object(score, "collect_existing_cases", return_value={"F": {"GET /items/page": ["X-F01"]}}),
            patch.object(score, "collect_candidates", return_value=candidates),
            patch.object(score, "collect_covers", return_value=covers),
        ):
            card = score.build_scorecard("", False)
        self.assertEqual(card["F"]["unknownCovers"], ["GET /items/page|exact_match|renamedParam"])
        self.assertEqual((card["F"]["kindRealized"], card["F"]["kindTotal"]), (1, 2))
        self.assertEqual(card["R"]["unknownCovers"], [])


class AcceptanceRegressionTests(ProfileCase):
    """mock 项目端到端验收发现的问题，逐条固定。"""

    def test_endpoints_with_only_pagination_or_cursor_still_get_f_candidates(self):
        self.declare(cursor_params=["afterId"], size_params=["limit", "size"])
        cursor_only = {"parameters": [q("afterId"), q("limit", "integer")]}
        self.assertEqual(
            kinds(f.derive_for_op("GET", "/orders", cursor_only, {})),
            ["baseline_no_filter", "page_size_small", "cursor_advance"],
        )
        page_only = {"parameters": [q("current", "integer"), q("size", "integer")]}
        self.assertIn("page_dedup", kinds(f.derive_for_op("GET", "/orders", page_only, {})))
        self.assertIsNone(f.derive_for_op("GET", "/orders", {}, {}))

    def test_baseline_names_required_params_and_epoch_time_asks_for_the_unit(self):
        spec = {
            "parameters": [
                {**q("symbol"), "required": True},
                q("size", "integer"),
                q("startTime", "integer", format="int64"),
                q("endTime", "integer", format="int64"),
            ]
        }
        result = f.derive_for_op("GET", "/market/list", spec, {})
        baseline = by_kind(result, "baseline_no_filter")[0]
        self.assertEqual(baseline["requiredParams"], ["symbol"])
        self.assertIn("单位", by_kind(result, "time_window")[0]["rules"])

    def test_array_responses_have_no_total_to_reconcile(self):
        spec = {
            "parameters": [q("symbol")],
            "responses": {
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "array",
                                "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                            }
                        }
                    }
                }
            },
        }
        spec["parameters"] += [q("status", "integer", enum=[0, 1]), q("startTime"), q("endTime")]
        found = kinds(d.derive_for_op("GET", "/market/list", spec, {}, {}))
        self.assertEqual(found, ["sample_in_records"])

    def test_e_param_candidates_always_say_where_the_param_lives(self):
        write = {
            "parameters": [{"name": "id", "in": "path"}, q("force", "integer")],
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["amount"],
                            "properties": {"amount": {"type": "number"}},
                        }
                    }
                }
            },
        }
        for result in (
            e.derive_for_op("PUT", "/orders/{id}", write, {}),
            e.derive_for_op("GET", "/orders/page", {"parameters": [q("current", "integer"), q("keyword")]}, {}),
        ):
            for candidate in result["candidates"]:
                if candidate.get("param") and "+" not in candidate["param"]:
                    self.assertIn(candidate.get("in"), ("query", "body", "path"), candidate)
        located = {
            (c["kind"], c["param"]): c["in"]
            for c in e.derive_for_op("PUT", "/orders/{id}", write, {})["candidates"]
            if c.get("param")
        }
        self.assertEqual(located[("body_missing_required", "amount")], "body")
        self.assertEqual(located[("invalid_type", "force")], "query")
        self.assertEqual(located[("resource_not_found", "id")], "path")

    def test_single_resource_looked_up_by_code_gets_a_not_found_candidate(self):
        single = json_response(
            {
                "success": {"type": "boolean"},
                "code": {"type": "integer"},
                "msg": {"type": "string"},
                "data": {"type": "object", "properties": {"name": {"type": "string"}}},
            }
        )
        result = e.derive_for_op("GET", "/tenants/query", {**single, "parameters": [q("tenantCode")]}, {})
        self.assertEqual(by_kind(result, "resource_not_found")[0]["param"], "tenantCode")
        self.assertIn("单对象", r.derive_for_op("GET", "/tenants/query", single, {})["shapeConflict"])

    def test_invalid_profile_is_a_clean_cli_error_for_every_generator(self):
        import contextlib
        import io

        for module in (r, f, e, d):
            err = io.StringIO()
            with (
                self.subTest(module=module.__name__),
                patch.object(
                    rules,
                    "active_profile",
                    side_effect=rules.CandidateProfileError("candidate_profile.page_params 声明后不能为空"),
                ),
                patch("sys.argv", [module.__name__]),
                contextlib.redirect_stderr(err),
                self.assertRaises(SystemExit) as raised,
            ):
                module.main()
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("page_params", err.getvalue())


class ScorecardIndexTests(unittest.TestCase):
    def _card(self, existing, covers):
        import coverage_scorecard as score

        candidates = {
            "R": {},
            "D": {},
            "F": {},
            "E": {
                "POST /pay": {
                    "candidates": 1,
                    "byKind": {"duplicate_submit": 1},
                    "keys": ["POST /pay|duplicate_submit"],
                }
            },
        }
        with (
            patch.object(score, "collect_existing_cases", return_value=existing),
            patch.object(score, "collect_candidates", return_value=candidates),
            patch.object(score, "collect_covers", return_value=covers),
        ):
            return score.build_scorecard("", False)

    def test_endpoint_rate_is_unknown_without_a_coverage_index(self):
        self.assertIsNone(self._card({}, {})["E"]["realizationRate"])
        self.assertEqual(self._card({"E": {"POST /pay": ["X-E01"]}}, {})["E"]["realizationRate"], 100.0)

    def test_covers_declared_by_live_cases_count_and_their_typos_are_listed(self):
        card = self._card({}, {"OTHER": {"POST /pay|duplicate_submit", "POST /pay|typo"}})
        self.assertEqual((card["E"]["kindRealized"], card["E"]["kindRate"]), (1, 100.0))
        self.assertEqual(card["E"]["unknownCovers"], [])
        self.assertEqual(card["OTHER"]["unknownCovers"], ["POST /pay|typo"])
        self.assertNotIn("OTHER", self._card({}, {"OTHER": {"POST /pay|duplicate_submit"}}))


class IsolatedTrialRegressionTests(ProfileCase):
    """隔离项目复验（mock 服务 + 合成 Spring 源码快照）发现的问题，逐条固定。"""

    def tearDown(self):
        rules.use_contract_source({})

    def test_snapshot_gaps_push_every_candidate_of_that_endpoint_to_confirm(self):
        spec = {
            "parameters": [q("keyword"), q("current", "integer")],
            "x-platform-unresolved-inputs": ["query 对象 PageQuery 未解析"],
        }
        for result in (
            f.derive_for_op("GET", "/users/userPage", spec, {}),
            e.derive_for_op("GET", "/users/userPage", spec, {}),
        ):
            self.assertTrue(result["candidates"])
            for candidate in result["candidates"]:
                self.assertNotEqual(candidate["tier"], "mechanical", candidate["kind"])
                # 拒绝类 E 候选还可能带「error_contract 未声明」的缺口，快照缺口总在第一位
                self.assertEqual(candidate["inputGaps"][0], "query 对象 PageQuery 未解析")
        partial = {
            "responses": {
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "x-platform-partial": "父类 BaseEntity 不在源码根内",
                                "properties": {"id": {"type": "string"}},
                            }
                        }
                    }
                }
            }
        }
        contract = r.derive_for_op("GET", "/users/detail", partial, {})
        self.assertEqual(rules.spec_gaps(partial), ["父类 BaseEntity 不在源码根内"])
        self.assertTrue(all(c["tier"] != "mechanical" for c in contract["candidates"]))
        clean = f.derive_for_op("GET", "/users/userPage", {"parameters": spec["parameters"]}, {})
        self.assertNotIn("inputGaps", clean["candidates"][0])

    def test_low_confidence_snapshot_also_downgrades_declared_boundaries(self):
        rules.use_contract_source({"x-platform-contract-source": {"origin": "static-source", "confidence": "low"}})
        spec = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "amount": {"type": "number", "minimum": 0.01},
                                "remark": {"type": "string", "maxLength": 8, "minLength": 1, "pattern": "^a"},
                            },
                        }
                    }
                }
            }
        }
        result = e.derive_for_op("POST", "/orders/create", spec, {})
        for kind in ("body_number_boundary", "body_maxlength", "body_minlength", "body_pattern_violation"):
            candidate = by_kind(result, kind)[0]
            self.assertEqual((candidate["tier"], candidate["contractConfidence"]), ("confirm", "low"), kind)
            self.assertIn("边界与格式", candidate["confirmation"])
        # 与声明无关的候选不受影响
        self.assertNotIn("contractConfidence", by_kind(result, "wrong_content_type")[0])

    def test_size_with_a_huge_declared_default_is_not_a_mechanical_probe(self):
        spec = {"parameters": [q("symbol"), q("size", "integer", default=2147483647)]}
        probe = by_kind(e.derive_for_op("GET", "/market/kline", spec, {}), "page_size_abuse")[0]
        self.assertEqual(probe["tier"], "confirm")
        self.assertIn("2147483647", probe["note"])
        normal = {"parameters": [q("symbol"), q("size", "integer", default=10)]}
        self.assertEqual(
            by_kind(e.derive_for_op("GET", "/market/kline", normal, {}), "page_size_abuse")[0]["tier"], "mechanical"
        )

    def test_range_inversion_candidates_carry_their_location(self):
        self.declare(read_post_paths=["/search$"])
        spec = {
            "parameters": [q("current", "integer")],
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {"startDate": {"type": "string"}, "endDate": {"type": "string"}},
                        }
                    }
                }
            },
        }
        result = e.derive_for_op("POST", "/orders/search", spec, {})
        self.assertEqual(by_kind(result, "invalid_time_range")[0]["in"], "body")

    def test_epoch_time_hints_reach_every_time_candidate(self):
        spec = {
            "parameters": [
                q("symbol"),
                q("startTime", "integer", format="int64"),
                q("endTime", "integer", format="int64"),
            ]
        }
        result = f.derive_for_op("GET", "/market/list", spec, {})
        for kind in ("time_window", "time_from_only", "time_to_only", "time_future_empty"):
            self.assertIn("单位", by_kind(result, kind)[0]["rules"], kind)
        self.assertEqual(by_kind(result, "time_future_empty")[0]["tier"], "confirm")
        text = f.derive_for_op("GET", "/market/list", {"parameters": [q("startDate"), q("endDate")]}, {})
        self.assertEqual(by_kind(text, "time_future_empty")[0]["tier"], "mechanical")

    def test_exports_are_never_mechanical_filters_and_files_are_not_reconciled(self):
        csv = {"200": {"content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}}}
        spec = {"parameters": [q("status", "integer", enum=[0, 1])], "responses": csv}
        filtered = f.derive_for_op("GET", "/orders/export", spec, {})
        self.assertTrue(all(c["tier"] != "mechanical" for c in filtered["candidates"]))
        self.assertIn("导出", filtered["candidates"][0]["confirmation"])
        self.assertIsNone(d.derive_for_op("GET", "/orders/export", spec, {}, {}))
        self.assertIsNone(d.derive_for_op("GET", "/orders/export/detail", {"responses": csv}, {}, {}))

    def test_scalar_array_responses_get_no_sample_lookup(self):
        lines = {
            "parameters": [q("symbol")],
            "responses": {
                "200": {"content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}}}
            },
        }
        self.assertIsNone(d.derive_for_op("GET", "/market/list", lines, {}, {}))
        rows = {
            "parameters": [q("symbol")],
            "responses": {
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "array",
                                "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                            }
                        }
                    }
                }
            },
        }
        self.assertEqual(kinds(d.derive_for_op("GET", "/market/list", rows, {}, {})), ["sample_in_records"])

    def test_role_map_errors_surface_as_cli_errors_with_exit_code_2(self):
        import contextlib
        import io

        with patch.object(e, "ROLE_MAP_ERROR", "e_series_role_map 条目无效：prefix 必须是以 / 开头"):
            with self.assertRaises(ValueError):
                e.derive_for_op("GET", "/x", {}, {})
            err = io.StringIO()
            with (
                patch("sys.argv", ["gen_e_series_candidates.py"]),
                contextlib.redirect_stderr(err),
                self.assertRaises(SystemExit) as raised,
            ):
                e.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("prefix", err.getvalue())


class ScalarArrayFilterTests(ProfileCase):
    def test_f_candidates_on_scalar_array_responses_need_confirmation(self):
        spec = {
            "parameters": [q("symbol"), q("size", "integer"), q("startDate"), q("endDate")],
            "responses": {
                "200": {"content": {"application/json": {"schema": {"type": "array", "items": {"type": "string"}}}}}
            },
        }
        result = f.derive_for_op("GET", "/market/list", spec, {})
        self.assertTrue(result["candidates"])
        self.assertTrue(all(c["tier"] != "mechanical" for c in result["candidates"]))
        self.assertIn("string 数组", result["candidates"][0]["confirmation"])


if __name__ == "__main__":
    unittest.main()
