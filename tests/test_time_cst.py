"""Shared Asia/Shanghai time helpers used by filter windows and reconciliation dates."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

import _platform_paths
import time_cst


class TimeCstTests(unittest.TestCase):
    def test_parse_accepts_text_and_epoch_and_rejects_the_rest(self):
        expected = datetime(2026, 3, 1, 8, 30, 0, tzinfo=time_cst.CST)
        self.assertEqual(time_cst.parse_dt("2026-03-01 08:30:00"), expected)
        self.assertEqual(time_cst.parse_dt("2026-03-01T08:30:00.123+08:00"), expected)
        self.assertEqual(time_cst.parse_dt("2026-03-01"), datetime(2026, 3, 1, tzinfo=time_cst.CST))
        epoch = int(expected.timestamp())
        self.assertEqual(time_cst.parse_dt(str(epoch)), expected)
        self.assertEqual(time_cst.parse_dt(str(epoch * 1000)), expected)
        for value in (None, "", "yesterday", "2026-13-01", "12345"):
            with self.subTest(value=value):
                self.assertIsNone(time_cst.parse_dt(value))

    def test_format_converts_aware_values_and_treats_naive_ones_as_local(self):
        utc = datetime(2026, 3, 1, 0, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(time_cst.format_dt(utc), "2026-03-01 08:30:00")
        self.assertEqual(time_cst.format_dt(datetime(2026, 3, 1, 8, 30, 0)), "2026-03-01 08:30:00")
        self.assertEqual(time_cst.format_dt(date(2026, 3, 1)), "2026-03-01")
        self.assertEqual(time_cst.format_dt(None), "")

    def test_window_around_is_symmetric_by_default_and_fails_closed(self):
        self.assertEqual(time_cst.window_around("2026-03-01 08:30:00"), ("2026-02-28 08:30:00", "2026-03-02 08:30:00"))
        self.assertEqual(
            time_cst.window_around(datetime(2026, 3, 1, 8, 30, 0), before_hours=1, after_hours=2),
            ("2026-03-01 07:30:00", "2026-03-01 10:30:00"),
        )
        self.assertEqual(time_cst.window_around("not a time"), (None, None))

    def test_window_days_is_a_closed_range_that_includes_the_end_day(self):
        self.assertEqual(time_cst.window_days(7, end=date(2026, 3, 7)), ("2026-03-01", "2026-03-07"))
        self.assertEqual(time_cst.window_days(1, end=date(2026, 3, 7)), ("2026-03-07", "2026-03-07"))
        self.assertEqual(time_cst.window_days(0, end=datetime(2026, 3, 7, 23, 0, 0)), ("2026-03-07", "2026-03-07"))

    def test_future_window_starts_after_now_and_spans_the_requested_days(self):
        start, end = (time_cst.parse_dt(value) for value in time_cst.future_empty_window(days_ahead=30, span_days=2))
        self.assertGreater(start, time_cst.now_cst() + timedelta(days=29))
        self.assertEqual(end - start, timedelta(days=2))

    def test_day_bounds_take_the_date_part_only(self):
        self.assertEqual(time_cst.date_00("2026-03-01 15:00:00"), "2026-03-01 00:00:00")
        self.assertEqual(time_cst.date_59(date(2026, 3, 1)), "2026-03-01 23:59:59")

    def test_now_helpers_agree_on_the_local_day(self):
        self.assertEqual(time_cst.today_str(), time_cst.today().strftime(time_cst.FMT_DATE))
        self.assertEqual(time_cst.now_cst().utcoffset(), timedelta(hours=8))


if __name__ == "__main__":
    unittest.main()
