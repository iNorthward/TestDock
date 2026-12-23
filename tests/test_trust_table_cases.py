"""参数表检查：返回不对要失败，没有响应是未完成，表写错当场报出来。"""

import re
import unittest

import _platform_paths
from trust_kit.table_cases import (
    ABSENT,
    ANONYMOUS,
    DETAIL,
    FAILED,
    FORBIDDEN,
    INCOMPLETE,
    INVALID,
    PASSED,
    QUERY,
    Expect,
    NoReply,
    Page,
    Pick,
    Reply,
    Row,
    Rows,
    Sent,
    coverage,
    mismatch,
    overall,
    run,
    validate,
    verified,
)

OK_LIST = Expect(200, 200, data=Rows({"id": str}))
PAGED = Expect(200, 200, data=Page(Rows({"id": str}), "records", "total"))
REJECT = Expect(400, 400, "缺少参数 ids")


def books(**changes):
    return Row(**{"method": "GET", "path": "/books", "kind": QUERY, "expect": OK_LIST, "identity": "admin", **changes})


def remove(**changes):
    return books(**{"method": "POST", "path": "/books/remove", "kind": INVALID, "expect": REJECT, **changes})


def always(reply):
    return lambda *request: reply


class RunTests(unittest.TestCase):
    def one(self, row, reply):
        return run([row], always(reply))[0]

    def test_expected_reply_passes(self):
        self.assertEqual(self.one(books(), Reply(200, 200, "", [{"id": "1"}])).status, PASSED)

    def test_wrong_code_status_message_or_structure_fails(self):
        for reply in (
            Reply(200, 500, "", []),
            Reply(500, 200, "", []),
            Reply(200, None, "", []),
            Reply(200, "200", "", []),
            Reply(200, 200, "", {}),
            Reply(200, 200, "", [{"id": 1}]),
            Reply(200, 200, "", [{"name": "x"}]),
        ):
            with self.subTest(reply=reply):
                self.assertEqual(self.one(books(), reply).status, FAILED)
        self.assertEqual(self.one(remove(), Reply(400, 400, "别的原因")).status, FAILED)
        self.assertEqual(self.one(remove(), Reply(200, 200, "缺少参数 ids")).status, FAILED)

    def test_message_pattern(self):
        row = remove(expect=Expect(400, 400, re.compile("^缺少")))
        self.assertEqual(self.one(row, Reply(400, 400, "缺少参数 ids")).status, PASSED)
        self.assertEqual(self.one(row, Reply(400, 400, "参数缺少")).status, FAILED)

    def test_dropped_connection_is_incomplete_and_the_rest_continues(self):
        def send(method, path, *rest):
            if path == "/books":
                raise ConnectionResetError("断开")
            return Reply(400, 400, "缺少参数 ids")

        results = run([books(), remove()], send)
        self.assertEqual([r.status for r in results], [INCOMPLETE, PASSED])
        self.assertEqual(overall(results), INCOMPLETE)

    def test_stops_sending_when_nothing_answers(self):
        calls = []

        def send(*request):
            calls.append(request)
            raise NoReply("连不上")

        results = run([books(path="/books/%d" % i) for i in range(6)], send)
        self.assertEqual(len(calls), 3)
        self.assertEqual({r.status for r in results}, {INCOMPLETE})

    def test_programming_errors_are_not_hidden(self):
        with self.assertRaises(ZeroDivisionError):
            run([books()], lambda *request: 1 / 0)

    def test_failure_wins_over_incomplete(self):
        def send(method, path, *rest):
            if path == "/books":
                raise TimeoutError()
            return Reply(200, 200)

        self.assertEqual(overall(run([books(), remove()], send)), FAILED)
        self.assertEqual(overall([]), INCOMPLETE)


