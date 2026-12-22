"""机制退役的执行层：谁能退、对谁生效、怎么撤销。"""
import json

import pytest

from lib import mechanism_retire as MR

STRONG, WEAK = "claude-opus-5-6", "claude-haiku-5-5"


def mech(**kw):
    return {"id": "m1", "class": "crutch", "kind": "model_workaround",
            "ablation": {"on": {"EP_T_M1": "1"}, "off": {"EP_T_M1": "0"}, "auto_retire": True}, **kw}


@pytest.fixture
def tiers(monkeypatch):
    from lib import model_tiers
    table = {STRONG: ("strong", "exact"), WEAK: ("weak", "exact")}
    monkeypatch.setattr(model_tiers, "tier_for", lambda m, **_k: dict(zip(("tier", "layer"), table.get(m, ("medium", "default")))))


@pytest.mark.parametrize("cls", ["wall", "fuse"])
@pytest.mark.parametrize("auto", [True, False])
def test_wall_and_fuse_never_retire(tmp_path, cls, auto):
    with pytest.raises(ValueError, match="永不退役"):
        MR.retire(mech(**{"class": cls}), reason="x", auto=auto, root=tmp_path)
    assert MR.load(tmp_path) == {} and MR.changes(tmp_path) == []


def test_auto_needs_workaround_kind_and_registry_permission(tmp_path):
    assert MR.refusal(mech(), auto=True) is None
    assert MR.refusal(mech(kind="resource_limit"), auto=True)
    assert MR.refusal(mech(kind="resource_limit"), auto=False) is None
    no = mech(); no["ablation"] = {**no["ablation"], "auto_retire": False}
    assert MR.refusal(no, auto=True)
    assert MR.refusal(mech(ablation={}), auto=False) and MR.refusal(None, auto=False)


def test_apply_only_strong_and_user_value_wins(tmp_path, tiers):
    MR.retire(mech(), reason="r", auto=True, root=tmp_path)
    env = {}
    assert MR.apply(STRONG, env=env, root=tmp_path) == ["m1"] and env == {"EP_T_M1": "0"}
    for other in (WEAK, "没见过的模型", None):
        env = {}
        assert MR.apply(other, env=env, root=tmp_path) == [] and env == {}
    env = {"EP_T_M1": "1"}
    assert MR.apply(STRONG, env=env, root=tmp_path) == [] and env == {"EP_T_M1": "1"}
    env = {"EP_MECHANISM_RETIRE": "0"}
    assert MR.apply(STRONG, env=env, root=tmp_path) == [] and "EP_T_M1" not in env


def test_model_is_not_resolved_when_nothing_is_retired(tmp_path):
    def boom():
        raise AssertionError("没有退役项时不该去认模型")
    assert MR.apply(boom, env={}, root=tmp_path) == []


def test_restore_logs_and_is_complete(tmp_path, tiers):
    MR.retire(mech(), reason="r", evidence={"n": 160}, auto=True, root=tmp_path)
    assert MR.changes(tmp_path)[-1]["undo"] == "ep mechanisms restore m1"
    assert MR.restore("m1", reason="撤", root=tmp_path) and not MR.restore("m1", reason="撤", root=tmp_path)
    env = {}
    assert MR.apply(STRONG, env=env, root=tmp_path) == [] and env == {}
    assert [r["action"] for r in MR.changes(tmp_path)] == ["retire", "restore"]
    assert MR.last_change("m1", "restore", tmp_path)["reason"] == "撤"


def test_corrupt_state_means_nothing_retired(tmp_path):
    path = tmp_path / "mechanisms" / "retired.json"
    path.parent.mkdir()
    for text in ("{坏", "[]", json.dumps({"retired": ["x"]})):
        path.write_text(text, encoding="utf-8")
        assert MR.load(tmp_path) == {} and MR.apply(STRONG, env={}, root=tmp_path) == []


def test_cli_restore_through_registry_command(tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    MR.retire(mech(), reason="r", root=tmp_path)
    spec = importlib.util.spec_from_file_location("reg_cli", Path(__file__).with_name("mechanism-registry.py"))
    cli = importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)
    assert cli.main(["restore", "m1"]) == 0 and MR.load(tmp_path) == {}
    assert "m1" in capsys.readouterr().out
    assert cli.main(["retire", "supersession_default_hide", "--reason", "x"]) == 2
