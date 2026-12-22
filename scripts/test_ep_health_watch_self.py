"""The health watch reports what it could not read itself, and a token guard that cannot count."""
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ep_health_watch_self", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


@pytest.fixture(autouse=True)
def clean():
    hw.BLIND.clear()
    yield
    hw.BLIND.clear()


def _ids(res):
    return [a["id"] for a in res["alerts"]]


def test_nothing_unread_is_ok():
    assert hw.check_self()["status"] == "ok"


def test_damaged_knowledge_config_is_reported_but_a_missing_one_is_not(tmp_path):
    assert hw._knowledge_paths(tmp_path) == {} and not hw.BLIND
    cfg = tmp_path / ".evolving-profile" / "knowledge-plane" / "config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{broken")
    assert hw._knowledge_paths(tmp_path) == {}
    assert _ids(hw.check_self()) == ["health_watch:blind:knowledge-base folders to protect"]


def test_damaged_service_definition_is_reported(tmp_path):
    (tmp_path / "com.evolving-profile.api.plist").write_text("not a plist")
    assert hw._referenced_paths(tmp_path, tmp_path) == {}
    assert _ids(hw.check_self()) == ["health_watch:blind:service definition com.evolving-profile.api.plist"]


def test_damaged_protected_list_is_not_replaced(tmp_path):
    manifest = tmp_path / "protected-paths.json"
    manifest.write_text("{broken")
    res = hw.run_check("protected_paths", lambda: hw.check_protected_paths(tmp_path, manifest, tmp_path))
    assert _ids(res) == ["protected_paths:check_error"]
    assert manifest.read_text() == "{broken"


def test_token_budget_states():
    def down():
        raise OSError("refused")
    assert _ids(hw.check_token_budget(down)) == ["token_budget:unreadable"]
    assert hw.check_token_budget(lambda: {"today_tokens": 1, "effective_tier": "ok"})["status"] == "ok"
    res = hw.check_token_budget(lambda: {"incomplete": ["limits"]})
    assert _ids(res) == ["token_budget:incomplete"] and "limits" in json.dumps(res)
