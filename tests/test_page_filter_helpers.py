from __future__ import annotations

import unittest

import _platform_paths  # noqa: F401
from case_result_status import incomplete_sub, normalize_case_result, skipped_sub
from db_sample import no_sample
from page_filter_helpers import page_records, run_page_case, validate_page
from response_envelope import register_response_envelope
from security_helpers import (
    PAGE_ABUSE_PARAMS,
    PAGE_SIZE_ABUSE,
    assert_no_cross_user_leak,
    assert_unauthorized,
    page_abuse_params,
    page_size_abuse,
    register_auth_reject_codes,
)


class _Envelope:
    """合成信封：{code: 0, data: ...} 为成功。"""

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


def page(rows, **extra):
    return {"code": 0, "data": {"items": rows, **extra}}


class PageFilterHelperTests(unittest.TestCase):
    def setUp(self):
        previous = register_response_envelope(_Envelope())
        self.addCleanup(register_response_envelope, previous)

    def test_records_field_defaults_to_records_and_can_be_declared(self):
        body = page([{"id": "1"}], totalCount=1)
        self.assertEqual(page_records(body)[2], "分页 data 缺少 records")
        data, rows, err = page_records(body, "items")
        self.assertIsNone(err)
        self.assertEqual(rows, [{"id": "1"}])
        ok, detail = validate_page(body, {}, {"records_field": "items", "total_field": "totalCount"})
        self.assertEqual((ok, detail), (True, "total=1 records=1"))

    def test_size_param_name_follows_the_project_convention(self):
        body = page([{"id": "1"}, {"id": "2"}])
        rules = {"records_field": "items", "size_param": "pageSize"}
        ok, detail = validate_page(body, {"pageSize": 1}, rules)
        self.assertFalse(ok)
        self.assertIn("pageSize=1", detail)
        self.assertTrue(validate_page(body, {"pageSize": 2}, rules)[0])
        # 未声明时仍读默认的 size
        self.assertTrue(validate_page(body, {"pageSize": 1}, {"records_field": "items"})[0])

    def test_zero_total_uses_the_declared_fields(self):
        rules = {
            "records_field": "items",
            "total_field": "totalCount",
            "require_empty": True,
            "require_zero_total": True,
        }
        self.assertTrue(validate_page(page([], totalCount=0), {}, rules)[0])
        ok, detail = validate_page(page([]), {}, rules)
        self.assertFalse(ok)
        self.assertIn("totalCount", detail)

    def test_declared_time_mapping_must_actually_be_sent(self):
        body = page([{"id": "1", "createdAt": "2026-01-02 00:00:00"}])
        rules = {"records_field": "items", "time_field": "createdAt", "time_from_param": "startDate"}
        ok, detail = validate_page(body, {"startTime": "2026-01-01 00:00:00"}, rules)
        self.assertFalse(ok)
        self.assertIn("断言未执行", detail)
        self.assertTrue(validate_page(body, {"startDate": "2026-01-01 00:00:00"}, rules)[0])
        ok, detail = validate_page(body, {"startDate": "2026-01-03 00:00:00"}, rules)
        self.assertFalse(ok)
        self.assertIn("早于下限", detail)
        # 未显式声明映射、也没有传默认参数：保持原行为，不视为失败
        self.assertTrue(validate_page(body, {}, {"records_field": "items", "time_field": "createdAt"})[0])

    def test_run_page_case_checks_http_status_before_the_envelope(self):
        body = page([{"id": "1"}])
        case = {"params": {"status": 1}, "rules": {"records_field": "items", "status_field": "id", "status_value": "1"}}
        self.assertEqual(run_page_case(case, lambda **_: (200, body))[0], True)
        ok, detail = run_page_case(case, lambda **_: (502, body))
        self.assertFalse(ok)
        self.assertIn("HTTP 502", detail)

    def test_run_page_case_validates_body_filters_for_post_queries(self):
        body = page([{"id": "1"}, {"id": "2"}])
        calls = []

        def fetch(**kwargs):
            calls.append(kwargs)
            return 200, body

        case = {"body": {"pageSize": 1}, "rules": {"records_field": "items", "size_param": "pageSize"}}
        ok, detail = run_page_case(case, fetch)
        self.assertEqual(calls[0]["body"], {"pageSize": 1})
        self.assertFalse(ok)
        self.assertIn("pageSize=1", detail)


class ProbeAndStatusHelperTests(unittest.TestCase):
    def test_page_probes_follow_declared_names_and_keep_defaults(self):
        self.assertEqual(page_abuse_params(), PAGE_ABUSE_PARAMS)
        self.assertEqual(page_size_abuse(), PAGE_SIZE_ABUSE)
        probes = page_abuse_params("pageNo", "pageSize")
        self.assertEqual(probes[0], {"pageNo": 0, "pageSize": 10})
        self.assertEqual({key for probe in probes for key in probe}, {"pageNo", "pageSize"})
        self.assertEqual(page_size_abuse("pageNo", "limit", size=5000), {"pageNo": 1, "limit": 5000})

    def test_missing_sample_is_incomplete_not_failed(self):
        sub = no_sample("X-F01")
        self.assertEqual((sub["ok"], sub["status"]), (None, "incomplete"))
        result = normalize_case_result({"id": "X-F01", "ok": None, "status": "incomplete", "subs": [sub]})
        self.assertEqual((result["status"], result["ok"]), ("incomplete", None))

    def test_sub_builders_produce_explicit_states(self):
        self.assertEqual(incomplete_sub("样本", "基线无数据")["status"], "incomplete")
        self.assertEqual(skipped_sub("越权", "该端不适用")["status"], "skipped")
        mixed = normalize_case_result(
            {
                "id": "X-R01",
                "ok": True,
                "subs": [{"label": "a", "ok": True, "detail": "ok"}, incomplete_sub("b", "缺样本")],
            }
        )
        self.assertEqual(mixed["status"], "incomplete")