class PickTests(unittest.TestCase):
    def table(self, required=True, name="id"):
        source = books()
        return [
            source,
            books(
                path="/books/detail",
                kind=DETAIL,
                params={"id": Pick(source, name, required)},
                expect=Expect(200, 200, data={"id": Sent("id")}),
            ),
        ]

    def test_value_comes_from_the_first_row(self):
        asked = []

        def send(method, path, identity, params, body):
            asked.append(params)
            return Reply(200, 200, "", [{"id": ""}, {"id": "7"}] if path == "/books" else {"id": 7})

        self.assertEqual([r.status for r in run(self.table(), send)], [PASSED, PASSED])
        self.assertEqual(asked[1], {"id": "7"})

    def test_another_record_fails(self):
        def send(method, path, *rest):
            return Reply(200, 200, "", {"records": [{"id": "7"}], "total": 1} if path == "/books" else {"id": "8"})

        rows = self.table()
        rows[0] = source = books(expect=PAGED)
        rows[1] = books(
            path="/books/detail",
            kind=DETAIL,
            params={"id": Pick(source, "id")},
            expect=Expect(200, 200, data={"id": Sent("id")}),
        )
        self.assertEqual([r.status for r in run(rows, send)], [PASSED, FAILED])

    def test_empty_source(self):
        results = run(self.table(), always(Reply(200, 200, "", [])))
        self.assertEqual([r.status for r in results], [PASSED, INCOMPLETE])
        results = run(self.table(required=False), always(Reply(200, 200, "", [])))
        self.assertEqual([r.status for r in results], [PASSED])
        self.assertIn("没验 GET /books/detail", results[0].detail)

    def test_paged_list_under_any_name_supplies_the_value(self):
        for name in ("records", "items"):
            source = books(expect=Expect(200, 200, data=Page(Rows({"id": str}), name, "count")))
            rows = [
                source,
                books(
                    path="/books/detail",
                    kind=DETAIL,
                    params={"id": Pick(source, "id", False)},
                    expect=Expect(200, 200, data={"id": Sent("id")}),
                ),
            ]
            asked = []

            def send(method, path, identity, params, body, name=name, asked=asked):
                asked.append(params)
                return Reply(200, 200, "", {name: [{"id": "7"}], "count": 1} if path == "/books" else {"id": "7"})

            self.assertEqual([r.status for r in run(rows, send)], [PASSED, PASSED])
            self.assertEqual(asked[1], {"id": "7"})

    def test_condition_chooses_the_record(self):
        def table(wanted):
            source = books()
            return [
                source,
                books(
                    path="/books/detail",
                    kind=DETAIL,
                    expect=Expect(200, 200, data={"id": Sent("id")}),
                    params={"id": Pick(source, "id", where=lambda record: record["owner"] == wanted)},
                ),
            ]

        def send(method, path, identity, params, body):
            return Reply(
                200,
                200,
                "",
                [{"id": "1", "owner": "a"}, {"id": "2", "owner": "b"}] if path == "/books" else {"id": "2"},
            )

        self.assertEqual([r.status for r in run(table("b"), send)], [PASSED, PASSED])
        self.assertEqual([r.status for r in run(table("c"), send)], [PASSED, INCOMPLETE])

    def test_missing_field_or_failed_source_is_not_skipped_quietly(self):
        results = run(self.table(required=False, name="code"), always(Reply(200, 200, "", [{"id": "1"}])))
        self.assertEqual([r.status for r in results], [PASSED, FAILED])
        results = run(self.table(required=False), always(Reply(500, 500)))
        self.assertEqual([r.status for r in results], [FAILED, INCOMPLETE])


