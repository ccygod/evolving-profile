"""K2 判定器与 K3 根因分流（假裁判、虚构文本）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_judge as J  # noqa: E402
from lib import utility_rootcause as RC  # noqa: E402


def j(reason="r", a=5, b=5, order="normal"):
    if order == "late":
        return json.dumps({"score_a": a, "score_b": b, "reason": reason})
    return json.dumps({"reason": reason, "score_a": a, "score_b": b})


def test_deterministic_pass_rules():
    assert J.deterministic_pass({"tests_passed": True}) is True
    assert J.deterministic_pass({"tests_passed": True, "reverted": True}) is False
    assert J.deterministic_pass({"tests_passed": False}) is False
    assert J.deterministic_pass({}) is None
    wo, w = J.coding_outcome_inputs([{"arm": "with_memory", "tests_passed": True}, {"arm": "without_memory", "tests_passed": False}])
    assert w == [True] and wo == [False]


def test_parse_requires_reason_first_and_nonempty():
    assert J.parse_judgement(j())["score_a"] == 5
    assert J.parse_judgement(j(order="late")) is None
    assert J.parse_judgement(j(reason="")) is None
    assert J.parse_judgement(j(a=11)) is None
    assert J.parse_judgement("没有 json") is None


def test_judge_must_be_a_different_family():
    with pytest.raises(J.JudgeError):
        J.BlindJudge(lambda p: j(), judge_model="claude-a", exec_model="sonnet-b")
    with pytest.raises(J.JudgeError):
        J.BlindJudge(lambda p: j(), judge_model="mystery-1", exec_model="gpt-5")  # 认不出家族也拒绝
    J.BlindJudge(lambda p: j(), judge_model="gemini-x", exec_model="claude-a")


def make_judge(fn):
    return J.BlindJudge(fn, judge_model="gemini-x", exec_model="claude-a")


def test_position_swap_consistent_win_and_prompt_is_blind():
    seen = []

    def fn(prompt):
        seen.append(prompt)
        # 更好的回答含"好"字：谁在 A 位就给谁高分
        a_part = prompt.split("【回答 A】")[1].split("【回答 B】")[0]
        return j(a=8, b=3) if "好" in a_part else j(a=3, b=8)

    out = make_judge(fn).judge("问题", "好回答", "差回答")
    assert out["verdict"] == "with" and out["consistent"] is True and len(out["rounds"]) == 2
    assert all("记忆" not in p.replace("记忆的错", "") for p in seen)  # 裁判看不到带没带记忆
    assert make_judge(fn).judge("问题", "差回答", "好回答")["verdict"] == "without"


def test_position_bias_is_called_a_tie():
    out = make_judge(lambda p: j(a=9, b=2)).judge("q", "x", "y")  # 永远偏 A
    assert out["verdict"] == "tie" and out["consistent"] is False


def test_invalid_round_voids_the_verdict():
    calls = iter([j(), "坏输出"])
    out = make_judge(lambda p: next(calls)).judge("q", "x", "y")
    assert out["verdict"] is None


def test_dialog_outcome_majority():
    assert J.dialog_outcome(["with", "with", "tie"])["outcome"] == "mem_helps"
    assert J.dialog_outcome(["without"])["outcome"] == "mem_hurts" and J.dialog_outcome(["without"])["stable"]
    assert J.dialog_outcome(["with", "without"])["outcome"] == "inconclusive"
    assert J.dialog_outcome([None])["outcome"] == "inconclusive"


# ---- K3
MEM = ["用户的项目数据库使用 Postgres 十五版本，部署在内网服务器"]


def test_memory_fault_when_answer_relied_on_memory_and_user_rejects():
    r = RC.classify(answer_text="项目数据库使用 Postgres 十五版本，部署在内网服务器上", correction_text="不对，现在换了别的方案",
                    memory_texts=MEM)
    assert r["cause"] == RC.MEMORY and r["scored"] and r["kb_root_cause"] == "rule_wrong"


def test_memory_right_but_reasoning_wrong_is_not_scored():
    r = RC.classify(answer_text="建议改用其他存储方案", correction_text="项目数据库使用 Postgres 十五版本，部署在内网服务器，别乱改",
                    memory_texts=MEM)
    assert r["cause"] == RC.REASONING_OR_TOOL and not r["scored"] and r["kb_root_cause"] == "not_followed"
    assert RC.gate_delta(-1, r, measured=False)[0] == 0
    assert RC.gate_delta(-1, r, measured=True)[0] == 0


def test_tool_error_and_changed_mind_not_scored():
    assert RC.classify(memory_texts=MEM, tool_error_class="timeout")["cause"] == RC.REASONING_OR_TOOL
    r = RC.classify(answer_text="用 Postgres 十五版本部署在内网服务器", correction_text="算了，改成用 SQLite 吧", memory_texts=MEM)
    assert r["cause"] == RC.USER_CHANGED_MIND or r["cause"] == RC.MEMORY  # 答案借用了记忆时优先看记忆线索
    r2 = RC.classify(answer_text="好的，这是方案一", correction_text="算了，改成用 SQLite 吧", memory_texts=MEM)
    assert r2["cause"] == RC.USER_CHANGED_MIND and not r2["scored"]


def test_uncertain_is_undetermined_and_unscored_for_passive_clues():
    r = RC.classify(answer_text="随便一句无关的话", correction_text="再想想", memory_texts=MEM)
    assert r["cause"] == RC.UNDETERMINED and not r["scored"]
    assert RC.gate_delta(-1, r, measured=False) == (0, "undetermined_not_scored")
    assert RC.gate_delta(-1, r, measured=True)[0] == -1  # 反事实已测到的负向，未定仍记
    assert RC.gate_delta(-1, {"cause": RC.MEMORY}, measured=False)[0] == -1
    assert RC.gate_delta(1, r, measured=False)[0] == 1
    assert RC.classify(memory_texts=[], answer_text="x")["cause"] == RC.UNDETERMINED


def test_background_is_rendered_without_saying_which_side_used_it_and_reaches_the_judge_prompt():
    seen = []

    def fn(prompt):
        seen.append(prompt)
        return json.dumps({"reason": "按有用程度", "score_a": 6, "score_b": 6})

    bg = J.render_background(["虚构背景一", "", "虚构背景二"])
    assert "虚构背景一" in bg and "虚构背景二" in bg and "带记忆" not in bg and "不带记忆" not in bg
    make_judge(fn).judge("问题", "甲", "乙", bg)
    assert all("虚构背景一" in p for p in seen) and len(seen) == 2
    assert J.render_background([]) == "" and J.render_background(None) == ""
