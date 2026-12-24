"""Standing parts of an injection are said once per session. All fixtures are invented."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import injection_layout as layout  # noqa: E402
from lib.injection_polish import _FOOTER, _PACKET_NOTE, add_clock, claim_times, polish  # noqa: E402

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


MEMORIES = (
    "<evolving_profile_memories>\n以下是历史记忆，不相关内容请忽略：\nCurrent time - 2026-05-06 10:00\n\n\n\n"
    '<evolving_profile_memory_packet priority="reference_only">\n<full_prompt source="x">{asked}</full_prompt>\n'
    "- [来源陈述｜claim=m1｜时间=2026-05-04]\n  - 展厅灯光用暖色\n</evolving_profile_memory_packet>\n"
    "<memory_query_receipt>shape=point｜scope=indexed</memory_query_receipt>\n\n</evolving_profile_memories>\n"
    '<evolving_profile_guidance_entry version="v" mode="forced_task_guidance_check">\n- 候选偏好 p-1：先列计划\n\n'
    "另有 1 条候选偏好与本轮提问字面关联不明显，未展开：p-2（展示图表时）。需要时用 read_preference_unit 按编号读。\n</evolving_profile_guidance_entry>")


def test_the_prompt_is_not_repeated_but_what_it_refers_to_is(tmp_path):
    plain = turn(tmp_path, MEMORIES.format(asked="把展厅灯光改一下"))
    assert "把展厅灯光改一下" not in plain and "<full_prompt" not in plain
    referred = turn(tmp_path, MEMORIES.format(asked="改吧（接上文：展厅灯光要不要换成暖色）"))
    assert "<full_prompt>（接上文：展厅灯光要不要换成暖色）</full_prompt>" in referred


def test_notes_that_help_once_are_given_once_and_the_receipt_never(tmp_path):
    first, second = (turn(tmp_path, MEMORIES.format(asked="q")) for _ in range(2))
    assert "p-2（展示图表时）" in first and "p-2" not in second
    assert "以下是历史记忆" in first and "以下是历史记忆" not in second
    for text in (first, second):
        assert "shape=point" not in text and "\n\n\n" not in text
        assert "展厅灯光用暖色" in text and "候选偏好 p-1" in text and "Current time - 2026-05-06 10:00\n<" in text


def test_the_map_counts_as_changed_only_when_its_topics_change():
    name, line = "evolving_profile_navigation_map", "偏好：已审阅 {n} 条。版本 {v}。\ndomain:a1｜展厅{more}\ndomain:{second}｜采购\n"
    digest = lambda **kw: layout.block_digest(name, line.format(**{"n": 9, "v": "aa", "more": "…", "second": "b2", **kw}))
    assert digest() == digest(n=12, v="bb", more="灯光与布局…") != digest(second="c3")


def memory(claim, at, text="展厅灯光"):
    return f"- [来源陈述（未独立核验）｜claim={claim}｜时间={at}]\n  - {text} {claim}"


def packet(*memories):
    return '<evolving_profile_memory_packet priority="reference_only">\n' + "\n\n".join(memories) + "\n</evolving_profile_memory_packet>"


def shown(tmp_path, *memories, room=None):
    body = packet(*memories)
    return add_clock(turn(tmp_path, body), claim_times(body), room)


def test_a_memory_is_dated_by_the_owners_day_not_by_utc(tmp_path):
    text = shown(tmp_path, memory("early", "2026-05-03T23:30:00.120000+00:00"), memory("late", "2026-05-05T10:00:00Z"),
                 memory("pg", "2026-05-06 16:30:00+00"), memory("day", "2026-05-09"), memory("none", "时间未标注"),
                 memory("two", "2026-05-10T17:00:00+00:00、2026-05-12T01:00:00+00:00"))
    for claim, day in (("early", "2026-05-04"), ("late", "2026-05-05"), ("pg", "2026-05-07"), ("day", "2026-05-09"),
                       ("none", "时间未标注"), ("two", "2026-05-11、2026-05-12")):
        assert f"claim={claim}｜时间={day}]" in text


def test_memories_of_one_day_get_the_hour_and_nothing_else_moves(tmp_path):
    rows = [memory("new", "2026-05-04T09:40:00+00:00"), memory("old", "2026-05-04T02:05:00+00:00"),
            memory("day-only", "2026-05-03T16:00:00+00:00"), memory("utc-day", "2026-05-04T00:00:00+00:00"),
            memory("other", "2026-05-08T03:00:00+00:00")]
    text = shown(tmp_path, *rows)
    assert "claim=new｜时间=2026-05-04 17:40]" in text and "claim=old｜时间=2026-05-04 10:05]" in text
    for claim, day in (("day-only", "2026-05-04"), ("utc-day", "2026-05-04"), ("other", "2026-05-08")):
        assert f"claim={claim}｜时间={day}]" in text
    order = [row.split("claim=")[1].split("｜")[0] for row in rows]
    assert [part.split("｜")[0] for part in text.split("claim=")[1:]] == order


def test_the_hour_is_left_out_when_it_does_not_fit(tmp_path):
    rows = memory("a", "2026-05-04T02:00:00+00:00"), memory("b", "2026-05-04T03:00:00+00:00")
    assert " 10:00]" in shown(tmp_path, *rows, room=12)
    for room in (11, 0, -5):
        assert "claim=a｜时间=2026-05-04]" in shown(tmp_path, *rows, room=room)


def test_every_place_that_shows_a_day_shows_the_owners_day(monkeypatch):
    from lib import ep_time, recall_delivery
    monkeypatch.delenv("EVOLVING_PROFILE_TZ", raising=False)
    early = "2030-05-01T23:30:00+00:00"  # 07:30 on the second in Shanghai
    assert ep_time.day_of(early) == "2030-05-02" and ep_time.day_of("2030-05-01") == "2030-05-01" and ep_time.day_of("soon") == ""
    row = recall_delivery.lean_row({"mentioned_at": early, "occurred_start": "2030-05-02T00:00:00+00:00", "occurred_end": "2030-05-01T09:00:00+00:00"})
    assert "occurred_start" not in row and "occurred_end" in row
    from lib import host_projection
    rows = [{"id": "m1", "text": "会议改期", "mentioned_at": early, "confidence": "high"}]
    host_projection._slim_annotate_rows(rows)
    assert rows[0]["mentioned_at"] == "2030-05-02"
