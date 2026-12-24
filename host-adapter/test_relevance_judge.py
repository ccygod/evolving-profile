"""The cross-encoder has the last word on relevance; hard refusals keep theirs. All fixtures are invented."""
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import relevance_judge as rj  # noqa: E402
from lib.relevance import admission_decision  # noqa: E402

PROMPT = "给星河学院老师做培训这件事，要不要在发言里提一下我们以前讲过哪些课"


@pytest.fixture(autouse=True)
def fresh():
    rj._RECENT.clear()


def row(id, decision="qualified", type="world", text=None):
    return {"id": id, "type": type, "text": text or f"记忆{id}", "metadata": {"_ccy_admission": {"decision": decision, "reason": "规则"}}}


def run(admitted, rejected, scores, *, prompt=PROMPT, shape="point", blocked=(), needs=None, calls=None):
    def score(query, texts):
        if calls is not None:
            calls.append(len(texts))
        return None if scores is None else [scores.get(t[2:], 0.0) for t in texts]
    return rj.judge(prompt, admitted, rejected, shape=shape, score=score, needs=lambda r: None if r["id"] in blocked else (needs or {}).get(r["id"], rj.MIN_SCORE))


def ids(rows):
    return [r["id"] for r in rows]


def test_a_refused_observation_that_answers_goes_first_and_noise_leaves():
    kept, out, receipt = run([row("noise"), row("ok")], [row("obs", "rejected", "observation"), row("far", "rejected")],
                             {"obs": 0.9, "ok": 0.4, "noise": 0.01, "far": 0.05})
    assert ids(kept) == ["obs", "ok"] and set(ids(out)) == {"far", "noise"}
    assert kept[0]["metadata"]["_ccy_admission"]["decision"] == rj.DECISION and rj.is_judged(kept[1])
    assert next(r for r in out if r["id"] == "noise")["metadata"]["_ccy_admission"]["decision"] == rj.BELOW
    assert receipt == {"status": "judged", "candidates": 4, "kept": 2, "promoted": 1, "dropped": 1}


def test_hard_refusals_and_dedicated_rules_are_not_reopened():
    special = [row("policy", type="direct_policy"), row("identity", "qualified_identity_correction")]
    refused = [row("conflict", "rejected_current_conflict"), row("echo", "rejected_question_echo"), row("scope", "rejected")]
    kept, out, _ = run(special + [row("ok")], refused, {"ok": 0.5, "conflict": 1, "echo": 1, "scope": 1}, blocked={"scope"})
    assert ids(kept) == ["policy", "identity", "ok"] and ids(out) == ["conflict", "echo", "scope"]


def test_promotions_are_capped_and_rule_rows_over_the_line_stay():
    many = [row(f"r{n}", "rejected") for n in range(20)]
    scores = {f"r{n}": 0.9 for n in range(20)} | {"mine": 0.2}
    assert len(run([row("mine")], many, scores)[0]) == rj.MAX_ITEMS + 1
    assert len(run([row("mine")], many, scores, shape="inventory")[0]) == rj.MAX_ITEMS_BROAD + 1


def test_without_scores_or_for_a_short_prompt_the_rules_stand():
    admitted, rejected = [row("a")], [row("b", "rejected")]
    for kwargs, status in (({"scores": None}, "no_scores"), ({"scores": {"b": 1}, "prompt": "怎么又停了，全部继续！！！"}, "short_prompt")):
        kept, out, receipt = run(admitted, rejected, **kwargs)
        assert (kept, out) == (admitted, rejected) and receipt["status"] == status


def test_a_pair_is_scored_once_and_copies_are_not_promoted():
    calls = []
    for _ in range(2):
        kept, _, _ = run([row("a", text="记忆同")], [row("b", "rejected", text="记忆同")], {"同": 0.8}, calls=calls)
    assert ids(kept) == ["a"] and calls == [1]


def test_the_question_is_the_users_own_words():
    text = '<pasted_content id="1">很长的日志</pasted_content> "/Users/someone/方案.docx" 看看这份方案的预算写得对不对 https://example.org/x'
    assert rj.question(text) == "看看这份方案的预算写得对不对"
    assert "很长的日志" in rj.question('<pasted_content id="1">很长的日志</pasted_content>')


def test_a_copy_of_the_prompt_is_dropped():
    kept, out, _ = rj.judge(PROMPT, [row("copy", text=PROMPT[:30])], [], shape="point", needs=lambda r: rj.MIN_SCORE,
                            score=lambda q, texts: [0.9] * len(texts))
    assert kept == [] and ids(out) == ["copy"]


def test_only_related_files_are_offered():
    score = lambda q, texts: [0.9 if "大纲" in t else 0.0 for t in texts]  # noqa: E731
    files = ["培训大纲.md", "无关脚本.py"]
    assert rj.related_files(PROMPT, files, str, score) == ["培训大纲.md"]
    assert rj.related_files(PROMPT, files, str, lambda q, t: None) == files
    assert rj.related_files("继续", files, str, score) == files


