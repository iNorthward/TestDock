"""通用流程的代码和页面不能出现任何具体业务：注释、字符串、变量名都算。词表只放在这里。"""

import ast
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDERS = ("test-platform/flow_kit", "assets/flow-kit")
# 示例和文档用到的业务词都不该漏进来；平台名拆开写，免得发行检查把词表本身当成残留。
WORDS = [
    "订单",
    "下单",
    "付款",
    "支付",
    "对账",
    "账本",
    "店铺",
    "库存",
    "商品",
    "读者",
    "借阅",
    "payment",
    "ledger",
    "shop",
    r"order[_-]?(?:no|id|number)s?\b",
    r"\borders\b",
    r"\bpay\b",
    "test" + "dock",
    r"/users/[a-z]",
    r"/home/[a-z]",
    r"[a-z]:\\users",
]
PATTERN = re.compile("|".join(WORDS), re.I)


def findings(folder):
    result = []
    for path in sorted(Path(folder).rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                result += ["%s:%d %s" % (path.name, number, match.group()) for match in PATTERN.finditer(line)]
    return result


class NeutralTests(unittest.TestCase):
    def test_both_recorder_copies_are_identical(self):
        """通用流程自带一份记录器，整个目录可以单独拿走；两份必须一字不差。"""
        copies = [(ROOT / "test-platform" / name / "recorder.py").read_bytes() for name in ("flow_kit", "flow_steps")]
        self.assertEqual(*copies)

    def test_flow_kit_contains_no_business_words(self):
        for folder in FOLDERS:
            with self.subTest(folder=folder):
                self.assertTrue(any((ROOT / folder).iterdir()), "目录是空的，检查没有意义")
                self.assertEqual(findings(ROOT / folder), [])

    def test_words_in_comments_strings_and_names_are_all_caught(self):
        samples = {
            "a.py": "# 创建订单\n",
            "b.py": 'TEXT = "选择店铺"\n',
            "c.py": "order_id = 1\n",
            "d.js": "/* ledger */",
            "e.css": ".fk-payment { }",
            "f.py": 'ROOT = "/Us' + 'ers/someone/x"\n',
        }
        for name, source in samples.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                (Path(folder) / name).write_text("ok = 1\n" + source, encoding="utf-8")
                self.assertEqual(len(findings(folder)), 1)
                self.assertTrue(findings(folder)[0].startswith(name + ":2 "))

    def test_python_part_only_needs_the_standard_library(self):
        """平台能力由宿主传入，不能导入平台或项目模块。"""
        allowed = {
            "importlib",
            "pkgutil",
            "re",
            "threading",
            "time",
            "logging",
            "contextlib",
            "contextvars",
            "dataclasses",
            "decimal",
            "typing",
        }
        for path in sorted((ROOT / FOLDERS[0]).glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = (
                    [alias.name for alias in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module]
                    if isinstance(node, ast.ImportFrom) and not node.level
                    else []
                )
                for name in names:
                    self.assertIn(name.split(".")[0], allowed, path.name)


if __name__ == "__main__":
    unittest.main()
