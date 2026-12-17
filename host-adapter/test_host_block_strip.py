"""EP 7.0 注入块的共享剥离：Codex 的 content.py 与共享模块的行为（数据全为虚构）。"""
import pytest

from lib import content as codex_content
from lib import host_block_strip as hbs

PAIR = '<evolving_profile_memory_packet priority="reference_only">\n以下为虚构记忆。\n</evolving_profile_memory_packet>'
SELF = '<evolving_profile_navigation_map deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>'
BIND = '<ep_prompt_binding check_id="0123456789abcdef0123456789abcdef">use this id</ep_prompt_binding>'
NESTED = '<ep_knowledge_plane a="1">\n外层\n<ep_inner>内层</ep_inner>\n</ep_knowledge_plane>'
REMINDER = '<system-reminder>\n虚构的宿主提醒\n</system-reminder>'
USER = '请帮我把报告第三节改短一点。'

BLOCKS = {"pair": PAIR, "self": SELF, "bind": BIND, "nested": NESTED}


@pytest.mark.parametrize("name", sorted(BLOCKS))
@pytest.mark.parametrize("layout", ["lead", "middle", "tail", "between", "only_blocks_then_user"])
def test_blocks_removed_in_any_position_user_text_exact(name, layout):
    block = BLOCKS[name]
    text = {
        "lead": f"{block}\n{USER}",
        "middle": f"第一段原话\n{block}\n{USER}",
        "tail": f"{USER}\n{block}",
        "between": f"{PAIR}\n{USER}\n{block}\n{SELF}",
        "only_blocks_then_user": f"{block}\n{block}\n{USER}",
    }[layout]
    # 本会话此前真实送达过这些块（它们在前一条用户消息的开头）：中段、结尾的块才对得上，才会被剥
    prior = [{"role": "user", "content": f"{b}\n前一轮的话"} for b in (PAIR, SELF, BIND, NESTED)]
    with codex_content.delivery_scope(prior):
        out = codex_content.strip_memory_tags(text)
    assert "<ep_" not in out and "<evolving_profile" not in out
    assert USER in out
    if layout == "middle":
        assert "第一段原话" in out


@pytest.mark.parametrize("name", sorted(BLOCKS))
def test_undelivered_middle_and_tail_blocks_are_the_users_pasted_sample_and_stay(name):
    block = BLOCKS[name]
    text = f"看这段注入为什么不对：\n{block}\n{USER}"
    assert codex_content.strip_memory_tags(text) == text          # 拿不到送达记录：保守默认保留
    with codex_content.delivery_scope([{"role": "user", "content": "没有注入的前一轮"}]):
        assert codex_content.strip_memory_tags(text) == text      # 有记录但对不上：保留
    assert codex_content.strip_memory_tags(f"{block}\n{USER}") == USER   # 开头的块总是剥


def test_old_legacy_regex_no_longer_ignores_fences_or_line_start():
    pasted = '<evolving_profile_memories>\n别人的虚构候选\n</evolving_profile_memories>'
    text = f"看这段：\n```xml\n{pasted}\n```\n再看行内 {pasted} 这样"
    assert codex_content.strip_memory_tags(text) == text


def test_retention_transcript_derives_delivery_from_the_transcript_itself():
    msgs = [{"role": "user", "content": f"{BIND}\n问题一"}, {"role": "assistant", "content": "好"},
            {"role": "user", "content": f"问题二\n{BIND}"}]
    text, _ = codex_content.prepare_retention_transcript(msgs, retain_full_window=True)
    assert "<ep_" not in text and "问题二" in text
    pasted = '<ep_prompt_binding check_id="ffffffffffffffffffffffffffffffff">别的会话</ep_prompt_binding>'
    msgs[2]["content"] = f"问题二\n{pasted}"
    text, _ = codex_content.prepare_retention_transcript(msgs, retain_full_window=True)
    assert pasted in text


def test_self_closing_marker_does_not_shield_following_pair():
    # 旧正则只认成对块：自闭合标记在前时，后面的成对块会漏
    out = codex_content.strip_memory_tags(f"{SELF}\n{PAIR}\n{USER}")
    assert out == USER


def test_only_injection_gives_empty_and_no_warning():
    assert codex_content.strip_memory_tags(f"{SELF}\n{PAIR}").strip() == ""
    assert hbs.drain_warnings() == []


def test_inline_mention_is_untouched():
    text = f"请解释 <ep_prompt_binding> 这个标签是干什么的，以及 `<evolving_profile_memory_route>`。{USER}"
    assert codex_content.strip_memory_tags(text) == text


