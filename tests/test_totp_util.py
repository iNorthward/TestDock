"""RFC 6238 HMAC-SHA1 TOTP：30 秒步长、6 位，使用附录 B 公开测试向量。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test-platform" / "common"))

import totp_util

# 公开种子 ASCII "12345678901234567890" 的 base32，不是业务凭据。
RFC6238_SHA1_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
RFC6238_SHA1_CODES = (
    (59_000, "287082"),
    (1_111_111_109_000, "081804"),
    (1_111_111_111_000, "050471"),
    (1_234_567_890_000, "005924"),
    (2_000_000_000_000, "279037"),
    (20_000_000_000_000, "353130"),
)
STEP_BOUNDARY_MS = 1_234_567_890_000


class TotpUtilTest(unittest.TestCase):
    def test_rfc6238_sha1_six_digit_code_at_fixed_time(self):
        for time_ms, code in RFC6238_SHA1_CODES:
            with self.subTest(time_ms=time_ms):
                self.assertEqual(totp_util.totp_generate(RFC6238_SHA1_SECRET, time_ms), code)
                self.assertEqual(len(code), 6)

    def test_empty_secret_raises_value_error(self):
        for secret in ("", " ", "\t", "\n"):
            with self.subTest(secret=secret):
                with self.assertRaises(ValueError):
                    totp_util.totp_generate(secret, STEP_BOUNDARY_MS)
                with self.assertRaises(ValueError):
                    totp_util.totp_live(secret, STEP_BOUNDARY_MS)

    def test_remain_sec_is_full_step_on_boundary(self):
        for time_ms in (0, 30_000, 60_000, STEP_BOUNDARY_MS):
            with self.subTest(time_ms=time_ms):
                self.assertEqual(totp_util.totp_remain_sec(time_ms), 30)
        self.assertEqual(totp_util.totp_remain_sec(1_000), 29)
        self.assertEqual(totp_util.totp_remain_sec(59_000), 1)

    def test_live_result_omits_secret(self):
        result = totp_util.totp_live(RFC6238_SHA1_SECRET, STEP_BOUNDARY_MS)
        self.assertEqual(result["code"], "005924")
        self.assertEqual(result["remainSec"], 30)
        self.assertEqual(result["stepSec"], 30)
        self.assertNotIn("secret", result)
        self.assertNotIn(RFC6238_SHA1_SECRET, result.values())


if __name__ == "__main__":
    unittest.main()
