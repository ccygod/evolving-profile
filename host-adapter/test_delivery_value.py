"""Memories that tell nothing stay behind; foreign demands carry a note. All fixtures are invented."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import delivery_value as dv  # noqa: E402
from lib.memory_background import ELSEWHERE_FIELD, ELSEWHERE_NOTE  # noqa: E402
from lib.memory_packet import build_memory_packet  # noqa: E402

PROMPT = "星河学院展厅的灯带要什么型号，装多高"
FACT = "星河学院展厅的灯带由乙方供货，型号为暖白三千开，安装高度两米六，验收日期定在五月底，备件多留两卷，走线从东墙吊顶内穿过"


def row(id, text, score=0.6, type="world", **metadata):
    return {"id": id, "type": type, "text": text, "metadata": {**metadata, "_ccy_admission": {"judge_score": score}}}


def held(*rows, prompt=PROMPT):
    kept, gone = dv.hold(prompt, list(rows))
    assert [r["id"] for r in rows if r["id"] not in gone] == [r["id"] for r in kept]
    return gone


def test_old_requests_that_only_resemble_the_prompt_stay_behind_and_facts_go_out():
    assert held(row("ask", "你再看看展厅吧"), row("fact", FACT), row("other", "我觉得还行，你继续", 0.9)) == ["ask", "other"]


def test_the_best_of_a_prompt_always_goes_out():
    assert held(row("ask", "你再看看展厅吧"), row("ask2", "你弄吧", 0.2)) == ["ask2"]


def test_a_repetition_goes_after_the_first_copy():
    again = "星河学院展厅的灯带由乙方供货，安装高度两米六"
    first, second = dv.features(PROMPT, [(FACT, False, False), (again, False, False)])
    assert (first[4], second[4]) == (0.0, 1.0)


def test_rules_unscored_rows_and_requests_for_own_words_are_left_alone():
    standing = row("rule", "你以后都先看展厅", speech_act="standing_instruction")
    unscored = {"id": "policy", "type": "direct_policy", "text": "先看", "metadata": {}}
    assert held(standing, unscored, row("fact", FACT)) == []
    assert held(row("ask", "你再看看展厅吧"), row("fact", FACT), prompt="我之前让你看展厅的原话是什么") == []


def test_archive_copies_need_a_high_score():
    assert held(row("old", FACT, 0.6, scope="archive"), row("fact", FACT)) == ["old"]
    assert held(row("old", FACT, 0.9, scope="archive")) == []


def test_a_demand_from_another_folder_gets_a_note():
    text = "所有文件只能保存到归档文件夹"
    rows = [row("far", text, project="/Users/someone/Projects/甲"), row("near", text, project="/Users/someone/Projects/乙/子目录"),
            row("fact", FACT, project="/Users/someone/Projects/甲")]
    marked = dv.mark_elsewhere(rows, "/Users/someone/Projects/乙")
    assert [r["id"] for r in marked if r["metadata"].get(ELSEWHERE_FIELD)] == ["far"]
    packet = build_memory_packet(full_prompt="q", items=marked[:1] + marked[2:], required_slots=[], max_rendered_chars=4000)["rendered_context"]
    assert packet.count(ELSEWHERE_NOTE) == 1 and text + "\n    " + ELSEWHERE_NOTE in packet
    assert dv.mark_elsewhere(rows, "") == rows


def test_switched_off_nothing_changes(monkeypatch):
    monkeypatch.setenv(dv.ENV_KEY, "off")
    rows = [row("ask", "你再看看展厅吧"), row("fact", FACT, project="/Users/someone/Projects/甲")]
    assert dv.hold(PROMPT, rows) == (rows, []) and dv.mark_elsewhere(rows, "/Users/someone/Projects/乙") == rows
