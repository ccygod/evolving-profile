"""Health watch: a mental model is reported when its refresh is due and did not happen, not for being old."""
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


def judged(due, state="current"):
    return {"state": state, "refresh_due": due}


def run(monkeypatch, age, freshness, fetch=None):
    rows = [{"bank_id": "demo", "id": "p", "name": "交付方法", "age_days": age}]
    monkeypatch.setattr(hw, "sql_json", lambda env, query: rows)
    item = {"id": "p", **({"freshness": freshness} if freshness else {})}
    return hw.check_mental_models({}, fetch or (lambda url: {"items": [item]}))


@pytest.mark.parametrize(
    ("age", "freshness", "reported"),
    [
        (60, judged(False), False),  # nothing changed in it
        (60, judged(True), True),
        (8, judged(True), False),  # fell due a day ago
        (3, judged(True, "source_changed"), False),
        (8, None, True),  # the ``always`` policy keeps its rule
        (3, None, False),
    ],
)
def test_overdue(monkeypatch, age, freshness, reported):
    out = run(monkeypatch, age, freshness)
    assert [a["id"] for a in out["alerts"]] == (["mental_models:demo:stale"] if reported else [])


def test_an_api_that_does_not_answer_is_said_not_guessed(monkeypatch):
    def down(url):
        raise OSError("refused")

    out = run(monkeypatch, 60, None, down)
    assert [a["id"] for a in out["alerts"]] == ["mental_models:demo:unchecked"]
    assert '"stale": 0' in json.dumps(out)
