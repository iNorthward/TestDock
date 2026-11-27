"""HTTP 契约检查应把传输失败和状态不符说清楚，并停止字段检查。"""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test-platform" / "common"))
TEMPLATE = ROOT / "examples" / "http_pack_template"


def load_template_integration(folder):
    """模板在导入时读取旁边的 http-contract.json，因此在临时目录装载同一份源码。"""
    shutil.copyfile(TEMPLATE / "integration.py", folder / "integration.py")
    shutil.copyfile(TEMPLATE / "contract.example.json", folder / "http-contract.json")
    spec = importlib.util.spec_from_file_location("http_pack_template_integration", folder / "integration.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class HttpContractInspectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = tempfile.TemporaryDirectory()
        cls.module = load_template_integration(Path(cls._temp.name))

    @classmethod
    def tearDownClass(cls):
        cls._temp.cleanup()

    def test_transport_error_returns_existing_error_without_field_checks(self):
        detail = "HTTP 连接失败；未自动重发"
        failures = self.module.inspect_response(0, {"_transport_error": True, "_error": detail})
        rendered = "\n".join(failures)
        self.assertEqual(failures, [detail])
        self.assertIn(detail, rendered)
        self.assertNotIn("原始 JSON 类型不匹配", rendered)
        self.assertNotIn("响应字段缺失", rendered)
        self.assertNotIn("响应值不匹配", rendered)

    def test_transport_error_without_text_is_generic(self):
        for body in (
            {"_transport_error": True},
            {"_transport_error": True, "_error": ""},
            {"_transport_error": True, "_error": None},
        ):
            with self.subTest(body=body):
                failures = self.module.inspect_response(0, body)
                rendered = "\n".join(failures)
                self.assertEqual(failures, ["HTTP 请求失败"])
                self.assertNotIn("原始 JSON 类型不匹配", rendered)
                self.assertNotIn("响应字段缺失", rendered)

    def test_unexpected_status_includes_code_and_stops_field_checks(self):
        failures = self.module.inspect_response(401, {"error": "unauthorized"})
        rendered = "\n".join(failures)
        self.assertIn("401", rendered)
        self.assertNotIn("响应值不匹配", rendered)
        self.assertNotIn("原始 JSON 类型不匹配", rendered)
        self.assertNotIn("响应字段缺失", rendered)
        self.assertEqual(len(failures), 1)

    def test_contract_mock_status_and_body_pass(self):
        contract = self.module.CONTRACT
        mock = contract["mock_response"]
        self.assertEqual(mock["status"], contract["expected_status"])
        self.assertEqual(self.module.inspect_response(mock["status"], mock["body"]), [])


if __name__ == "__main__":
    unittest.main()
