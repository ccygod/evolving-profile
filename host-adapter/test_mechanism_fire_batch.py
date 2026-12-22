"""触发计数的聚合写法（fire / flush）与钩子观测点：合成一行、带档位、探针不计、出错静默。"""
import importlib.util
import json
from pathlib import Path

import pytest

from lib import mechanism_fires as F
from lib import mechanism_observe as O

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def fire_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(F.ROOT_ENV, str(tmp_path))
    monkeypatch.delenv("EP_SYNTHETIC_TYPE", raising=False)
    monkeypatch.setattr(F._STATE, "counts", {})
    monkeypatch.setattr(F._STATE, "context", {})
    # fire() writes by itself 60 s after the last flush, which a long full run easily exceeds.
    monkeypatch.setattr(F._STATE, "calls", 0)
    monkeypatch.setattr(F._STATE, "last_flush", F.time.monotonic())
    yield tmp_path


def lines(root):
    return [json.loads(x) for p in root.glob("*.jsonl") for x in p.read_text(encoding="utf-8").splitlines()]


def test_many_fires_become_one_line(fire_dir):
    F.set_context(host="codex", tier="strong")
    for changed in (True, False, False, None):
        F.fire("m1", changed)
    F.fire("m2", False, weight=20)
    assert not lines(fire_dir)
    assert F.flush() and not F.flush()
    (row,) = lines(fire_dir)
    assert row["fires"] == {"m1": [1, 2, 1], "m2": [0, 20, 0]} and row["tier"] == "strong"
    by = F.summarize(1)["by_id"]
    assert by["m1"]["fires"] == 4 and by["m2"]["tiers"]["strong"]["unchanged"] == 20


def test_model_resolved_only_at_flush(fire_dir):
    asked = []
    F.set_context(host="codex", model=lambda: asked.append(1) or "")
    F.fire("m1")
    assert not asked
    F.flush()
    assert asked


def test_synthetic_traffic_is_kept_out_of_summary(fire_dir, monkeypatch):
    monkeypatch.setenv("EP_SYNTHETIC_TYPE", "hook_probe")
    F.fire("m1", True); F.flush()
    assert lines(fire_dir)[0]["synthetic"] is True and F.summarize(1)["by_id"] == {}


def test_switch_off_and_unwritable_are_silent(fire_dir, monkeypatch, tmp_path):
    monkeypatch.setenv(F.SWITCH_ENV, "0")
    F.fire("m1"); assert F.flush() is False
    monkeypatch.delenv(F.SWITCH_ENV)
    blocker = tmp_path / "file"; blocker.write_text("x")
    monkeypatch.setenv(F.ROOT_ENV, str(blocker / "sub"))
    F.fire("m1"); assert F.flush() is False


def test_never_writes_real_audit_dir_under_pytest(monkeypatch):
    monkeypatch.delenv(F.ROOT_ENV)
    monkeypatch.delenv("EVOLVING_PROFILE_STATE_ROOT", raising=False)
    F.fire("m1"); assert F.flush() is False


def test_double_import_shares_counts():
    spec = importlib.util.spec_from_file_location("fires_again", Path(F.__file__))
    other = importlib.util.module_from_spec(spec); spec.loader.exec_module(other)
    other.fire("m1", True)
    assert F._STATE.counts[""]["m1"] == [1, 0, 0]


def test_observers_swallow_bad_input():
    import recall
    for stage in ("entry", "route", "arranged", "host_fit", "packet", "没有这个阶段"):
        recall._observe(stage, object())
    O.entry(None); O.packet(None); O.host_fit(None)


def test_packet_counts_unchanged_turns_only_when_there_was_something():
    O.packet({"rendered_context": ""}, relevance={})
    assert "hook_relevance_annotate" not in F._STATE.counts.get("", {})


@pytest.mark.parametrize("folder", ["events", "guidance"])
def test_bridge_uses_loaded_module_and_copies_match(folder):
    path = REPO / folder / "mechanism_fire_bridge.py"
    assert path.read_bytes() == (REPO / "events" / "mechanism_fire_bridge.py").read_bytes()
    spec = importlib.util.spec_from_file_location("bridge_" + folder, path)
    bridge = importlib.util.module_from_spec(spec); spec.loader.exec_module(bridge)
    bridge.fire("m9", True)
    assert F._STATE.counts[""]["m9"] == [1, 0, 0]
