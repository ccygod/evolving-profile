#!/usr/bin/env python3
"""List-type API calls that must see superseded history carry include_superseded=true."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.parse

import controller


class _Status:
    def update(self, **_kw):
        pass


def _app(responses: dict):
    app = object.__new__(controller.MemoryQueryController)
    app.read_semaphore = threading.Semaphore(4)
    app.status = _Status()
    app.config = {}
    app.calls = []

    def upstream(method, path, body, headers, timeout):
        app.calls.append(path)
        for prefix, payload in responses.items():
            if prefix in path:
                return 200, {}, json.dumps(payload).encode()
        return 404, {}, b"{}"

    app.upstream = upstream
    return app


def _query(path):
    return urllib.parse.parse_qs(urllib.parse.urlparse(path).query)


class IncludeSupersededTest(unittest.TestCase):
    def test_observation_timeline_path_includes_superseded(self):
        path = controller.observation_timeline_path("bank 1")
        self.assertIn("/banks/bank%201/memories/list?", path)
        q = _query(path)
        self.assertEqual(q["include_superseded"], ["true"])
        self.assertEqual((q["type"], q["limit"], q["offset"]), (["observation"], ["500"], ["0"]))

    def test_anchor_readback_list_call_includes_superseded(self):
        app = _app({"/memories/list": {"items": [{"id": "m1", "text": "旧版配置值是 ALPHA-7"}]}})
        items, receipt = app.anchored_evidence_lookup("b1", "ALPHA-7", {}, 5)
        self.assertEqual([i["id"] for i in items], ["m1"])
        self.assertEqual(_query(app.calls[0])["include_superseded"], ["true"])

    def test_graph_call_includes_superseded_only_for_historical_queries(self):
        from unittest.mock import patch
        graph = {"/graph": {"nodes": [], "edges": []}}
        for historical in (True, False):
            app = _app(graph)
            with patch.object(controller, "requires_historical_bank_recall", return_value=historical):
                app.graph_closure_lookup("b1", "示例问题", {}, 3)
            calls = [c for c in app.calls if "/graph?" in c]
            self.assertTrue(calls)
            for c in calls:
                self.assertEqual("include_superseded" in _query(c), historical)
                if historical:
                    self.assertEqual(_query(c)["include_superseded"], ["true"])


if __name__ == "__main__":
    unittest.main()
