"""Panel routes are registered once, in a fixed order, behind the same gates as before."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import _platform_paths
import server

GET_TABLES = (server._GET_OPEN_ROUTES, server._GET_CORE_ROUTES, server._GET_ROUTES)
DIAGNOSTIC_PREFIXES = ("/api/apifox/", "/api/db-schema/")


class Recorder:
    """The few handler methods the dispatchers and route functions rely on."""

    _dispatch_GET = server.H._dispatch_GET
    _dispatch_POST = server.H._dispatch_POST
    _diagnostic_allowed = server.H._diagnostic_allowed
    _qs_flag = server.H._qs_flag

    def __init__(self, path, body=None):
        self.path = path
        self.body = {} if body is None else body
        self.responses = []
        self.server = SimpleNamespace(session_token="synthetic-session-token")

    def _json(self, status, payload, no_cache=True):
        self.responses.append((status, payload))

    def _body(self):
        return self.body


class Extension:
    def __init__(self):
        self.seen = []

    def dispatch(self, method, handler, path, query, body=None):
        self.seen.append((method, path))
        return True


def exact_paths(*tables):
    return [path for table in tables for paths, _prefix, _when, _function in table for path in paths]


class RouteTableTests(unittest.TestCase):
    def test_each_path_is_registered_once_per_method(self):
        for label, paths in (("GET", exact_paths(*GET_TABLES)), ("POST", exact_paths(server._POST_ROUTES))):
            with self.subTest(label):
                self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(sum(len(table) for table in GET_TABLES), 33)
        self.assertEqual(len(server._POST_ROUTES), 7)

    def test_every_entry_names_at_least_one_way_to_match(self):
        for paths, prefix, when, function in (*GET_TABLES[0], *GET_TABLES[1], *GET_TABLES[2], *server._POST_ROUTES):
            with self.subTest(function.__name__):
                self.assertTrue(paths or prefix or when)

    def test_first_registered_route_wins(self):
        table = []

        @server._route(table, "/a")
        def exact(*_):
            return "exact"

        @server._route(table, prefix="/a")
        def by_prefix(*_):
            return "prefix"

        @server._route(table, when=lambda path: path.endswith(".md"))
        def by_predicate(*_):
            return "predicate"

        self.assertIs(server._find_route(table, "/a"), exact)
        self.assertIs(server._find_route(table, "/a/b"), by_prefix)
        self.assertIs(server._find_route(table, "/notes.md"), by_predicate)
        self.assertIsNone(server._find_route(table, "/other"))


class DispatchTests(unittest.TestCase):
    def get(self, path):
        handler = Recorder(path)
        handler._dispatch_GET()
        return handler.responses

    def post(self, path, body=None):
        handler = Recorder(path, body)
        handler._dispatch_POST()
        return handler.responses

    def test_session_is_answered_before_any_gate(self):
        self.assertEqual(self.get("/api/session"), [(200, {"ok": True, "token": "synthetic-session-token"})])

    def test_unknown_paths_are_not_found(self):
        self.assertEqual(self.get("/api/no-such-route"), [(404, {"ok": False, "error": "not found"})])
        self.assertEqual(self.post("/api/no-such-route"), [(404, {"ok": False, "error": "not found"})])

    def test_operations_that_change_state_refuse_get(self):
        for path in (
            "/api/catalog/reload",
            "/api/db-schema/sync-stream",
            "/api/db-schema/patrol-stream",
            "/api/catalog?reload=1",
        ):
            with self.subTest(path):
                responses = self.get(path)
                self.assertEqual([status for status, _ in responses], [405])

    def test_undeclared_diagnostics_are_refused_before_their_handlers(self):
        self.assertEqual(server.cat.PACKS[0].get("diagnostic_capabilities"), [])
        gated = [
            path
            for path in exact_paths(server._GET_ROUTES)
            if path.startswith(DIAGNOSTIC_PREFIXES) or path == "/api/coverage"
        ]
        self.assertGreaterEqual(len(gated), 6)
        for path in gated:
            with self.subTest("GET " + path):
                ((status, payload),) = self.get(path)
                self.assertEqual((status, payload["status"], payload["ok"]), (404, "incomplete", None))
        for path in [path for path in exact_paths(server._POST_ROUTES) if path.startswith(DIAGNOSTIC_PREFIXES)]:
            with self.subTest("POST " + path):
                ((status, payload),) = self.post(path)
                self.assertEqual((status, payload["status"], payload["ok"]), (404, "incomplete", None))

    def test_pack_extension_may_replace_ordinary_routes_but_not_core_ones(self):
        extension = Extension()
        with patch.object(server, "PANEL_EXTENSIONS", (("demo_pack", extension),)):
            self.assertEqual(self.get("/api/history"), [])
            self.assertEqual(extension.seen, [("GET", "/api/history")])
            for path in exact_paths(server._GET_CORE_ROUTES):
                with self.subTest(path):
                    responses = self.get(path)
                    self.assertTrue(responses, "core route was not answered by the platform")
            self.assertEqual(extension.seen, [("GET", "/api/history")])

    def test_post_body_must_be_an_object(self):
        self.assertEqual(
            self.post("/api/run-case", ["DEMO-R01"]), [(400, {"ok": False, "error": "请求 JSON 须为对象"})]
        )


if __name__ == "__main__":
    unittest.main()
