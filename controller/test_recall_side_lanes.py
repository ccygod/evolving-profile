"""Work that does not depend on the searches runs beside them, not after them."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import controller


def instance():
    return object.__new__(controller.MemoryQueryController)


def test_database_rows_read_during_the_search_are_applied_to_the_result():
    with ThreadPoolExecutor() as pool:
        lanes = pool.submit(lambda: ([("project", "demo", "active", "s", "2026-01-01")],
                                     [("7", "a.pdf", "/x/a.pdf", "pdf", "p", "snippet", "2026-01-01")], None))
        result = {"results": [{"id": "m", "text": "记忆", "score": 0.5}]}
        instance()._apply_v6_trust_and_state(result, {"query": "a.pdf"}, lanes)
    assert result["entity_state_hints"][0]["entity_key"] == "demo"
    assert [item["id"] for item in result["results"]] == ["artifact-7", "m"]


def test_a_failed_database_lane_is_noted_and_keeps_the_result():
    with ThreadPoolExecutor() as pool:
        lanes = pool.submit(lambda: 1 / 0)
        result = {"results": [{"id": "m", "text": "记忆", "score": 0.5}]}
        instance()._apply_v6_trust_and_state(result, {"query": "x"}, lanes)
    assert [item["id"] for item in result["results"]] == ["m"]
    assert result["query_controller"]["optional_lane_errors"] == {"database_lanes": "ZeroDivisionError"}


def test_the_database_lane_starts_before_the_search_returns():
    self = instance()
    self.config = {}
    self.inflight_lock, self.inflight_requests = threading.Lock(), {}
    started = threading.Event()
    self._recall_key = self._foreground_reuse_key = lambda *a: "k"
    self._foreground_reuse_get = lambda *a: None
    self._foreground_reuse_put = lambda *a: None
    self._v6_database_rows = lambda body: started.set() or ([], [], None)

    def search(*args):
        assert started.wait(5)
        return {"results": [], "query_controller": {"execution_complete": True}}

    self._execute_recall_uncached = search
    assert self.execute_recall("/p", {"query": "q"}, {}, "bank")["results"] == []
