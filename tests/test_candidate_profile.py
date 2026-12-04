from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths  # noqa: F401
import candidate_profile as tool
import candidate_rules as rules


def q(name, kind="string", **extra):
    return {"name": name, "in": "query", "schema": {"type": kind}, **extra}


def ok(data):
    return {
        "200": {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"code": {"type": "integer"}, "message": {"type": "string"}, "data": data},
                    }
                }
            }
        }
    }


PAGE = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
        "totalCount": {"type": "integer"},
    },
}

DOCUMENT = {
    "paths": {
        "/orders": {
            "get": {
                "parameters": [
                    q("pageNo", "integer"),
                    q("pageSize", "integer"),
                    q("status", "integer", description="0-待支付 1-已支付"),
                    q("channel"),
                    q("startDate"),
                ],
                "responses": ok(PAGE),
            }
        },
        "/orders/search": {
            "post": {
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {"pageNo": {"type": "integer"}, "keyword": {"type": "string"}},
                            }
                        }
                    }
                },
                "responses": ok(PAGE),
            }
        },
        "/orders/{id}": {"get": {"responses": ok({"type": "object", "properties": {"id": {"type": "string"}}})}},
        "/orders/create": {
            "post": {
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {"amount": {"type": "string"}}}}
                    }
                },
                "responses": {"200": {"description": "ok"}},
            }
        },
    }
}


class CandidateProfileToolTests(unittest.TestCase):
    def test_suggest_reports_observed_conventions_with_evidence(self):
        report = tool.analyse(DOCUMENT, rules.build_profile())
        suggested = report["suggested"]
        self.assertEqual(suggested["page_params"], ["pageNo"])
        self.assertEqual(suggested["size_params"], ["pageSize"])
        self.assertEqual(suggested["page_records_fields"], ["items"])
        self.assertEqual(suggested["page_total_fields"], ["totalCount"])
        self.assertEqual(suggested["envelope_fields"], ["code", "data", "message"])
        self.assertEqual(suggested["envelope_data_field"], "data")
        self.assertEqual(suggested["read_post_paths"], ["/(search)$"])
        evidence = report["evidence"]
        self.assertEqual(evidence["readPostSuspects"], ["/orders/search"])
        self.assertEqual(evidence["unclassifiedFilterParams"], [{"name": "channel", "count": 1}])
        self.assertEqual(evidence["oneSidedRangeParams"], [{"name": "startDate", "count": 1}])
        issues = {item["issue"]: item["count"] for item in report["oasQuality"]}
        self.assertEqual(issues["枚举取值只写在描述里（schema 无 enum）"], 1)
        self.assertEqual(issues["缺少唯一可解析的 2xx JSON 响应 schema"], 1)
        self.assertEqual(issues["operation 与根节点都未声明 security"], 4)
        self.assertEqual(issues["requestBody 未声明 required 字段"], 2)
        # 建议本身必须是合法声明
        rules.build_profile([suggested])

    def test_suggestion_disappears_once_the_pack_declares_it(self):
        first = tool.analyse(DOCUMENT, rules.build_profile())
        declared = rules.build_profile([first["suggested"]])
        second = tool.analyse(DOCUMENT, declared)
        self.assertEqual(second["suggested"], {})
        self.assertEqual(second["notes"], [])
        self.assertEqual(second["evidence"]["readPostSuspects"], [])

    def test_declared_name_absent_from_oas_is_called_out(self):
        declared = rules.build_profile([{"page_params": ["pageNo", "page"], "size_params": ["pageSize"]}])
        report = tool.analyse(DOCUMENT, declared)
        self.assertNotIn("page_params", report["suggested"])
        self.assertTrue(any("['page']" in note and "没有出现" in note for note in report["notes"]))

    def test_no_uniform_envelope_means_no_envelope_suggestion(self):
        document = {
            "paths": {
                f"/r{index}": {
                    "get": {
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {f"field{index}": {"type": "string"}},
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                for index in range(3)
            }
        }
        report = tool.analyse(document, rules.build_profile())
        self.assertNotIn("envelope_fields", report["suggested"])
        self.assertTrue(any("没有统一信封" in note for note in report["notes"]))

    def test_cli_show_and_suggest(self):
        rules.use_profile(rules.build_profile([{"page_params": ["pageNo"]}]))
        self.addCleanup(rules.use_profile, None)
        with tempfile.TemporaryDirectory() as tmp:
            oas = Path(tmp) / "oas.json"
            oas.write_text(json.dumps(DOCUMENT), encoding="utf-8")
            out = io.StringIO()
            with patch("sys.argv", ["candidate_profile.py", "--show"]), contextlib.redirect_stdout(out):
                tool.main()
            self.assertIn("* page_params", out.getvalue())
            self.assertIn("  size_params", out.getvalue())
            out = io.StringIO()
            with (
                patch.object(tool, "project_input_path", return_value=oas),
                patch("sys.argv", ["candidate_profile.py", "--suggest", "--json"]),
                contextlib.redirect_stdout(out),
            ):
                tool.main()
            report = json.loads(out.getvalue())
            self.assertEqual(report["operations"], {"total": 4, "byMethod": {"GET": 2, "POST": 2}})
            self.assertNotIn("page_params", report["suggested"])
            self.assertEqual(report["suggested"]["size_params"], ["pageSize"])

    def test_cli_rejects_missing_oas(self):
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)
        err = io.StringIO()
        with (
            patch.object(tool, "project_input_path", return_value=None),
            patch("sys.argv", ["candidate_profile.py", "--suggest"]),
            contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit) as raised,
        ):
            tool.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("PLATFORM_OAS_BASELINE", err.getvalue())


