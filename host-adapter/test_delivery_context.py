"""What the automatic recall asks, sends and leaves out in a running conversation. All fixtures are invented."""
import json

import pytest

from lib import ask_outcome as ao
from lib import relevance_judge as rj
from lib.context_coordination import select_live_context_reactivations, was_compacted

ANCHORED = "做成固定检查（接上文：要我把重跑提问做成每次改动前后的检查吗？）"


def test_a_follow_up_is_judged_with_what_it_refers_to():
    assert rj.asked("做成固定检查", ANCHORED) == ANCHORED
    assert rj.asked("培训大纲怎么定的", "培训大纲怎么定的") == "培训大纲怎么定的"
    assert rj.asked("培训大纲怎么定的", "培训大纲怎么定的\n项目：x") == "培训大纲怎么定的"  # other envelopes stay out
    assert rj.asked("", "只有解析后的") == "只有解析后的"


def _said(i, score, text="把封面换成蓝色的那一版吧", **meta):
    return {"id": i, "type": "world", "text": text,
            "metadata": {"source_role": "user", "_ccy_admission": {"judge_score": score}, **meta}}


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(ao.ENV_KEY, "on")


def test_only_the_closest_bare_requests_are_delivered(on):
    items = [_said("a", 0.4), _said("b", 0.7), _said("c", 0.95), _said("d", 0.6), _said("h", 0.5), _said("e", 0.2, _ep_outcome="改好了"),
             _said("f", 0.2, text="用户要求封面用蓝色 | When: 2026-01-01 | Involving: 用户"), {"id": "g", "text": "x", "metadata": {}}]
    kept, held = ao.hold_bare(items, "封面最后用了哪一版")
    assert [i["id"] for i in kept] == ["b", "c", "d", "h", "e", "f", "g"] and held == ["a"]


def test_asking_for_ones_own_words_holds_nothing_back(on):
    items = [_said(str(i), 0.5) for i in range(6)]
    assert ao.hold_bare(items, "我之前说过的原话是什么") == (items, [])


def test_earlier_messages_are_repeated_only_after_a_compaction(tmp_path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
    assert was_compacted(str(transcript)) is False
    transcript.write_text(transcript.read_text() + '{"type":"system","subtype":"compact_boundary"}\n')
    assert was_compacted(str(transcript)) is True
    assert was_compacted(None) is True and was_compacted(str(tmp_path / "gone")) is True
    profile = {"prompt": "前面说的封面颜色", "older": ["封面颜色用蓝色，前面说的"], "native_context_estimated_tokens": 9000}
    assert select_live_context_reactivations({**profile, "compacted": False}, {})[0] == []
    assert select_live_context_reactivations({**profile, "compacted": True}, {})[0]
