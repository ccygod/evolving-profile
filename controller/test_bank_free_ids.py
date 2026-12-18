"""复审 A1：控制器不再写死主库编号与带真名的心智模型编号。数据全部虚构。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import controller
from lib import guidance_provenance

HERE = Path(__file__).resolve().parent


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for name in ("EVOLVING_PROFILE_BANK_ID", "EVOLVING_PROFILE_GUIDANCE_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    return tmp_path


def test_source_has_no_bank_literal():
    src = (HERE / "controller.py").read_text(encoding="utf-8")
    assert not re.search(r"[a-z]{4,}-memory(?:-[a-z0-9]+)*-20\d{6}", src)
    assert not re.search(r'== "[a-z]+-cognition-learning"', src)


def test_fast_snapshot_default_follows_the_resolved_bank(clean_env, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_BANK_ID", "fictional-bank")
    path = controller.default_fast_memory_snapshot()
    assert path.name == "fictional-bank.memory_units.jsonl"
    assert path.parent == controller.DEFAULT_FAST_MEMORY_SNAPSHOT_DIR
    monkeypatch.delenv("EVOLVING_PROFILE_BANK_ID")
    (clean_env / "guidance-v1").mkdir()
    (clean_env / "guidance-v1" / "guidance-v1.json").write_text(json.dumps({"bank_id": "from-config"}))
    assert controller.default_fast_memory_snapshot().name == "from-config.memory_units.jsonl"


def test_fast_snapshot_without_bank_uses_placeholder(clean_env):
    from fast_bank import DEFAULT_SNAPSHOT
    assert controller.default_fast_memory_snapshot() == DEFAULT_SNAPSHOT


@pytest.mark.parametrize("model_id", ["ep-user-cognition-learning", "fictionalowner-cognition-learning"])
def test_cognition_model_scope_is_matched_by_suffix(monkeypatch, model_id):
    monkeypatch.setattr(guidance_provenance, "guidance_source_decision", lambda item: {"allowed": True})
    item = {"type": "mental_model", "text": "冲突与未决项",
            "metadata": {"mental_model_id": model_id, "mental_model_section_gate": True}}
    ok, why = controller.qualify_stable_mental_model("这次交付的验收边界怎么定", item)
    assert not ok and why.get("applicability_scope") == "cognition_model_outside_scope"
