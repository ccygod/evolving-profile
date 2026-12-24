"""Which mental models a question had a use for is reported to the API; probes and replays are not."""
import json
import threading

import controller

SECTION = "## 验收标准\n质量验收必须检查端到端证据，先看回归测试结果再下判断。"
QUERY = "这次验收的质量检查要看哪些证据和回归测试？"


def instance(model):
    self = object.__new__(controller.MemoryQueryController)
    self.mental_model_lock, self.mental_model_cache = threading.Lock(), {}
    self.read_semaphore = threading.Semaphore(1)
    self.status = type("Status", (), {"update": lambda *a, **k: None})()
    self.calls, self.told = [], threading.Event()

    def upstream(method, path, body, headers, timeout):
        self.calls.append(path)
        if "?detail=metadata" in path:
            self.told.set()
            return 200, {}, b"{}"
        return 200, {}, json.dumps({"items": [model]}).encode()

    self.upstream = upstream
    return self


def page(**over):
    return {"id": "demo-delivery", "name": "交付方法", "content": SECTION, "is_stale": False,
            "last_refreshed_at": "2026-07-01T00:00:00+00:00", "freshness": {"state": "current", "notice": None}, **over}


def ask(self, headers=None):
    return self.stable_mental_model_sidecar("demo", QUERY, {}, headers or {}, 1.0)


def test_a_delivered_section_is_dated_and_reported_as_used():
    self = instance(page())
    items, _ = ask(self)
    assert "内容截至 2026-07-01" in items[0]["text"]
    assert self.told.wait(5)
    assert self.calls[-1].endswith("/mental-models/demo-delivery?detail=metadata")


def test_a_section_withheld_because_its_source_changed_is_reported_too():
    self = instance(page(is_stale=True, freshness={"state": "source_changed", "notice": "来源已变，可能过时"}))
    items, receipt = ask(self)
    assert items == [] and receipt["excluded_stale"] == 1
    assert self.told.wait(5)


def test_a_section_that_may_still_be_used_carries_the_warning(monkeypatch):
    from lib import guidance_provenance

    monkeypatch.setattr(guidance_provenance, "revalidate_model_section",
                        lambda *a, **k: {"allowed": True, "source_ids": ["s1"]})
    self = instance(page(is_stale=True, freshness={"state": "source_changed", "notice": "来源已变，可能过时"}))
    items, _ = ask(self)
    assert "来源已变，可能过时" in items[0]["text"]


def test_probes_and_replays_are_not_readers():
    for headers in ({"X-Memory-Prompt-Origin": "test_probe"}, {"X-Memory-Execution-Mode": "shadow_replay"}):
        self = instance(page())
        assert ask(self, headers)[0]
        assert self.note_mental_model_use("demo", QUERY, {}, headers, [(ask(self, headers)[0][0], "demo-delivery")]) == []
        assert not self.told.wait(0.2)


def test_without_the_on_demand_policy_nothing_changes():
    model = page()
    del model["freshness"]
    self = instance(model)
    items, _ = ask(self)
    assert items[0]["text"].startswith("【心智模型｜交付方法｜验收标准】\n")
    assert not self.told.wait(0.2)
