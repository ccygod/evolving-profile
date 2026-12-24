"""Which prompts may go without a search. All fixtures are invented."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "controller")]
import controller  # noqa: E402
from lib import search_skip as ss  # noqa: E402
from lib.context_coordination import build_contextual_intent_envelope  # noqa: E402

POLICY = {}


@pytest.mark.parametrize("prompt", [
    "你好", "谢谢！", "17乘以23等于多少？", "(12+30)*2", "？", "把“上次做错了”翻译成英文。", "把这句话翻译成英文：进度已同步。",
    "请把这段代码改成 TypeScript：function add(a,b){return a+b}", "只根据下面材料回答：甲方为星河学院。",
    "按表格回答，不要使用文件以外的知识",
])
def test_nothing_to_look_up(prompt):
    assert ss.self_contained(prompt) and not ss.search_anyway(prompt)


@pytest.mark.parametrize("prompt", ["继续", "全部按推荐执行", "接着做"])
def test_a_bare_go_ahead_names_nothing_to_search_for(prompt):
    assert not ss.search_anyway(prompt)


@pytest.mark.parametrize("prompt", [
    "最后一页的网址改成星河学院的官网", "解释一下我们那套排课系统是怎么分教室的", "润色论文草稿：/tmp/草稿.docx，术语按我们定过的来",
    "懂我意思吗？现在改成：客户自己操作这两个演示，每一步都有引导", "给星河学院的李老师写一段微信，介绍我们公司的业务",
])
def test_a_prompt_that_names_something_is_searched(prompt):
    assert ss.search_anyway(prompt)


def plan(prompt, messages=(), client="codex-hook"):
    envelope = build_contextual_intent_envelope(prompt, list(messages), {})
    return controller.build_plan(prompt, "codex", POLICY, {}, client=client, runtime_context={
        "contextual_intent": envelope, "full_prompt": envelope["full_prompt"] or prompt, "raw_user_prompt": prompt})


BEFORE = [{"role": "user", "content": "帮我改星河学院的机房采购方案"}, {"role": "assistant", "content": "已经改好第二章。"}]


def test_a_follow_up_with_a_subject_searches_and_a_bare_one_does_not():
    found = plan("继续，把预算表里交换机的价格补上", BEFORE)
    assert found["memory_action"] == "focused_recall" and found["queries"]
    assert found["working_set"]["decision"] == "search_and_let_judge_decide"
    assert plan("继续", BEFORE)["memory_action"] in ("guidance_only", "noop_long_term")
    assert plan("进度怎么样了", BEFORE)["memory_action"] == "noop_long_term"
    assert not ss.search_anyway("不要查历史，继续把交换机的价格补上")


@pytest.mark.parametrize("env", [{"EVOLVING_PROFILE_SEARCH_SKIP": "guess"}, {"EVOLVING_PROFILE_RELEVANCE_JUDGE": "off"}])
def test_switched_off_or_without_a_judge_the_older_rules_stand(monkeypatch, env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert not plan("继续，把预算表里交换机的价格补上", BEFORE)["queries"]


def test_tools_an_agent_calls_keep_their_plan():
    assert not plan("继续，把预算表里交换机的价格补上", BEFORE, client="mcp")["queries"]
