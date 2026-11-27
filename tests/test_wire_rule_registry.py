"""Core validators accept only explicit project extensions."""

import json
import sys
from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test-platform/common"))
import json_wire_types as wire


class WireRuleRegistryTests(unittest.TestCase):
    def test_unknown_policy_is_incomplete_even_when_field_is_absent(self):
        models = {"Row": {"fields": {"id": {"wire": "example_policy"}}, "refs": {}}}
        with patch.object(wire, "_PROJECT_WIRE_RULES", {}), patch.object(wire, "_wire_manifest", return_value=models):
            with self.assertRaisesRegex(ValueError, "未注册 wire 规则"):
                wire.schema_wire_errors({}, "Row")

    def test_custom_policy_preserves_raw_types_and_can_be_unregistered(self):
        models = {"Row": {"fields": {"id": {"wire": "example_policy"}}, "refs": {}}}
        with patch.object(wire, "_PROJECT_WIRE_RULES", {}), patch.object(wire, "_wire_manifest", return_value=models):

            def validator(value):
                return value if type(value) is str and value == "42" else None

            self.assertIsNone(wire.register_wire_rule("example_policy", validator))
            self.assertEqual(wire.schema_wire_errors({"id": "42"}, "Row"), [])
            for value in (42, True, "0042"):
                self.assertTrue(wire.schema_wire_errors({"id": value}, "Row"))
            self.assertIs(wire.register_wire_rule("example_policy", None), validator)
            with self.assertRaises(ValueError):
                wire.schema_wire_errors({"id": "42"}, "Row")

    def test_builtin_contracts_cannot_be_replaced(self):
        for name in ("int64_string", "json_number", "json_integer", "decimal_string", "decimal_text"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                wire.register_wire_rule(name, lambda value: value)

    def test_json_integer_keeps_plain_ints_and_rejects_non_json_integers(self):
        for value in (True, False):
            with self.subTest(value=value):
                self.assertIsNone(wire.json_integer(value))
        for value in ("0", "42", "-1", "9223372036854775807", "0E-8", None):
            with self.subTest(value=value):
                self.assertIsNone(wire.json_integer(value))
        for value in (0, 1, -1, -(2**63), 2**63 - 1):
            with self.subTest(value=value):
                self.assertIs(wire.json_integer(value), value)
        for value in (-(2**63) - 1, 2**63):
            with self.subTest(value=value):
                self.assertIsNone(wire.json_integer(value))
        for token in ("1", "0E-8", "1.5"):
            with self.subTest(token=token):
                self.assertIsNone(wire.json_integer(wire.JsonDecimal(token)))

    def test_lossless_json_loads_keeps_int_tokens_and_decimal_tokens(self):
        for text, expected in (("0", 0), ("1", 1), ("-42", -42), ("9007199254740993", 9007199254740993)):
            with self.subTest(text=text):
                loaded = wire.lossless_json_loads(text)
                self.assertIs(type(loaded), int)
                self.assertEqual(loaded, expected)
        for text in ("0.10", "1.2300", "-0.5", "1.0e-1"):
            with self.subTest(text=text):
                loaded = wire.lossless_json_loads(text)
                self.assertIs(type(loaded), wire.JsonDecimal)
                self.assertEqual(loaded.json_token, text)
                self.assertEqual(loaded.as_tuple(), Decimal(text).as_tuple())
        for text in ("0.10", "1.2300", "1.0e-1"):
            with self.subTest(text=text):
                loaded = wire.lossless_json_loads(text)
                self.assertNotEqual(loaded.as_tuple(), Decimal(float(text)).as_tuple())
        payload = wire.lossless_json_loads('{"id":9007199254740993,"amount":0.10}')
        self.assertIs(type(payload["id"]), int)
        self.assertEqual(payload["id"], 9007199254740993)
        self.assertIs(type(payload["amount"]), wire.JsonDecimal)
        self.assertEqual(payload["amount"].json_token, "0.10")
        for text in ("NaN", "Infinity", "-Infinity", '{"amount":NaN}', "[Infinity]"):
            with self.subTest(text=text):
                with self.assertRaises(json.JSONDecodeError):
                    wire.lossless_json_loads(text)

    def test_json_number_amount_rejects_bool_and_locks_finite_float_text(self):
        self.assertIsNone(wire.json_number_amount(True))
        self.assertIsNone(wire.json_number_amount(False))
        for value in ("1.5", None, Decimal("1.5"), float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                self.assertIsNone(wire.json_number_amount(value))
        for value in (0, 1, -2):
            with self.subTest(value=value):
                got = wire.json_number_amount(value)
                self.assertEqual(got.as_tuple(), Decimal(str(value)).as_tuple())
        for value in (0.3, 1.0, -2.5):
            with self.subTest(value=value):
                got = wire.json_number_amount(value)
                self.assertEqual(got.as_tuple(), Decimal(str(value)).as_tuple())
        for token in ("1.50", "0.10", "-2"):
            with self.subTest(token=token):
                got = wire.json_number_amount(wire.JsonDecimal(token))
                self.assertIs(type(got), Decimal)
                self.assertEqual(got.as_tuple(), Decimal(token).as_tuple())

    def test_positive_int64_string_accepts_only_canonical_positive_ids(self):
        upper = 2**63 - 1
        self.assertEqual(wire.positive_int64_string("1"), 1)
        self.assertEqual(wire.positive_int64_string(str(upper)), upper)
        for value in ("0", "-1", "-0", "01", "00", "+1", "1.0", "", str(upper + 1), 1, True, False, None):
            with self.subTest(value=value):
                self.assertIsNone(wire.positive_int64_string(value))

    def test_finite_decimal_string_accepts_only_plain_decimal_text(self):
        for text in ("0", "0.0", "0.10", "10", "-1.25", "1.2300", "-0", "-0.5"):
            with self.subTest(text=text):
                got = wire.finite_decimal_string(text)
                self.assertEqual(got.as_tuple(), Decimal(text).as_tuple())
        for value in (
            "01",
            "00",
            "-01",
            "1.",
            "0.",
            ".5",
            "+1",
            "+0.1",
            "1e2",
            "1E-1",
            "",
            " ",
            "-",
            "NaN",
            "Infinity",
            "-Infinity",
            "1.2.3",
            None,
            1,
            True,
            False,
            1.5,
            Decimal("1.5"),
        ):
            with self.subTest(value=value):
                self.assertIsNone(wire.finite_decimal_string(value))
