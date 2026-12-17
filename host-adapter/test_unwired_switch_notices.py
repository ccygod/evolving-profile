"""没有读取方的开关：翻了要有一次性提示；demotion.suggest_enabled 已接线，关掉就不出清单。全部用临时数据。"""
from __future__ import annotations

import io
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import flywheel_common as FC  # noqa: E402
from lib import kb_governance as GOV  # noqa: E402
from lib import utility_config as UC  # noqa: E402
from lib import utility_credits as UCR  # noqa: E402


def test_utility_unwired_notice_once(monkeypatch):
    monkeypatch.setattr(UC, "_NOTICED", set())
    out = io.StringIO()
    cfg = UC.load_config(overrides={"thompson_ranking": {"enabled": True}})  # 经 load_config 提示到真实 stderr，这里只验返回值
    assert cfg["thompson_ranking"]["enabled"] is True
    first = UC.notice_unwired({"policy_router": {"enabled": True}, "arbiter": {"enabled": True}}, stream=out)
    again = UC.notice_unwired({"policy_router": {"enabled": True}}, stream=out)
    assert first == ["utility.policy_router.enabled", "utility.arbiter.enabled"] and again == []
    assert "没有读取方" in out.getvalue()


def test_utility_default_config_is_silent(monkeypatch, capsys):
    monkeypatch.setattr(UC, "_NOTICED", set())
    UC.load_config()
    assert capsys.readouterr().err == ""


def test_flywheel_unwired_notice_only_when_user_sets_it(monkeypatch, capsys):
    monkeypatch.setattr(FC, "_NOTICED", set())
    FC.fcfg({})
    FC.fcfg({"flywheel": {"gate_enabled": True}})
    assert capsys.readouterr().err == ""
    FC.fcfg({"flywheel": {"niche_profile_enabled": True, "discover_enabled": False}})
    err = capsys.readouterr().err
    assert "niche_profile_enabled" in err and "discover_enabled" not in err
    FC.fcfg({"flywheel": {"niche_profile_enabled": True}})
    assert capsys.readouterr().err == ""  # 每进程一次


def test_cadence_unwired_notice(monkeypatch, capsys):
    monkeypatch.setattr(GOV, "_NOTICED", set())

    class KP:
        def load_config(self):
            return {}
    GOV.gcfg(KP(), {})
    assert capsys.readouterr().err == ""
    g = GOV.gcfg(KP(), {"governance": {"cadence_enabled": True}})
    assert g["cadence_enabled"] is True
    assert "cadence_enabled" in capsys.readouterr().err
    GOV.gcfg(KP(), {"governance": {"cadence_enabled": True}})
    assert capsys.readouterr().err == ""


def test_demotion_suggest_switch_is_wired(tmp_path):
    store = UCR.CreditStore(tmp_path / "c.sqlite")
    cfg = UC.load_config()

    def task(tid):
        return {"task_id": tid, "check_id": "c-" + tid, "host": "claude-code", "model": "m", "kind": "dialog",
                "stratum": "control", "memories": [{"id": "x"}]}
    for i in range(8):
        store.record_event(task=task(f"t{i}"), memory_id="m1", family="claude", delta=-1, basis="deterministic", stable=True,
                           scope="drop", root_cause=None, gate_note="", batch_id="b")
    assert [c["memory_id"] for c in UCR.demotion_candidates(store, cfg)] == ["m1"]
    off = UC.load_config(overrides={"demotion": {"suggest_enabled": False}})
    assert UCR.demotion_candidates(store, off) == []
