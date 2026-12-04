"""分层错误契约：声明校验、响应分类、按类别判定拒绝，以及 E 候选与建议工具的衔接。"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths  # noqa: F401
import candidate_rules as rules
import error_contract as ec
import error_contract_profile as profile_tool
import gen_e_series_candidates as e
import manifest_schema
from check_e_coverage_gap import error_contract_summary
from response_envelope import register_response_envelope
from security_helpers import (
    assert_error_category,
    assert_unauthorized,
    register_auth_reject_codes,
    sub_error_category,
    sub_error_expect,
)

# HTTP 状态码风格：网关只回状态，框架回默认错误 body，业务回 {code, message}
STATUS_STYLE = {
    "gateway": {
        "rules": [
            {"category": "unauthenticated", "http_status": [401]},
            {"category": "forbidden", "http_status": [403]},
            {"category": "rate_limited", "http_status": [429]},
            {"category": "server_error", "http_status": ["5xx"]},
        ]
    },
    "framework": {
        "body_fields": ["timestamp", "status", "error", "path"],
        "code_field": "status",
        "message_field": "error",
        "rules": [
            {"category": "validation", "http_status": [400]},
            {"category": "not_found", "http_status": [404]},
            {"category": "method_not_allowed", "http_status": [405]},
            {"category": "unsupported_media_type", "http_status": [415]},
        ],
    },
    "business": {
        "body_fields": ["code", "message"],
        "code_field": "code",
        "message_field": "message",
        "rules": [
            {"category": "forbidden", "http_status": [403], "codes": ["ACCESS_DENIED"]},
            {"category": "not_found", "http_status": [404], "code_ranges": [[4040, 4049]]},
            {"category": "validation", "http_status": [400, 422], "message_pattern": "^invalid "},
        ],
    },
}

# HTTP 200 + 业务失败码风格：信封 {success, code, msg, data}
ENVELOPE_STYLE = {
    "gateway": {"body": "non_json", "rules": [{"category": "rate_limited", "http_status": [429]}]},
    "business": {
        "body_fields": ["success", "code", "msg"],
        "code_field": "code",
        "message_field": "msg",
        "rules": [
            {"category": "unauthenticated", "codes": [40100]},
            {"category": "forbidden", "codes": [40300]},
            {"category": "validation", "code_ranges": [[40000, 40099]]},
            {"category": "not_found", "codes": [40400]},
        ],
    },
    "success": {"field": "success", "equals": True},
}


def framework_body(status, error):
    return {"timestamp": "2026-01-01T00:00:00Z", "status": status, "error": error, "path": "/v1/items"}


def envelope(code, msg="", success=False, data=None):
    return {"success": success, "code": code, "msg": msg, "data": data}


class ContractCase(unittest.TestCase):
    def without_envelope(self):
        # 导入生成器会装载 demo Pack 并登记它的信封；HTTP 状态码风格的项目没有信封
        previous = register_response_envelope(None)
        self.addCleanup(register_response_envelope, previous)

    def use(self, declaration):
        previous = ec.register_error_contract(copy.deepcopy(declaration))
        self.addCleanup(ec.register_error_contract, previous)
        return ec.get_error_contract()


class DeclarationTests(unittest.TestCase):
    def test_both_styles_parse_and_list_declared_categories(self):
        status = ec.parse_error_contract(STATUS_STYLE)
        self.assertEqual(status.declared_categories()["forbidden"], ("gateway", "business"))
        self.assertEqual(
            ec.parse_error_contract(ENVELOPE_STYLE).declared_categories()["unauthenticated"], ("business",)
        )
        self.assertIsNone(ec.parse_error_contract(None))

    def test_invalid_declarations_fail_closed(self):
        bad = {
            "未知字段": {"gateway": {"rules": [{"category": "forbidden", "http_status": [403]}]}, "extra": 1},
            "无效类别": {"gateway": {"rules": [{"category": "teapot", "http_status": [418]}]}},
            "没有识别条件": {"gateway": {"rules": [{"category": "forbidden"}]}},
            "业务层不写形状": {"business": {"code_field": "code", "rules": [{"category": "forbidden", "codes": [1]}]}},
            "按码识别却没有码字段": {
                "business": {"body_fields": ["code"], "rules": [{"category": "forbidden", "codes": [1]}]}
            },
            "只写 2xx": {
                "business": {"body_fields": ["code"], "rules": [{"category": "forbidden", "http_status": [200]}]}
            },
            "码段倒置": {
                "business": {
                    "body_fields": ["code"],
                    "code_field": "code",
                    "rules": [{"category": "validation", "code_ranges": [[9, 1]]}],
                }
            },
            "无效正则": {
                "business": {
                    "body_fields": ["m"],
                    "message_field": "m",
                    "rules": [{"category": "validation", "message_pattern": "("}],
                }
            },
            "无效状态": {"gateway": {"rules": [{"category": "forbidden", "http_status": [True]}]}},
            "无层": {"success": {"field": "ok"}},
            "期望层无效": {
                "gateway": {"rules": [{"category": "forbidden", "http_status": [403]}]},
                "expectations": {"no_token": {"layers": ["proxy"]}},
            },
        }
        for label, declaration in bad.items():
            with self.subTest(label), self.assertRaises(ec.ErrorContractError):
                ec.parse_error_contract(declaration)

    def test_manifest_schema_accepts_the_declarations_and_flags_bad_categories(self):
        schema = manifest_schema.load_schema()
        field = schema["properties"]["error_contract"]
        for declaration in (STATUS_STYLE, ENVELOPE_STYLE):
            self.assertEqual(manifest_schema._errors(declaration, field, schema, "error_contract"), [])
        broken = copy.deepcopy(STATUS_STYLE)
        broken["gateway"]["rules"][0]["category"] = "teapot"
        self.assertTrue(manifest_schema._errors(broken, field, schema, "error_contract"))


class StatusStyleClassificationTests(ContractCase):
    def setUp(self):
        self.without_envelope()
        self.contract = self.use(STATUS_STYLE)

    def test_each_layer_is_recognised_by_its_body_shape(self):
        cases = [
            (401, {"_parse_error": True, "_content_type": "text/html"}, "gateway", "unauthenticated"),
            (429, {}, "gateway", "rate_limited"),
            (400, framework_body(400, "Bad Request"), "framework", "validation"),
            (415, framework_body(415, "Unsupported Media Type"), "framework", "unsupported_media_type"),
            (403, {"code": "ACCESS_DENIED", "message": "denied"}, "business", "forbidden"),
            (404, {"code": 4041, "message": "item missing"}, "business", "not_found"),
            (422, {"code": "X", "message": "invalid name"}, "business", "validation"),
        ]
        for status, body, layer, category in cases:
            with self.subTest(status=status, layer=layer):
                result = ec.classify_response(status, body)
                self.assertEqual((result.outcome, result.layer, result.category), ("error", layer, category))

    def test_owned_body_without_a_matching_rule_is_unclassified_not_another_layer(self):
        # 业务 body 配 401：不落到网关的 401 规则，避免把业务失败当成认证生效
        result = ec.classify_response(401, {"code": "SOMETHING", "message": "x"})
        self.assertEqual((result.outcome, result.layer), ("unclassified", "business"))
        self.assertIsNone(ec.judge_error(401, {"code": "SOMETHING", "message": "x"}, ["unauthenticated"])[0])

    def test_plain_success_without_envelope_is_success(self):
        self.assertEqual(ec.classify_response(200, {"id": 1, "name": "a"}).outcome, "success")
        self.assertEqual(ec.classify_response(204, {}).outcome, "success")

    def test_codes_compare_by_raw_json_type(self):
        self.assertEqual(ec.classify_response(404, {"code": "4041", "message": "x"}).outcome, "unclassified")
        self.assertEqual(ec.classify_response(404, {"code": True, "message": "x"}).outcome, "unclassified")


class EnvelopeStyleClassificationTests(ContractCase):
    def setUp(self):
        self.use(ENVELOPE_STYLE)

    def test_http_200_business_failures_are_classified(self):
        self.assertEqual(ec.classify_response(200, envelope(40100, "未登录")).category, "unauthenticated")
        self.assertEqual(ec.classify_response(200, envelope(40012, "参数错误")).category, "validation")
        self.assertEqual(ec.classify_response(200, envelope(0, "ok", True, {"id": 1})).outcome, "success")
        self.assertEqual(ec.classify_response(200, envelope(50001, "busy")).outcome, "unclassified")
        self.assertEqual(ec.classify_response(429, {"_parse_error": True}).category, "rate_limited")

    def test_success_flag_is_compared_by_json_type(self):
        self.assertEqual(ec.classify_response(200, {**envelope(0), "success": "true"}).outcome, "unclassified")


class JudgeTests(ContractCase):
    def setUp(self):
        self.without_envelope()
        self.use(ENVELOPE_STYLE)

    def test_verdicts(self):
        judge = ec.judge_error
        self.assertTrue(judge(200, envelope(40100), ["unauthenticated"])[0])
        ok, detail, _ = judge(200, envelope(40001, "参数错误"), ["unauthenticated"])
        self.assertFalse(ok)
        self.assertIn("类别不符", detail)
        ok, detail, _ = judge(200, envelope(0, "ok", True, {"id": 1}), ["forbidden"])
        self.assertFalse(ok)
        self.assertIn("意外成功", detail)
        self.assertTrue(judge(200, envelope(0, "ok", True, []), ["validation"], allow_success="结果为空")[0])
        self.assertIsNone(judge(200, envelope(50001), ["validation"])[0])
        self.assertIsNone(judge(0, {"_transport_error": True}, ["validation"])[0])
        self.assertIsNone(judge(200, {"_response_incomplete": True, "_parse_error": True}, ["validation"])[0])
        self.assertFalse(judge(502, {"_parse_error": True}, ["validation"])[0])
        self.assertFalse(judge(500, envelope(40001), ["validation"])[0])

    def test_layer_restriction(self):
        self.use(STATUS_STYLE)
        body = framework_body(400, "Bad Request")
        self.assertTrue(ec.judge_error(400, body, ["validation"])[0])
        ok, detail, _ = ec.judge_error(400, body, ["validation"], layers=["business"])
        self.assertFalse(ok)
        self.assertIn("抛出层不符", detail)

    def test_stack_leaks_fail_even_on_the_expected_category(self):
        leaky = [
            envelope(40001, "java.lang.IllegalArgumentException: bad"),
            envelope(40001, "at com.example.web.ItemController.list(ItemController.java:42)"),
            {**envelope(40001, "bad"), "trace": "x"},
            envelope(40001, 'Traceback (most recent call last):\n  File "a.py", line 1, in <module>'),
            envelope(40001, "SQLSTATE[42000]"),
        ]
        for body in leaky:
            with self.subTest(body["msg"][:20]):
                ok, detail, _ = ec.judge_error(200, body, ["validation"])
                self.assertFalse(ok)
                self.assertIn("泄露", detail)
        self.assertIsNone(ec.detect_leak(envelope(40001, "参数 name 格式错误")))

    def test_without_a_contract(self):
        ec.register_error_contract(None)
        self.assertIsNone(ec.judge_error(400, {"x": 1}, ["validation"])[0])
        self.assertTrue(ec.judge_error(400, {"x": 1}, ["validation"], contract_required=False)[0])
        self.assertFalse(ec.judge_error(503, {"x": 1}, ["validation"], contract_required=False)[0])
        self.assertFalse(ec.judge_error(200, {"x": 1}, ["validation"], contract_required=False)[0])

    def test_unknown_expectations_raise(self):
        with self.assertRaises(ValueError):
            ec.judge_error(200, {}, ["teapot"])
        with self.assertRaises(ValueError):
            ec.judge_error(200, {}, [])


class _Envelope:
    def is_ok(self, body):
        return isinstance(body, dict) and body.get("code") == 0

    def is_reject(self, body, code=None):
        return isinstance(body, dict) and body.get("code") not in (0, None)

    def business_code(self, body):
        return body.get("code") if isinstance(body, dict) else None

    def message(self, body):
        return body.get("message", "") if isinstance(body, dict) else ""

    def data(self, body):
        return body.get("data") if isinstance(body, dict) else None

    def normalize_code(self, value):
        try:
            return int(value) if value is not None and not isinstance(value, bool) else None
        except (TypeError, ValueError):
            return None


class SecurityHelperTests(ContractCase):
    def setUp(self):
        previous = register_response_envelope(_Envelope())
        self.addCleanup(register_response_envelope, previous)

    def test_assert_unauthorized_uses_the_contract_and_keeps_legacy_codes(self):
        self.use(
            {
                "business": {
                    "body_fields": ["code", "message"],
                    "code_field": "code",
                    "message_field": "message",
                    "rules": [
                        {"category": "unauthenticated", "http_status": [401], "codes": [40100]},
                        {"category": "validation", "http_status": [400], "codes": [40000]},
                    ],
                }
            }
        )
        self.assertTrue(assert_unauthorized({"code": 40100, "message": "未登录"}, http_status=401)[0])
        self.assertFalse(assert_unauthorized({"code": 40000, "message": "参数错误"}, http_status=400)[0])
        self.assertFalse(assert_unauthorized({"code": 0, "data": {}, "message": ""}, http_status=200)[0])
        # 契约未覆盖的码退回旧规则：register_auth_reject_codes 登记过的码仍认作未认证
        legacy = {"code": 40199, "message": "token 过期"}
        self.assertFalse(assert_unauthorized(legacy, http_status=401)[0])
        previous = register_auth_reject_codes([40199])
        self.addCleanup(register_auth_reject_codes, previous)
        self.assertTrue(assert_unauthorized(legacy, http_status=401)[0])
        # 没有 HTTP 状态时契约无法判定，只走旧规则
        self.assertTrue(assert_unauthorized(legacy)[0])

    def test_sub_entries_mark_undecidable_results_incomplete(self):
        self.use(ENVELOPE_STYLE)
        sub = sub_error_category("X-E01", envelope(50001), http_status=200, categories=["validation"])
        self.assertEqual((sub["ok"], sub["status"]), (None, "incomplete"))
        expect = {"categories": ["unauthenticated"], "contractRequired": True, "contract": "declared"}
        self.assertTrue(sub_error_expect("X-E02", envelope(40100), http_status=200, expect=expect)["ok"])
        self.assertFalse(sub_error_expect("X-E03", envelope(40300), http_status=200, expect=expect)["ok"])
        ok, _ = assert_error_category(envelope(0, success=True, data=[]), http_status=200, categories=["validation"])
        self.assertFalse(ok)


class CandidateExpectationTests(unittest.TestCase):
    def setUp(self):
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)

    def derive(self, method, path, spec, contract):
        with patch.object(e, "ERROR_CONTRACT", ec.parse_error_contract(contract)):
            return e.derive_for_op(method, path, spec, {})

    def test_expectation_table_is_consistent(self):
        for kind, (categories, _, _) in rules.E_ERROR_EXPECTATIONS.items():
            self.assertIn(kind, rules.KIND_META, kind)
            self.assertEqual(rules.KIND_META[kind][0] in rules.TIERS, True)
            self.assertTrue(set(categories) <= set(ec.CATEGORIES), kind)

    def test_without_a_contract_rejection_candidates_need_confirmation(self):
        spec = {"parameters": [{"name": "current", "in": "query", "schema": {"type": "integer"}}]}
        result = self.derive("GET", "/v1/items/page", spec, None)
        self.assertEqual(result["errorContract"], "missing")
        no_token = [c for c in result["candidates"] if c["kind"] == "no_token"][0]
        self.assertEqual(no_token["tier"], "confirm")
        self.assertEqual(no_token["errorExpect"]["contract"], "missing")
        self.assertIn("error_contract 未声明 unauthenticated 类拒绝", no_token["inputGaps"])
        # 「拒绝或安全兜底」类候选不依赖契约，仍可直接落地
        abuse = [c for c in result["candidates"] if c["kind"] == "page_abuse"][0]
        self.assertEqual(abuse["tier"], "mechanical")
        self.assertFalse(abuse["errorExpect"]["contractRequired"])
        self.assertNotIn("inputGaps", abuse)

    def test_with_a_contract_candidates_carry_categories_and_stay_mechanical(self):
        spec = {
            "parameters": [{"name": "current", "in": "query", "schema": {"type": "integer"}}],
            "security": [{"bearer": []}],
        }
        result = self.derive("GET", "/v1/items/page", spec, ENVELOPE_STYLE)
        no_token = [c for c in result["candidates"] if c["kind"] == "no_token"][0]
        self.assertEqual(no_token["tier"], "mechanical")
        self.assertEqual(
            no_token["errorExpect"],
            {"categories": ["unauthenticated"], "contractRequired": True, "contract": "declared"},
        )
        self.assertNotIn("inputGaps", no_token)

    def test_method_not_allowed_is_upgraded_when_the_category_is_declared(self):
        spec = {
            "requestBody": {
                "content": {"application/json": {"schema": {"type": "object", "properties": {"a": {"type": "string"}}}}}
            }
        }
        without = [
            c
            for c in self.derive("POST", "/v1/items/create", spec, ENVELOPE_STYLE)["candidates"]
            if c["kind"] == "method_not_allowed"
        ][0]
        self.assertEqual(without["tier"], "confirm")
        self.assertTrue(without["uncertain"])
        with_405 = [
            c
            for c in self.derive("POST", "/v1/items/create", spec, STATUS_STYLE)["candidates"]
            if c["kind"] == "method_not_allowed"
        ][0]
        self.assertEqual(with_405["tier"], "mechanical")
        self.assertEqual(with_405["errorExpect"]["contract"], "declared")
        self.assertEqual(with_405["mode"], "safe")

    def test_pack_expectations_override_categories_and_layers(self):
        declaration = {**copy.deepcopy(STATUS_STYLE), "expectations": {"no_token": {"layers": ["gateway"]}}}
        result = self.derive("GET", "/v1/items/detail", {}, declaration)
        no_token = [c for c in result["candidates"] if c["kind"] == "no_token"][0]
        self.assertEqual(no_token["errorExpect"]["layers"], ["gateway"])
        self.assertEqual(rules.error_expectation("public_no_auth"), None)

    def test_gap_summary_counts_missing_categories(self):
        spec = {"parameters": [{"name": "current", "in": "query", "schema": {"type": "integer"}}]}
        candidates = self.derive("GET", "/v1/items/page", spec, None)["candidates"]
        summary = error_contract_summary(candidates)
        self.assertGreater(summary["candidatesMissingContract"], 0)
        self.assertGreater(summary["candidatesBlockedByContract"], 0)
        self.assertIn("unauthenticated", summary["missingByCategory"])
        declared = error_contract_summary(self.derive("GET", "/v1/items/page", spec, ENVELOPE_STYLE)["candidates"])
        self.assertEqual(declared["candidatesBlockedByContract"], 0)


def oas(paths):
    return {"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": paths}


def media(schema=None, example=None, kind="application/json"):
    out = {"schema": schema or {}}
    if example is not None:
        out["example"] = example
    return {"content": {kind: out}}


class SuggestToolTests(unittest.TestCase):
    def setUp(self):
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)

    def document(self):
        framework = {
            "type": "object",
            "properties": {k: {"type": "string"} for k in ("timestamp", "status", "error", "path")},
        }
        env = {"type": "object", "properties": {k: {} for k in ("success", "code", "msg", "data")}}
        return oas(
            {
                "/v1/items": {
                    "get": {
                        "responses": {
                            "200": media(env, envelope(40100, "未登录")),
                            "400": media(framework),
                            "401": {"description": "gateway", "content": {"text/html": {}}},
                            "403": media(env, envelope(40300, "无权限")),
                            "429": {"description": "rate limited"},
                        }
                    }
                },
                "/v1/items/create": {
                    "post": {
                        "responses": {"200": media(env)},
                        "requestBody": media({"type": "object", "properties": {"a": {"type": "string"}}}),
                    }
                },
            }
        )

    def test_suggestion_splits_layers_by_shape_and_keeps_2xx_codes_pending(self):
        report = profile_tool.analyse(self.document(), rules.active_profile(), None)
        suggested = report["suggested"]
        self.assertEqual(
            [rule["category"] for rule in suggested["gateway"]["rules"]], ["unauthenticated", "rate_limited"]
        )
        self.assertEqual(suggested["framework"]["body_fields"], ["error", "path", "status", "timestamp"])
        self.assertEqual(suggested["framework"]["rules"], [{"category": "validation", "http_status": [400]}])
        self.assertEqual(suggested["business"]["code_field"], "code")
        self.assertEqual(
            suggested["business"]["rules"], [{"category": "forbidden", "codes": [40300], "http_status": [403]}]
        )
        self.assertNotIn("body", suggested["gateway"])  # 429 没有 body，网关不限定形态
        self.assertEqual([item["code"] for item in report["pendingBusinessCodes"]], [40100])
        self.assertIn("unauthenticated", report["gaps"]["neededByCandidates"])
        self.assertTrue(report["gaps"]["candidatesMissingContract"])
        self.assertIn("接口未声明任何 4xx/5xx 响应", {item["issue"] for item in report["oasQuality"]})
        ec.parse_error_contract(suggested)  # 建议本身可直接装载

    def test_a_second_json_error_shape_becomes_the_business_candidate_without_an_envelope(self):
        framework = {
            "type": "object",
            "properties": {k: {"type": "string"} for k in ("timestamp", "status", "error", "path")},
        }
        business = {"type": "object", "properties": {"code": {}, "message": {"type": "string"}}}
        document = oas(
            {
                "/v1/items": {
                    "get": {
                        "responses": {
                            "200": media({"type": "object", "properties": {"id": {}}}),
                            "400": media(framework),
                            "401": {"description": "gateway", "content": {"text/html": {}}},
                            "404": media(business, {"code": 4041, "message": "missing"}),
                        }
                    }
                },
                "/v1/items/detail": {"get": {"responses": {"400": media(framework)}}},
            }
        )
        report = profile_tool.analyse(document, rules.active_profile(), None)
        suggested = report["suggested"]
        self.assertEqual(
            suggested["gateway"], {"body": "non_json", "rules": [{"category": "unauthenticated", "http_status": [401]}]}
        )
        self.assertEqual(suggested["framework"]["body_fields"], ["error", "path", "status", "timestamp"])
        self.assertEqual(suggested["business"]["body_fields"], ["code", "message"])
        self.assertEqual(
            suggested["business"]["rules"], [{"category": "not_found", "codes": [4041], "http_status": [404]}]
        )
        self.assertNotIn("success", suggested)
        ec.parse_error_contract(suggested)

    def test_samples_are_classified_against_the_active_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "samples.json"
            path.write_text(
                json.dumps(
                    [
                        {"status": 200, "body": envelope(40100, "未登录"), "endpoint": "GET /v1/items"},
                        {"status": 200, "body": envelope(40999, "余额不足")},
                        {"status": 500, "body": envelope(1, "java.lang.NullPointerException")},
                    ]
                ),
                encoding="utf-8",
            )
            samples = profile_tool.load_samples(path)
        contract = ec.parse_error_contract(ENVELOPE_STYLE)
        report = profile_tool.analyse(self.document(), rules.active_profile(), contract, samples=samples)
        outcomes = report["samples"]["byOutcome"]
        self.assertEqual(outcomes["business:unauthenticated"], 1)
        self.assertEqual(outcomes["leak"], 1)
        self.assertEqual([item["code"] for item in report["samples"]["unclassified"]], [40999, 1])
        self.assertIn("unauthenticated", report["declared"])

    def test_bad_samples_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text(json.dumps({"body": {}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                profile_tool.load_samples(path)


if __name__ == "__main__":
    unittest.main()