def test_fenced_quote_of_a_block_is_user_text():
    text = f"我贴一段样例：\n```xml\n{BIND}\n```\n{USER}"
    out = codex_content.strip_memory_tags(text)
    assert BIND in out and USER in out
    # 关掉保护时退回桌面端的行为（围栏内也剥）
    record = hbs.Delivered()
    record.observe_block(BIND)
    assert BIND not in hbs.strip_ep_blocks(text, protect_fences=False, delivered=record)


def test_real_block_after_a_closed_fence_is_still_removed():
    text = f"```\n示例\n```\n{BIND}\n{USER}"
    with codex_content.delivery_scope([{"role": "user", "content": f"{BIND}\n前一轮"}]):
        out = codex_content.strip_memory_tags(text)
    assert BIND not in out and USER in out and "示例" in out


def test_legacy_tags_still_removed():
    # 旧标签也走同一条规则：开头的剥；行首的中段、结尾块要对得上送达记录
    lead = "<relevant_memories>旧块</relevant_memories>"
    tail = "<evolving_profile_memories>x</evolving_profile_memories>"
    assert codex_content.strip_memory_tags(f"{lead}\n{USER}").strip() == USER
    with codex_content.delivery_scope([{"role": "user", "content": f"{tail}\n前一轮"}]):
        assert codex_content.strip_memory_tags(f"{lead}\n{USER}\n{tail}").strip() == USER


def test_leading_and_midmessage_system_reminder_removed_by_envelope_strip():
    text = f"{REMINDER}\n{USER}\n{REMINDER}\n补充一句"
    with codex_content.delivery_scope([{"role": "user", "content": f"{REMINDER}\n前一轮"}]):
        out = codex_content.strip_claude_host_envelopes(text).strip()
    assert "system-reminder" not in out and USER in out and "补充一句" in out


def test_extract_user_request_keeps_user_words_around_injection():
    text = f"{BIND}\n{SELF}\n{USER}\n{PAIR}"
    with codex_content.delivery_scope([{"role": "user", "content": f"{PAIR}\n前一轮"}]):
        assert codex_content.extract_user_request(text) == USER
    assert codex_content.extract_user_request(text) == f"{USER}\n{PAIR}"   # 没有记录：结尾的块保留


def test_blocks_in_transcript_formatters_never_reach_user_message_text():
    msgs = [{"role": "user", "content": f"{BIND}\n{USER}\n{PAIR}"}, {"role": "user", "content": f"{PAIR}\n上一条"}]
    msgs = msgs[:1] + [{"role": "user", "content": msgs[1]["content"]}]
    with codex_content.delivery_scope(msgs):
        text, count = codex_content._prepare_text_transcript(msgs[:1], {"user"})
    assert count == 1 and USER in text and "<ep_" not in text and "evolving_profile" not in text
    with codex_content.delivery_scope(msgs):
        blocks = codex_content._strip_memory_tags_from_blocks(msgs[0]["content"], strip_ambient=True)
    assert blocks == [{"type": "text", "text": USER}]


def test_invariant_warns_when_user_text_would_vanish():
    hbs.drain_warnings()
    assert hbs.note_drop("t", "原话 + 块", "", "原话") is True
    events = hbs.drain_warnings()
    assert len(events) == 1 and events[0]["event"] == hbs.DROP_WARNING_EVENT
    assert "原话" not in str(events[0])  # 只含长度
    assert hbs.note_drop("t", "块", "", "") is False
    assert hbs.note_drop("t", "原话", "原话", "原话") is False
    assert hbs.drain_warnings() == []


def test_content_guard_flags_a_future_regression(monkeypatch):
    hbs.drain_warnings()
    monkeypatch.setattr(codex_content, "strip_memory_tags", lambda value, **kw: "")  # 模拟剥离逻辑出错整条吞掉
    text, count = codex_content._prepare_text_transcript([{"role": "user", "content": USER}], {"user"})
    assert text is None
    assert [e["event"] for e in hbs.drain_warnings()] == [hbs.DROP_WARNING_EVENT]


def test_plain_text_is_byte_identical():
    plain = "  普通文本，没有任何标签。\n  保留首尾空白  "
    assert codex_content.strip_memory_tags(plain) == plain


def test_task_metadata_tags_keep_their_own_validation():
    # checkpoint / midtask_journal 有专门的结构校验：未知字段、含有意义文字的块是用户内容，通用剥离不碰
    text = '<evolving_profile_checkpoint>{"request":"Do not deploy."}</evolving_profile_checkpoint>'
    assert codex_content.strip_memory_tags(text) == text
    assert hbs.strip_ep_blocks(text) == ""  # 共享模块本身不带这个例外，由调用方声明