class EmptyTests(unittest.TestCase):
    """返回 0 条不能和验过字段混在一起。"""

    def one(self, data, expect):
        return run([books(expect=Expect(200, 200, data=expect))], always(Reply(200, 200, "", data)))[0]

    def test_no_data_is_marked(self):
        page = Page(Rows({"id": str}), "records", "total")
        empty = [
            ([], Rows({"id": str})),
            ({"records": [], "total": 0}, page),
            ({"a": [], "b": []}, {"a": Rows(str), "b": Rows(str)}),
            ({}, dict),
            (None, lambda value: ""),
        ]
        full = [
            ([{"id": "1"}], Rows({"id": str})),
            ({"records": [{"id": "1"}], "total": 1}, page),
            ({"a": ["1"], "b": []}, {"a": Rows(str), "b": Rows(str)}),
            ({"name": "x", "tags": []}, {"name": str, "tags": Rows(str)}),
        ]
        for data, shape in empty:
            result = self.one(data, shape)
            self.assertEqual((result.status, result.empty, result.detail), (PASSED, True, "返回 0 条，字段没验"), data)
        for data, shape in full:
            result = self.one(data, shape)
            self.assertEqual((result.status, result.empty, result.detail), (PASSED, False, ""), data)

    def test_first_page_without_rows_but_with_a_total_fails(self):
        result = self.one({"records": [], "total": 99}, PAGED.data)
        self.assertEqual((result.status, result.empty), (FAILED, False))
        for data in ({"items": [], "total": 0}, {"records": []}, [], {"records": {}, "total": 0}):
            self.assertEqual(self.one(data, PAGED.data).status, FAILED, data)

    def test_verified_tells_what_was_really_checked(self):
        source = books()
        rows = [
            source,
            books(path="/words", kind=QUERY, params={"code": Pick(source, "id", False)}),
            books(path="/words", kind=ANONYMOUS, expect=Expect(401, 401), identity=""),
            remove(),
            books(path="/shelves", kind=FORBIDDEN, expect=Expect(403, 403)),
        ]
        replies = {"/books/remove": Reply(400, 400, "缺少参数 ids"), "/shelves": Reply(403, 403)}

        def tiers(data, broken=None):
            def send(method, path, identity, params, body):
                if path == broken:
                    return Reply(500, 500)
                return Reply(401, 401) if not identity else replies.get(path) or Reply(200, 200, "", data)

            found = verified(rows, run(rows, send))
            return {key: value for key, value in found.items() if value}

        others = {"refused": ["POST /books/remove"], "auth": ["GET /shelves"]}
        self.assertEqual(tiers([]), {"empty": ["GET /books"], "unsent": ["GET /words"], **others})
        self.assertEqual(tiers([{"id": "1"}]), {"checked": ["GET /books", "GET /words"], **others})
        self.assertEqual(
            tiers([{"id": "1"}], "/words"), {"checked": ["GET /books"], "unfinished": ["GET /words"], **others}
        )


class UnexpectedWriteTests(unittest.TestCase):
    def test_no_write_is_sent_after_an_unexpected_reply(self):
        for doubtful in (
            Reply(200, 200, "操作成功"),
            Reply(204),
            Reply(200, None, data={"code": "200"}),
            Reply(400, 400, "操作失败"),
            Reply(500, 500),
            NoReply("超时"),
        ):
            with self.subTest(doubtful=doubtful):
                rows = [remove(), remove(path="/books/enable"), remove(path="/books/save", kind=ANONYMOUS), books()]
                asked = []

                def send(method, path, *rest, asked=asked, doubtful=doubtful):
                    asked.append(path)
                    if path != "/books/enable":
                        return Reply(200, 200, "", []) if path == "/books" else Reply(400, 400, "缺少参数 ids")
                    if isinstance(doubtful, NoReply):
                        raise doubtful
                    return doubtful

                results = run(rows, send)
                self.assertEqual(asked, ["/books/remove", "/books/enable", "/books"])
                self.assertEqual(
                    [r.status for r in results],
                    [PASSED, INCOMPLETE if isinstance(doubtful, NoReply) else FAILED, INCOMPLETE, PASSED],
                )
                self.assertIn("POST /books/enable 没有得到预期的拒绝，可能已经改了数据", results[2].detail)


