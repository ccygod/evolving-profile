import pytest

from lib import ask_outcome as ao
from lib import memory_background as mb
from lib.memory_packet import build_memory_packet
from lib.speech_act import OUTCOME_DECISION


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv(ao.ENV_KEY, "on")


ASK = "你检查一下系统，看看有什么应该优化的地方"
ANSWER = "**检查做完了：五个方向都查过，主要问题已修好。** 没有推送。\n\n| 项 | 结果 |\n|---|---|\n"


def _item(i="m1", text=ASK, sessions="s1", **meta):
    return {"id": i, "type": "world", "text": text,
            "metadata": {"source_role": "user", "source_quote": text, "session_ids": sessions,
                         "_ccy_admission": {"judge_score": 0.8}, **meta}}


def _fetch(answer=ANSWER):
    return lambda keys: [{"session_id": s, "words": w, "answer": answer} for w, group in keys for s in group]


def test_an_old_request_gets_the_opening_of_its_answer():
    out, receipt = ao.attach([_item()], fetch=_fetch())
    assert out[0]["metadata"][ao.FIELD] == "检查做完了：五个方向都查过，主要问题已修好。没有推送。"
    assert out[0]["text"] == ASK and receipt["attached_ids"] == ["m1"]


@pytest.mark.parametrize("item", [
    _item(source_role="assistant"), _item(speech_act="standing_rule"), _item(text="接着做"), _item(text="可以，按你推荐的开工，中间不要问我，我要最后结果"),
    _item(text="/Users/me/Projects/plan/draft/notes"), _item(sessions=""),
    {"id": "x", "text": ASK}, _item(sessions="now"),
    _item(_ccy_admission={"judge_score": 0.2}), _item(_ccy_admission={})])
def test_what_gets_no_answer(item, monkeypatch):
    if item.get("metadata", {}).get("speech_act"):
        item["metadata"]["speech_act"] = ao.STANDING
    items = [item]
    out, receipt = ao.attach(items, session_id="now", fetch=_fetch())
    assert out is items and receipt["asked"] == 0


def test_a_request_that_already_has_its_outcome_is_skipped():
    have = {"id": "o", "text": "done", "metadata": {"_ccy_admission": {"decision": OUTCOME_DECISION, "request_id": "m1"}}}
    assert ao.attach([_item(), have], fetch=_fetch())[1]["attached_ids"] == []


def test_the_answer_must_come_from_the_same_session():
    other = lambda keys: [{"session_id": "s9", "words": keys[0][0], "answer": ANSWER}]
    assert ao.attach([_item()], fetch=other)[1]["attached_ids"] == []


def test_at_most_four_and_a_failed_lookup_costs_nothing():
    items = [_item(f"m{i}") for i in range(7)]
    assert len(ao.attach(items, fetch=_fetch())[1]["attached_ids"]) == ao.MAX_ITEMS

    def broken(keys):
        raise RuntimeError("db down")
    out, receipt = ao.attach(items, fetch=broken)
    assert out is items and receipt["lookup_failed"] == "RuntimeError"


@pytest.mark.parametrize("answer", ["好的。", "Render to PDF to check the layout.", "明白了，我先看一下。",
                                    "调试室 4 行正在用新几何实跑，跑完我会逐张检查。这段时间我先等完成通知。", "```\ncode\n```", "", None])
def test_answers_that_open_with_no_result_are_left_out(answer):
    assert ao.gist(answer) == ""


def test_gist_drops_decoration_and_stays_short():
    text = ao.gist("`★ Insight ─────────`\n- 说明\n`─────────────`\n## 结论\n- 已改好[文件](/a/b.md)，共 4 处。改法如下：\n" + "很长的说明文字" * 60)
    assert text == "已改好文件，共 4 处。"
    assert len(ao.gist("已完成" + "很长" * 200)) <= ao.MAX_CHARS


def test_the_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv(ao.ENV_KEY, "off")
    items = [_item()]
    assert ao.attach(items, fetch=_fetch())[0] is items


def test_packet_shows_the_line_labelled_and_only_in_spare_room():
    items = [_item(_ep_outcome="已经修好并上线。"), _item("m2", "另一条记忆" * 20)]
    full = build_memory_packet(full_prompt="q", items=items)["rendered_context"]
    assert f"\n    {mb.OUTCOME_LABEL}：已经修好并上线。" in full
    plain = build_memory_packet(full_prompt="q", items=[_item(), items[1]])["rendered_context"]
    tight = build_memory_packet(full_prompt="q", items=items, max_rendered_chars=len(plain) + 5)
    assert tight["rendered_context"] == plain and not tight["deferred_claims"]


def test_in_a_long_list_two_outcomes_are_worth_the_last_memories():
    items = [_item(f"m{i}", f"第{i}次要求检查系统" + "并逐项说明" * 8, _ep_outcome=f"第{i}次的结果已经出来。") for i in range(10)]
    bare = [{**i, "metadata": {k: v for k, v in i["metadata"].items() if k != mb.OUTCOME_FIELD}} for i in items]
    room = len(build_memory_packet(full_prompt="q", items=bare)["rendered_context"])
    packet = build_memory_packet(full_prompt="q", items=items, max_rendered_chars=room)
    text = packet["rendered_context"]
    assert text.count(mb.OUTCOME_LABEL) == 2 and "第0次的结果" in text and "第1次的结果" in text
    lost = [c["claim_id"] for c in packet["deferred_claims"]]
    assert 1 <= len(lost) <= 2 and "m0" not in lost and "m1" not in lost and len(text) <= room