class AcceptanceRegressionTests(unittest.TestCase):
    """mock 项目端到端验收发现的假绿 / 假红，逐条固定。"""

    def setUp(self):
        previous = register_response_envelope(_Envelope())
        self.addCleanup(register_response_envelope, previous)

    def test_filters_in_body_and_pagination_in_query_are_both_asserted(self):
        rows = [
            {"id": "1", "status": 1, "createdAt": "2026-01-02 00:00:00"},
            {"id": "2", "status": 1, "createdAt": "2026-01-02 00:00:00"},
        ]
        rules = {
            "records_field": "items",
            "size_param": "pageSize",
            "time_field": "createdAt",
            "time_from_param": "startDate",
            "time_to_param": "endDate",
        }
        body = {"status": 1, "startDate": "2026-01-01 00:00:00", "endDate": "2026-01-03 00:00:00"}
        case = {"body": body, "params": {"pageNo": 1, "pageSize": 2}, "rules": rules}
        self.assertTrue(run_page_case(case, lambda **_: (200, page(rows)))[0])
        # body 里的 status 被服务端忽略
        ignored = [dict(rows[0]), {**rows[1], "status": 0}]
        self.assertFalse(run_page_case(case, lambda **_: (200, page(ignored)))[0])
        # query 里的 pageSize 没生效
        self.assertFalse(
            run_page_case({**case, "params": {"pageNo": 1, "pageSize": 1}}, lambda **_: (200, page(rows)))[0]
        )
        # body 里的时间窗口被忽略
        late = [{**rows[0], "createdAt": "2026-02-01 00:00:00"}]
        self.assertFalse(run_page_case(case, lambda **_: (200, page(late)))[0])

    def test_time_assertion_cannot_pass_without_evaluating_the_field(self):
        rows = [{"id": "1", "createdAt": "2026-01-02 00:00:00"}]
        params = {"startDate": "2026-01-01 00:00:00"}
        wrong_field = {"records_field": "items", "time_field": "createTime", "time_from_param": "startDate"}
        ok, detail = validate_page(page(rows), params, wrong_field)
        self.assertFalse(ok)
        self.assertIn("createTime", detail)
        no_field = {"records_field": "items", "time_from_param": "startDate"}
        ok, detail = validate_page(page(rows), params, no_field)
        self.assertFalse(ok)
        self.assertIn("time_field", detail)
        # 个别记录的时间为空仍允许（可空字段），只要有记录真的被比较
        mixed = [rows[0], {"id": "2", "createdAt": None}]
        self.assertTrue(validate_page(page(mixed), params, {**wrong_field, "time_field": "createdAt"})[0])

    def test_project_auth_codes_are_declared_not_guessed(self):
        rejected = {"code": 40100, "message": "未登录"}
        self.assertFalse(assert_unauthorized(rejected, http_status=401)[0])
        previous = register_auth_reject_codes([40100])
        self.addCleanup(register_auth_reject_codes, previous)
        self.assertTrue(assert_unauthorized(rejected, http_status=401)[0])
        self.assertTrue(assert_unauthorized(rejected)[0])
        # 声明业务码不放宽 HTTP 层：400 / 500 仍不算认证生效，成功响应更不算
        self.assertFalse(assert_unauthorized(rejected, http_status=400)[0])
        self.assertFalse(assert_unauthorized(rejected, http_status=500)[0])
        self.assertFalse(assert_unauthorized({"code": 40000, "message": "参数错误"}, http_status=401)[0])
        self.assertFalse(assert_unauthorized({"code": 0, "data": {}}, http_status=200)[0])

    def test_cross_user_check_reads_the_declared_records_field(self):
        clean = page([{"id": "1", "userId": "A"}], totalCount=1)
        self.assertTrue(assert_no_cross_user_leak(clean, "B", records_field="items")[0])
        leaked = page([{"id": "1", "userId": "B"}], totalCount=1)
        self.assertFalse(assert_no_cross_user_leak(leaked, "B", records_field="items")[0])
        empty = page([], totalCount=0)
        self.assertTrue(assert_no_cross_user_leak(empty, "B", records_field="items")[0])


class UnmappedTimeParamTests(unittest.TestCase):
    def setUp(self):
        previous = register_response_envelope(_Envelope())
        self.addCleanup(register_response_envelope, previous)

    def test_time_field_without_mapping_fails_when_the_request_sent_other_time_params(self):
        rows = [{"id": "1", "createdAt": "2026-01-02 00:00:00"}]
        rules = {"records_field": "items", "time_field": "createdAt"}
        ok, detail = validate_page(page(rows), {"startDate": "2099-01-01 00:00:00"}, rules)
        self.assertFalse(ok)
        self.assertIn("startDate", detail)
        # 缺省参数名对得上时照常断言
        ok, detail = validate_page(page(rows), {"createTimeFrom": "2099-01-01 00:00:00"}, rules)
        self.assertFalse(ok)
        self.assertIn("早于下限", detail)
        # 没有任何时间参数（如基线请求共用同一套 rules）时不受影响
        self.assertTrue(validate_page(page(rows), {"keyword": "a", "pageSize": 10}, rules)[0])


if __name__ == "__main__":
    unittest.main()
