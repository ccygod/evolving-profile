"""Standing parts of an injection are said once per session. All fixtures are invented."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import injection_layout as layout  # noqa: E402
from lib.injection_polish import _FOOTER, _PACKET_NOTE, polish  # noqa: E402

RULE = "- 硬约束 rule-1：交付前必须核对数字｜适用：所有交付｜例外：草稿"
BODY = (
    '<evolving_profile_memory_use_instruction version="v" sha256="s" deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>\n'
    '<evolving_profile_navigation_map deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>\n'
    '<evolving_profile_guidance_entry version="v" mode="forced_task_guidance_check">\n'
    "coverage=complete_active_set；0 条稳定协作骨架；0 条候选偏好已写入本轮上下文；0 个模型章节；0 条未读。\n"
    "用户明确的硬约束（全局红线每轮都给）：\n" + RULE + "\n" + _FOOTER + "</evolving_profile_guidance_entry>\n"
    '<evolving_profile_memory_packet priority="reference_only">\n' + _PACKET_NOTE +
    "- [来源陈述（未独立核验）｜claim=m1｜时间=2026-05-04T10:11:12.130000+00:00]\n  - 展厅灯光用暖色\n</evolving_profile_memory_packet>\n"
    '<evolving_profile_memory_route check_id="c">\n本轮已执行低成本目录探针：{}\n没有认出明确的历史信号，现有上下文够就直接处理。\n</evolving_profile_memory_route>')


def turn(tmp_path, body=BODY, session="s"):
    ledger = layout.InjectionLedger(tmp_path, session)
    text = polish(body, ledger)
    ledger.save()
    return text


def test_first_turn_is_complete_and_later_ones_are_short(tmp_path):
    first, second = turn(tmp_path), turn(tmp_path)
    for part in (RULE, _FOOTER, _PACKET_NOTE, "没有认出明确的历史信号"):
        assert part in first
    assert "- 硬约束：交付前必须核对数字\n" in second and "例外：草稿" not in second
    assert "coverage=" not in second and _FOOTER not in second and "没有认出" not in second and _PACKET_NOTE not in second
    for text in (first, second):
        assert text.count("<ep_unchanged>") == 1 and "使用说明、目录地图" in text and "deduped=" not in text
        assert "claim=m1｜时间=2026-05-04]" in text and "展厅灯光用暖色" in text
    assert len(second) < len(first) * 0.7


def test_everything_is_said_again_after_a_while_and_in_a_new_session(tmp_path):
    turn(tmp_path)
    for _ in range(layout.REDELIVER_AFTER_PROMPTS - 1):
        assert RULE not in turn(tmp_path)
    assert RULE in turn(tmp_path)
    assert RULE in turn(tmp_path, session="other")


def test_a_changed_rule_and_a_real_route_hint_are_not_shortened(tmp_path):
    turn(tmp_path)
    assert "例外：内部草稿" in turn(tmp_path, BODY.replace("例外：草稿", "例外：内部草稿"))
    hint = BODY.replace("没有认出明确的历史信号，现有上下文够就直接处理。", "像是单点历史问题：建议先调 user_recall。")
    assert "建议先调 user_recall" in turn(tmp_path, hint)


def test_off_switch_and_missing_session_change_nothing(tmp_path, monkeypatch):
    assert polish(BODY, layout.InjectionLedger(tmp_path, None)) == BODY
    monkeypatch.setenv(layout.ENV_SLIM, "0")
    assert turn(tmp_path) == BODY
