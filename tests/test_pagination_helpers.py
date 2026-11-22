from __future__ import annotations

import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test-platform" / "common"))

from pagination_helpers import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    page_meta,
    parse_page,
    parse_page_size,
)


class PaginationHelpersTest(unittest.TestCase):
    def test_parse_page_falls_back_to_one(self):
        for value in (None, "", "0", "-3", "x"):
            with self.subTest(value=value):
                self.assertEqual(parse_page(value), 1)
        self.assertEqual(parse_page("4"), 4)

    def test_parse_page_size_default_floor_and_cap(self):
        self.assertEqual(DEFAULT_PAGE_SIZE, 5)
        self.assertEqual(MAX_PAGE_SIZE, 50)
        self.assertEqual(parse_page_size(None), DEFAULT_PAGE_SIZE)
        self.assertEqual(parse_page_size(""), DEFAULT_PAGE_SIZE)
        self.assertEqual(parse_page_size("0"), 1)
        self.assertEqual(parse_page_size("20"), 20)
        self.assertEqual(parse_page_size(str(MAX_PAGE_SIZE + 1)), MAX_PAGE_SIZE)

    def test_page_meta_without_a_database(self):
        self.assertEqual(page_meta(0, 1, 5), {"total": 0, "current": 1, "size": 5, "pages": 1})
        self.assertEqual(page_meta(6, 2, 5)["pages"], 2)
        self.assertEqual(page_meta(None, 1, 5)["total"], 0)


if __name__ == "__main__":
    unittest.main()