def test_no_question_is_asked_when_the_recall_is_out_of_time():
    assert rj.ask_api("http://127.0.0.1:1", "q", ["t"], timeout=0.2) is None


def test_a_short_prompt_that_names_something_is_judged():
    for prompt in ("继续看整个EP系统还有没有建议优化的方向", "里面一截图就被锁定了，有什么办法", "input数据文件夹在哪"):
        assert ids(run([], [row("b", "rejected")], {"b": 0.9}, prompt=prompt)[0]) == ["b"], prompt
    for prompt in ("全都按你建议的赶紧开工", "问题解决了，干得漂亮", "你说的我看不懂，通俗点并举个例子", "先暂停，后面我说继续再继续"):
        assert not rj.worth_judging(prompt), prompt


def test_a_topic_guess_may_be_overruled_and_a_scope_boundary_may_not():
    guess = admission_decision("继续看整个EP系统还有没有优化方向，不用Web端", {"id": "m", "type": "world", "text": "整个EP系统有哪些可以优化的地方，架构层面给出更好的建议"})
    assert guess["hard_block"] and not guess["scope_block"]
    log = admission_decision("EP系统还有没有优化方向", {"id": "candidate:1", "type": "world", "text": "Traceback (most recent call last) EP系统"})
    assert log["hard_block"] and log["scope_block"]


def test_a_memory_that_does_not_mention_the_named_file_needs_a_high_score():
    asked = "跑一下 ep-health-watch.py 和 quiet-failures.jsonl，看 EP 系统文件有没有问题"
    other = admission_decision(asked, {"id": "m", "type": "world", "text": "EP有问题的话你直接修复，不要问我"})
    assert other["decision"] == "rejected_artifact_scope_mismatch" and rj.bar(other) == rj.OTHER_FILE_SCORE
    refused = [row("good", "rejected_artifact_scope_mismatch"), row("weak", "rejected_artifact_scope_mismatch")]
    needs = {"good": rj.OTHER_FILE_SCORE, "weak": rj.OTHER_FILE_SCORE}
    kept, out, _ = run([], refused, {"good": 0.8, "weak": 0.3}, prompt=asked, needs=needs)
    assert ids(kept) == ["good"] and ids(out) == ["weak"]
    log = admission_decision(asked, {"id": "candidate:1", "type": "world", "text": "Traceback (most recent call last) EP系统"})
    assert rj.bar(log) is None


QUOTE_PROMPT = "你找一下我说的针对AI最重要的是提问的能力，会提问那个，给我找出来我的原话"


def test_a_request_for_exact_words_may_reach_a_remark_worded_differently():
    text = "主要让学生要学的就是锻炼出你提问题的能力，你有问题了，你才能得到答案。"
    refused = admission_decision(QUOTE_PROMPT, {"id": "q", "text": text, "type": "world"}, deep=True)
    assert refused["decision"] in rj.GUESS_BLOCKS and rj.bar(refused) == rj.GUESS_SCORE
    row = {"id": "q", "text": text, "type": "world", "metadata": {"_ccy_admission": refused}}
    for value, expected in ((0.8, 1), (0.2, 0)):
        rj._RECENT.clear()
        kept, _, _ = rj.judge(QUOTE_PROMPT, [], [row], shape="audit", score=lambda q, t: [value] * len(t),
                              needs=lambda item: rj.bar(admission_decision(QUOTE_PROMPT, item, deep=True)))
        assert len(kept) == expected


def test_a_scope_boundary_still_holds_when_exact_words_are_asked_for():
    prompt = "我之前说过 AgentMemory 的原话是什么"
    wrapped = admission_decision(prompt, {"id": "candidate:1", "text": "User: 你好\nAssistant: 在", "type": "world"}, deep=True)
    assert wrapped["decision"].startswith("rejected")


def test_filling_in_annexes_is_not_a_search_for_tender_rules():
    asked = "附件1-9那个文件夹是要填写的材料和填写说明，你自己看着办哪些需要填，筛选出要填的文件"
    row_ = {"id": "a", "type": "world", "text": "把需要填的都填好放在一个文件夹里，名字和目录结构按原来的，不需要填的就不用放。"}
    refused = admission_decision(asked, row_, deep=True)
    assert refused["decision"] in rj.GUESS_BLOCKS and rj.bar(refused) == rj.GUESS_SCORE


def test_dedicated_refusals_that_are_not_guesses_stay():
    for code in ("rejected_question_echo", "rejected_identity_relation", "rejected_current_operation_scope_mismatch"):
        kept, out, _ = run([], [row("x", code)], {"x": 0.99})
        assert not kept and ids(out) == ["x"]
