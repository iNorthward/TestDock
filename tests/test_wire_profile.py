"""Pack wire_profile: declaration parsing, rule precedence and the runtime raw-type checks."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import _platform_paths
import json_wire_types as wire
import wire_profile as wp
from case_result_status import normalize_case_result


def rule(**fields):
    base = {"direction": "response", "empty": [], "evidence": "单测"}
    return {**base, **fields}


def profile(*rules):
    return wp.build_wire_profile({"rules": list(rules)})


ITEMS = "GET /v1/items"


class DeclarationTests(unittest.TestCase):
    def test_absent_declaration_is_none(self):
        self.assertIsNone(wp.build_wire_profile(None))

    def test_invalid_declarations_name_the_problem(self):
        cases = [
            ({"rules": []}, "非空数组"),
            ({"rules": [], "extra": 1}, "只含 rules"),
            ({"rules": [rule(name="id", field="id", wire="int64_string")]}, "field（精确路径）或 name"),
            ({"rules": [rule(wire="int64_string")]}, "field（精确路径）或 name"),
            ({"rules": [rule(name="id", wire="int64_string", evidence=" ")]}, "evidence"),
            ({"rules": [rule(name="id", wire="int64_string", empty=["nil"])]}, "empty"),
            ({"rules": [rule(name="id", wire="int64_string", empty=None)]}, "empty"),
            ({"rules": [rule(name="(", wire="int64_string")]}, "无效正则"),
            ({"rules": [rule(field="data..id", wire="int64_string")]}, "字段路径"),
            ({"rules": [rule(field="data.[].id", wire="int64_string")]}, "字段路径"),
            ({"rules": [rule(name="id", wire="int64-string")]}, "规则名"),
            ({"rules": [rule(name="id", wire="int64_string", operations=["/v1/items"])]}, "METHOD /path"),
            ({"rules": [rule(name="id", wire="int64_string", operations=[ITEMS], path="^/v1")]}, "operations 与 path"),
            ({"rules": [rule(name="id", wire="int64_string", db_type="int")]}, "不能声明 db_type"),
            ({"rules": [rule(direction="db", name="id", wire="int64_string", db_type="int")]}, "不能声明 wire"),
            ({"rules": [rule(direction="db", name="id", db_type="float")]}, "db_type"),
            ({"rules": [rule(direction="db", name="id", db_type="int", empty=["absent"])]}, "absent"),
            ({"rules": [rule(direction="body", name="id", wire="json_string")]}, "direction"),
            ({"rules": [rule(name="id", wire="json_integer", enum=[1, True])]}, "enum"),
            ({"rules": [rule(name="id", wire="json_integer", oops=1)]}, "未知字段"),
            (
                {"rules": [rule(id="a", name="id", wire="int64_string"), rule(id="a", name="x", wire="json_string")]},
                "重复",
            ),
            (
                {"rules": [rule(name="^id$", wire="int64_string"), rule(name="^id$", wire="json_integer")]},
                "选择同一字段却给出不同结论",
            ),
        ]
        for declaration, message in cases:
            with self.subTest(message=message, declaration=declaration):
                with self.assertRaisesRegex(wp.WireProfileError, message):
                    wp.build_wire_profile(declaration)

    def test_field_paths_cover_root_arrays_and_nested_arrays(self):
        self.assertEqual(wp.parse_field_path("[].id"), [("", 1), ("id", 0)])
        self.assertEqual(wp.parse_field_path("data.rows[][].v"), [("data", 0), ("rows", 2), ("v", 0)])


class PrecedenceTests(unittest.TestCase):
    def test_more_specific_rule_wins(self):
        p = profile(
            rule(id="global", name=".*Id$|^id$", wire="int64_string"),
            rule(id="scoped", path="^/v1/legacy", name="^id$", wire="json_integer"),
            rule(id="exact", operations=["GET /v1/legacy/list"], field="data[].id", wire="json_string"),
        )
        resolve = p.resolve
        self.assertEqual(resolve("response", "data.id", "id", operation=ITEMS)[0].id, "global")
        self.assertEqual(resolve("response", "data.id", "id", operation="GET /v1/legacy/x")[0].id, "scoped")
        self.assertEqual(resolve("response", "data[].id", "id", operation="GET /v1/legacy/list")[0].id, "exact")
        self.assertEqual(resolve("response", "userId", "userId", operation="GET /v1/legacy/x")[0].id, "global")
        self.assertEqual(resolve("request", "id", "id", operation=ITEMS), (None, None))

    def test_same_rank_disagreement_is_a_conflict_not_a_choice(self):
        p = profile(
            rule(id="a", name="^.*Id$", wire="int64_string"),
            rule(id="b", name="^user.*", wire="json_integer"),
        )
        chosen, conflict = p.resolve("response", "userId", "userId", operation=ITEMS)
        self.assertIsNone(chosen)
        self.assertIn("a、b", conflict)
        check = wp.check_wire({"userId": "1"}, ITEMS, profile=p)
        self.assertIsNone(check.ok)
        self.assertEqual(check.status, "incomplete")


class CheckWireTests(unittest.TestCase):
    def setUp(self):
        self.p = profile(
            rule(id="ids", name="^id$", wire="int64_string"),
            rule(id="code", field="code", wire="json_integer", enum=[0, 40100]),
            rule(id="amount", operations=[ITEMS], field="data.records[].amount", wire="decimal_string", empty=["null"]),
            rule(
                id="remark",
                operations=[ITEMS],
                field="data.records[].remark",
                wire="json_string",
                empty=["absent", "empty_string"],
            ),
            rule(id="fee", operations=[ITEMS], field="data.records[].fee", wire="json_number", empty=["zero"]),
            rule(id="ts", operations=[ITEMS], field="data.records[].createdAt", wire="epoch_millis", empty=[]),
        )

    def body(self, **row):
        record = {"id": "7", "amount": "1.50", "remark": "", "fee": 0, "createdAt": 1700000000000}
        record.update(row)
        return {"code": 0, "data": {"records": [record]}}

    def test_conforming_body_passes_and_returns_converted_values_after_type_checks(self):
        check = wp.check_wire(self.body(), ITEMS, profile=self.p)
        self.assertEqual((check.status, check.ok), ("passed", True), check.errors + check.gaps)
        self.assertEqual(check.values["data.records[0].id"], 7)
        self.assertEqual(check.values["data.records[0].amount"].as_tuple(), Decimal("1.50").as_tuple())
        self.assertEqual(check.values["data.records[0].createdAt"], datetime.fromtimestamp(1700000000, tz=timezone.utc))
        outcomes = {entry["path"]: entry["outcome"] for entry in check.fields}
        self.assertEqual(outcomes["data.records[0].fee"], "empty:zero")
        self.assertEqual(outcomes["data.records[0].remark"], "empty:empty_string")
        self.assertNotIn("data.records[0].fee", check.values)

    def test_wrong_raw_type_fails_without_coercion(self):
        for row, path in (
            ({"id": 7}, "id"),
            ({"id": "07"}, "id"),
            ({"amount": 1.5}, "amount"),
            ({"amount": "1e2"}, "amount"),
            ({"fee": "0"}, "fee"),
            ({"fee": True}, "fee"),
            ({"createdAt": "1700000000000"}, "createdAt"),
            ({"createdAt": -1}, "createdAt"),
            ({"remark": 3}, "remark"),
        ):
            with self.subTest(row=row):
                check = wp.check_wire(self.body(**row), ITEMS, profile=self.p)
                self.assertEqual(check.status, "failed")
                self.assertIs(check.ok, False)
                self.assertTrue(any(f"records[0].{path}" in error for error in check.errors), check.errors)

    def test_empty_representations_follow_the_declaration(self):
        passed = wp.check_wire(self.body(amount=None), ITEMS, profile=self.p)
        self.assertEqual(passed.status, "passed")
        missing = self.body()
        del missing["data"]["records"][0]["remark"]
        self.assertEqual(wp.check_wire(missing, ITEMS, profile=self.p).status, "passed")
        for row in ({"amount": ""}, {"id": None}, {"createdAt": None}):
            with self.subTest(row=row):
                self.assertEqual(wp.check_wire(self.body(**row), ITEMS, profile=self.p).status, "failed")
        absent = self.body()
        del absent["data"]["records"][0]["amount"]
        check = wp.check_wire(absent, ITEMS, profile=self.p)
        self.assertEqual(check.status, "failed")
        self.assertIn("缺失", check.errors[0])

    def test_absence_is_checked_in_every_array_item(self):
        body = self.body()
        body["data"]["records"].append({"id": "8", "remark": "x", "fee": 1.5, "createdAt": 1})
        check = wp.check_wire(body, ITEMS, profile=self.p)
        self.assertEqual(check.status, "failed")
        self.assertTrue(any("records[1].amount: 缺失" in error for error in check.errors))

    def test_enum_compares_raw_types(self):
        for code in (40100,):
            self.assertEqual(wp.check_wire({**self.body(), "code": code}, ITEMS, profile=self.p).status, "passed")
        self.assertEqual(wp.check_wire({**self.body(), "code": 1}, ITEMS, profile=self.p).status, "failed")
        self.assertEqual(wp.check_wire({**self.body(), "code": "0"}, ITEMS, profile=self.p).status, "failed")

    def test_unverifiable_data_is_incomplete_not_passed(self):
        empty = {"code": 0, "data": {"records": []}}
        check = wp.check_wire(empty, ITEMS, profile=self.p)
        self.assertEqual(check.status, "incomplete")
        self.assertIn("为空", check.detail())
        nothing = wp.check_wire({"other": 1}, "GET /v1/other", profile=profile(rule(name="^id$", wire="int64_string")))
        self.assertEqual(nothing.status, "incomplete")
        self.assertIn("没有覆盖", nothing.detail())
        null_parent = wp.check_wire({"code": 0, "data": None}, ITEMS, profile=self.p)
        self.assertEqual(null_parent.status, "incomplete")

    def test_failure_outranks_gaps(self):
        body = {"code": "0", "data": {"records": []}}
        self.assertEqual(wp.check_wire(body, ITEMS, profile=self.p).status, "failed")

    def test_required_fields_must_be_declared(self):
        check = wp.check_wire(self.body(), ITEMS, profile=self.p, fields=["data.records[].id", "data.records[].name"])
        self.assertEqual(check.status, "incomplete")
        self.assertIn("data.records[].name: 画像没有声明", check.detail())

    def test_unregistered_project_rule_is_incomplete_until_registered(self):
        p = profile(rule(name="^tradeTime$", wire="example_time_text"))
        with patch.object(wire, "_PROJECT_WIRE_RULES", {}):
            check = wp.check_wire({"tradeTime": "2026-01-01 00:00:00"}, ITEMS, profile=p)
            self.assertEqual(check.status, "incomplete")
            self.assertIn("未注册", check.detail())
            wire.register_wire_rule(
                "example_time_text", lambda value: value if type(value) is str and len(value) == 19 else None
            )
            self.assertEqual(wp.check_wire({"tradeTime": "2026-01-01 00:00:00"}, ITEMS, profile=p).status, "passed")
            self.assertEqual(wp.check_wire({"tradeTime": 1}, ITEMS, profile=p).status, "failed")

    def test_request_direction_is_separate_from_response(self):
        p = profile(
            rule(direction="request", operations=["POST /v1/items"], field="amount", wire="json_number"),
            rule(name="^amount$", wire="decimal_string"),
        )
        self.assertEqual(
            wp.check_wire({"amount": 1.5}, "POST /v1/items", direction="request", profile=p).status, "passed"
        )
        self.assertEqual(
            wp.check_wire({"amount": "1.5"}, "POST /v1/items", direction="request", profile=p).status, "failed"
        )
        self.assertEqual(wp.check_wire({"amount": "1.5"}, "POST /v1/items", profile=p).status, "passed")
        with self.assertRaises(ValueError):
            wp.check_wire({}, ITEMS, direction="db", profile=p)

    def test_root_array_paths(self):
        p = profile(rule(operations=["GET /v1/raw"], field="[].id", wire="int64_string"))
        self.assertEqual(wp.check_wire([{"id": "1"}, {"id": "2"}], "GET /v1/raw", profile=p).status, "passed")
        self.assertEqual(wp.check_wire([{"id": "1"}, {}], "GET /v1/raw", profile=p).status, "failed")

    def test_missing_profile_is_incomplete_and_never_counts_as_a_pass(self):
        with patch.object(wp, "active_wire_profile", return_value=None):
            check = wp.check_wire({"id": "1"}, ITEMS)
        self.assertEqual((check.status, check.ok), ("incomplete", None))
        with patch.object(wp, "active_wire_profile", side_effect=wp.WireProfileError("坏声明")):
            check = wp.check_wire({"id": "1"}, ITEMS)
        self.assertIn("坏声明", check.detail())
        case = normalize_case_result({"ok": True, "subs": [check.as_sub()]})
        self.assertNotEqual(case.get("status"), "passed")
        self.assertIsNot(case.get("ok"), True)

    def test_sub_assertion_carries_the_status(self):
        sub = wp.check_wire({"id": 1}, ITEMS, profile=self.p).as_sub()
        self.assertEqual((sub["ok"], sub["status"]), (False, "failed"))
        sub = wp.check_wire(self.body(), ITEMS, profile=self.p).as_sub()
        self.assertEqual((sub["ok"], sub["status"]), (True, "passed"))


class DbRowTests(unittest.TestCase):
    def setUp(self):
        self.p = profile(
            rule(direction="db", table="t_item", field="amount", db_type="decimal", empty=["null"]),
            rule(direction="db", name="^id$", db_type="int"),
            rule(direction="db", table="t_item", field="biz_date", db_type="date"),
            rule(direction="db", table="t_item", field="status", db_type="int", enum=[1, 2], empty=["zero"]),
        )

    def test_driver_types_are_checked_before_reconciliation(self):
        row = {"id": 1, "amount": Decimal("1.50"), "biz_date": date(2026, 1, 1), "status": 2, "note": "x"}
        check = wp.check_db_row(row, "t_item", profile=self.p, columns=["amount", "id"])
        self.assertEqual(check.status, "passed", check.errors + check.gaps)
        for column, value in (
            ("amount", 1.5),
            ("amount", wire.JsonDecimal("1.50")),
            ("amount", "1.50"),
            ("id", True),
            ("id", "1"),
            ("biz_date", datetime(2026, 1, 1)),
            ("status", 3),
        ):
            with self.subTest(column=column, value=value):
                self.assertEqual(wp.check_db_row({**row, column: value}, "t_item", profile=self.p).status, "failed")
        self.assertEqual(wp.check_db_row({**row, "amount": None}, "t_item", profile=self.p).status, "passed")
        zero = wp.check_db_row({**row, "status": 0}, "t_item", profile=self.p)
        self.assertEqual(zero.status, "passed")  # 声明了 zero 表示无值：0 不按取值集合判
        self.assertIn("t_item.status", [entry["path"] for entry in zero.fields if entry["outcome"] == "empty:zero"])
        self.assertEqual(wp.check_db_row({**row, "status": False}, "t_item", profile=self.p).status, "failed")

    def test_undeclared_or_unselected_columns_are_incomplete(self):
        row = {"id": 1, "amount": Decimal("1")}
        self.assertEqual(wp.check_db_row(row, "t_item", profile=self.p, columns=["fee"]).status, "incomplete")
        self.assertEqual(wp.check_db_row(row, "t_item", profile=self.p, columns=["biz_date"]).status, "incomplete")
        self.assertEqual(wp.check_db_row({"x": 1}, "t_other", profile=self.p).status, "incomplete")
        self.assertEqual(wp.check_db_row([1], "t_item", profile=self.p).status, "incomplete")


class BuiltinRuleTests(unittest.TestCase):
    def test_new_builtins_are_strict_and_protected(self):
        self.assertEqual(wire.json_string(""), "")
        self.assertIsNone(wire.json_string(1))
        self.assertIs(wire.json_boolean(False), False)
        for value in (0, 1, "true", None):
            self.assertIsNone(wire.json_boolean(value))
        self.assertEqual(wire.epoch_seconds(0), datetime(1970, 1, 1, tzinfo=timezone.utc))
        for value in (True, -1, 1.5, "1", 2**63):
            self.assertIsNone(wire.epoch_millis(value))
        for name in ("json_string", "json_boolean", "epoch_millis", "epoch_seconds"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                wire.register_wire_rule(name, lambda value: value)
        self.assertEqual(set(wire.wire_parsers()) - set(wire._PROJECT_WIRE_RULES), set(wire.BUILTIN_WIRE_RULES))


if __name__ == "__main__":
    unittest.main()