class SuggestAccuracyTests(unittest.TestCase):
    def test_cursor_names_are_suggested_and_lone_size_or_exports_are_not_noise(self):
        csv = {"200": {"content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}}}
        document = {
            "security": [{"token": []}],
            "paths": {
                "/feed": {"get": {"parameters": [q("afterId"), q("limit", "integer")], "responses": ok(PAGE)}},
                "/kline": {"get": {"parameters": [q("symbol"), q("size", "integer")], "responses": ok(PAGE)}},
                "/orders/export": {"get": {"parameters": [q("fromUserId")], "responses": csv}},
            },
        }
        report = tool.analyse(document, rules.build_profile())
        self.assertEqual(report["suggested"]["cursor_params"], ["afterId"])
        # 单独使用的 size 是条数上限，不算分页约定；但它已在生效画像里且 OAS 还在用，所以保留
        self.assertEqual(report["suggested"]["size_params"], ["limit", "size"])
        self.assertEqual(report["evidence"]["oneSidedRangeParams"], [])
        self.assertNotIn("缺少唯一可解析的 2xx JSON 响应 schema", {item["issue"] for item in report["oasQuality"]})
        declared = rules.build_profile([report["suggested"]])
        again = tool.analyse(document, declared)
        self.assertEqual(again["suggested"], {})
        # 把单独使用的条数上限参数也声明进 size_params 是合法的，不应被报成「OAS 中没有出现」
        with_cap = rules.build_profile([{**report["suggested"], "size_params": ["limit", "size"]}])
        self.assertEqual(tool.analyse(document, with_cap)["notes"], [])
        absent = rules.build_profile([{**report["suggested"], "size_params": ["limit", "perPage"]}])
        self.assertTrue(any("perPage" in note for note in tool.analyse(document, absent)["notes"]))


class EnvelopeSlotTests(unittest.TestCase):
    def test_data_slot_is_the_field_whose_shape_varies_not_a_constant_extra(self):
        def wrapped(data):
            return {
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "code": {"type": "integer"},
                                    "success": {"type": "boolean"},
                                    "msg": {"type": "string"},
                                    "extra": {"type": "object", "additionalProperties": True},
                                    "data": data,
                                },
                            }
                        }
                    }
                }
            }

        document = {
            "security": [{"token": []}],
            "paths": {
                "/a": {"get": {"responses": wrapped({"type": "integer"})}},
                "/b": {"get": {"responses": wrapped({"type": "boolean"})}},
                "/c": {"get": {"responses": wrapped({"type": "object", "properties": {"id": {"type": "string"}}})}},
                "/stats": {
                    "get": {
                        "responses": wrapped(
                            {"type": "object", "properties": {"count": {"type": "integer"}, "sum": {"type": "number"}}}
                        )
                    }
                },
            },
        }
        report = tool.analyse(document, rules.build_profile())
        self.assertEqual(report["suggested"]["envelope_data_field"], "data")
        # 统计对象里的 count 不是分页总数：同一层没有记录数组
        self.assertNotIn("page_total_fields", report["suggested"])
        self.assertEqual(report["evidence"]["pageTotalFields"], [])


class CountCapRetentionTests(unittest.TestCase):
    def test_suggestion_keeps_a_lone_count_cap_name_already_in_effect(self):
        document = {
            "security": [{"token": []}],
            "paths": {
                "/orders": {
                    "get": {"parameters": [q("pageNo", "integer"), q("pageSize", "integer")], "responses": ok(PAGE)}
                },
                "/quotes": {"get": {"parameters": [q("symbol"), q("size", "integer")], "responses": ok(PAGE)}},
            },
        }
        report = tool.analyse(document, rules.build_profile())
        self.assertEqual(report["suggested"]["size_params"], ["pageSize", "size"])
        declared = rules.build_profile([report["suggested"]])
        self.assertEqual(
            rules.classify("GET", "/quotes", document["paths"]["/quotes"]["get"], declared).size_param, "size"
        )
        self.assertNotIn("size_params", tool.analyse(document, declared)["suggested"])


if __name__ == "__main__":
    unittest.main()
