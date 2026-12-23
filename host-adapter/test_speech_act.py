import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import speech_act as sa  # noqa: E402
from lib.speech_act_rules import ONE_SHOT, STANDING, classify  # noqa: E402

RETAIN_COPY = HERE.parent / "api/evolving_profile_api/engine/retain/speech_act_rules.py"


def test_the_rule_is_the_same_when_writing_and_when_reading():
    assert RETAIN_COPY.read_bytes() == (HERE / "lib/speech_act_rules.py").read_bytes()


@pytest.mark.parametrize("text", [
    "你再看看", "继续", "检查一下备份系统，看看有什么应该优化的地方", "完事儿了吗，还有问题吗", "为什么导出这么慢呢",
    "能不能把这些都整理好", "帮我写一个周报吧", "Source repetition (not new user testimony): 继续修复",
])
def test_one_off_requests(text):
    assert classify(text) == ONE_SHOT


@pytest.mark.parametrize("text", [
    "以后都用中文写提交说明", "从现在开始导出一律用 PDF", "备份目录一律不能动",
])
def test_lasting_instructions_get_their_own_label(text):
    assert classify(text) == STANDING


@pytest.mark.parametrize("text", [
    "不要自动重启服务", "你看看，按钮应该放在右上角", "4.4G？备份这么大吗？不需要备份系统，只备份数据就行", "就按第二个方案做吧",
    "为什么每次都要我提醒你", "报告写两页，标题要统一字体", "我平时用表格软件打开，你看哪个兼容性好", "认可设计，继续实施",
    "把库放到 https://example.com/a 你看看", "Assistant statement (not user-confirmed): 已经修好了", "导出已经完成", "",
    "用户希望继续优化导出流程 | When: 2026-01-01", "测试钥匙是 abcdefghijklmnopqrstuvwxyz123 你看看行不行",
])
def test_anything_that_may_be_worth_keeping_is_left_alone(text):
    assert classify(text) != ONE_SHOT


def test_the_extractors_paraphrase_can_only_protect():
    assert classify("你看看这个导出") == ONE_SHOT
    assert classify("你看看这个导出", "用户决定改用新的导出格式") is None


def row(ident, text, offset=None, role="user", kind="user_statement", session="s1", **extra):
    meta = {"source_role": role, "statement_kind": kind}
    if offset is not None:
        meta["source_record"] = {"session_id": session, "byte_offset": offset}
    return {"id": ident, "type": "world" if role == "user" else "experience", "text": text, "document_id": "d1", "metadata": meta, **extra}


def said(ident, text, offset, session="s1"):
    return row(ident, "Assistant statement (not user-confirmed): " + text, offset, "assistant", "assistant_statement", session)


ASKED = row("ask", "检查一下备份系统，看看有什么问题", 100)
FACT = row("fact", "备份放在外接硬盘上", 5)
QUERY = "备份系统现在还有问题吗"
TURNS = [
    ASKED,
    said("before", "备份系统检查完成，发现旧问题", 50),
    said("progress", "正在检查备份系统", 110),
    said("answer", "备份系统检查完成，发现两处问题，已修复", 120),
    said("elsewhere", "备份系统检查完成，发现别的问题", 130, session="s2"),
    row("next", "再看看导出", 200),
    said("later", "备份系统检查完成，发现新的问题", 210),
]


def ids(rows):
    return [r["id"] for r in rows]


def test_request_goes_last_and_brings_the_answer_from_its_own_turn():
    got, receipt = sa.arrange(QUERY, [ASKED, FACT], bank_id="b", fetch=lambda bank, docs: TURNS)
    assert ids(got) == ["fact", "answer", "ask"]
    assert receipt["one_shot_ids"] == ["ask"] and receipt["outcome_ids"] == ["answer"]
    assert [sa.delivery_rank(r) for r in got] == [None, 0, 2]
    assert got[1]["metadata"]["_ccy_admission"]["decision"].startswith("qualified_")
    assert "_ccy_admission" not in ASKED["metadata"]


def test_rejected_or_blocked_rows_are_not_brought_back():
    got, _ = sa.arrange(QUERY, [ASKED, FACT], bank_id="b", fetch=lambda b, d: TURNS, rejected=[{"id": "answer"}])
    assert ids(got) == ["fact", "ask"]
    got, _ = sa.arrange(QUERY, [ASKED, FACT], bank_id="b", fetch=lambda b, d: TURNS, blocked=lambda r: True)
    assert ids(got) == ["fact", "ask"]


def test_asking_for_ones_own_words_changes_nothing():
    for query in ("我当时怎么说备份的", "关于备份我之前问过什么", "把我的原话找出来", "what did I ask about backups"):
        items = [ASKED, FACT]
        got, receipt = sa.arrange(query, items, bank_id="b", fetch=lambda b, d: TURNS)
        assert got is items and receipt["skipped"] == "asks_own_words"


def test_switch_and_failed_lookup(monkeypatch):
    def broken(bank, docs):
        raise OSError("down")
    got, receipt = sa.arrange(QUERY, [ASKED, FACT], bank_id="b", fetch=broken)
    assert ids(got) == ["fact", "ask"] and receipt["lookup_failed"] == "OSError"
    monkeypatch.setenv(sa.ENV_MODE, "order")
    assert ids(sa.arrange(QUERY, [ASKED, FACT], bank_id="b", fetch=broken)[0]) == ["fact", "ask"]
    monkeypatch.setenv(sa.ENV_MODE, "off")
    assert ids(sa.arrange(QUERY, [ASKED, FACT], bank_id="b", fetch=broken)[0]) == ["ask", "fact"]


def test_old_rows_without_a_speaker_are_judged_only_when_first_hand():
    assert sa.speech_act({"type": "world", "text": "你看看这个导出", "metadata": {}}) == ONE_SHOT
    assert sa.speech_act({"type": "world", "text": "继续优化导出流程", "metadata": {}}) is None
    assert sa.speech_act({"type": "observation", "text": "你看看这个导出", "metadata": {}}) is None
    assert sa.speech_act({"type": "world", "text": "x", "metadata": {"speech_act": ONE_SHOT}}) == ONE_SHOT