class ValidateTests(unittest.TestCase):
    def rejected(self, rows, reason):
        def send(*request):
            self.fail("表有问题时不能发请求")

        with self.assertRaisesRegex(ValueError, reason):
            run(rows, send)

    def test_empty_table(self):
        self.rejected([], "空的")

    def test_duplicate_requests(self):
        self.rejected([books(params={"a": 1, "b": 2}), books(params={"b": 2, "a": 1}, note="换个说明")], "重复")
        validate([books(), books(identity="guest"), books(params={"a": 1})])

    def test_missing_expectation(self):
        for expect in (None, {}, Expect(None, 200), Expect(200, None), Expect(200, 200)):
            with self.subTest(expect=expect):
                self.rejected([books(expect=expect)], "缺少预期")

    def test_write_rows_must_be_refusals(self):
        for kind in (QUERY, DETAIL, ABSENT):
            with self.subTest(kind=kind):
                self.rejected([remove(kind=kind, expect=Expect(400, 400, data=None))], "写接口")
        for kind in (INVALID, ANONYMOUS, FORBIDDEN):
            self.rejected([remove(kind=kind, expect=Expect(200, 200))], "不能是成功")
            self.rejected([remove(kind=kind, expect=Expect(400, None, data=None))], "不能是成功")

    def test_post_query_must_be_declared(self):
        search = remove(path="/books/search", kind=QUERY, expect=OK_LIST)
        self.rejected([search], "写接口")
        search = remove(path="/books/search", kind=QUERY, expect=OK_LIST, read_only=True)
        self.assertEqual(run([search], always(Reply(200, 200, "", [{"id": "1"}])))[0].status, PASSED)

    def test_source_with_an_unknown_structure(self):
        for shape in (dict, {"items": Rows({"id": str})}):
            source = books(expect=Expect(200, 200, data=shape))
            self.rejected([source, books(path="/books/detail", params={"id": Pick(source, "id", False)})], "认不出")

    def test_unknown_kind_and_late_source(self):
        self.rejected([books(kind="other")], "不认识")
        self.rejected([books(params={"id": Pick(books(path="/later"), "id")})], "更靠前")


class ShapeTests(unittest.TestCase):
    def test_shapes(self):
        good = [(1, int), (None, None), ({"a": [1], "b": 0}, {"a": Rows(int, 1, 1)}), ("x", lambda value: "")]
        bad = [
            (True, int),
            (0, None),
            ({}, {"a": int}),
            ([], Rows(int, 1)),
            ([1, 2], Rows(int, 0, 1)),
            ([1, "2"], Rows(int)),
            (True, 1),
            ("x", lambda value: "不对"),
            (None, Sent("id")),
        ]
        for value, shape in good:
            self.assertEqual(mismatch(value, shape, {"id": None}), "")
        for value, shape in bad:
            self.assertNotEqual(mismatch(value, shape, {"id": None}), "", (value, shape))

    def test_problem_text_does_not_leak_values(self):
        self.assertNotIn("机密", mismatch({"a": "机密"}, {"a": int}) + mismatch("机密", "别的"))


class CoverageTests(unittest.TestCase):
    def test_tiers(self):
        sure = Expect(200, 200, data=Rows({"id": str}, 1))
        rows = [books(expect=sure), books(kind=ANONYMOUS), remove(), books(path="/shelves", kind=FORBIDDEN)]
        self.assertEqual(
            {key: found for key, found in coverage(rows).items() if found},
            {"checked": ["GET /books"], "refused": ["POST /books/remove"], "auth": ["GET /shelves"]},
        )

    def test_what_may_come_back_empty_is_not_checked(self):
        source = books(expect=Expect(200, 200, data=Rows({"id": str}, 1)))

        def tier(row):
            return next(key for key, found in coverage([source, row]).items() if row.operation in found)

        for data in (
            Rows({"id": str}),
            Page(Rows({"id": str}), "records", "total"),
            {"a": Rows(str), "b": Rows(str)},
            dict,
            lambda value: "",
        ):
            self.assertEqual(tier(books(path="/x", expect=Expect(200, 200, data=data))), "empty")
        for data in (
            Page(Rows({"id": str}, 1), "records", "total"),
            {"id": str},
            {"a": Rows(str, 1), "b": Rows(str)},
            lambda value: "" if value else "空的",
        ):
            self.assertEqual(tier(books(path="/x", expect=Expect(200, 200, data=data))), "checked")
        self.assertEqual(tier(books(path="/x", kind=ABSENT, expect=Expect(400, 404))), "empty")
        self.assertEqual(
            tier(
                books(
                    path="/x", kind=DETAIL, params={"id": Pick(source, "id")}, expect=Expect(200, 200, data={"id": str})
                )
            ),
            "checked",
        )
        self.assertEqual(
            tier(
                books(
                    path="/x",
                    kind=DETAIL,
                    params={"id": Pick(source, "id", False)},
                    expect=Expect(200, 200, data={"id": str}),
                )
            ),
            "unsent",
        )


if __name__ == "__main__":
    unittest.main()
