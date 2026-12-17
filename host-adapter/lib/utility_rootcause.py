"""K3 根因分流：出问题的轮次先分"记忆的错 / 推理或工具的错 / 用户改主意 / 未定"。

只有"记忆的错"扣记忆分；拿不准一律归"未定"、不计分。确定性线索先行，不调模型。
与知识库侧 kb_note 四分法的对应：记忆的错→rule_wrong（规则有错）；
记忆里有正确事实但没照做→not_followed（规则对但没照做，归推理）；用户改主意/工具错→not_rule。
"""
from __future__ import annotations

import re

MEMORY, REASONING_OR_TOOL, USER_CHANGED_MIND, UNDETERMINED = "memory", "reasoning_or_tool", "user_changed_mind", "undetermined"
TOOL_ERROR_CLASSES = {"timeout", "permission", "network", "not_found", "env", "tool", "rate_limit", "io"}
CODING_FAIL_TYPES = {"test_failed", "build_failed", "lint_failed", "silent_failure"}
CHANGED_MIND_RE = re.compile(r"(改主意|算了|换成|改成|还是(用|按|选)|其实(我)?想|先不|不用了|新的要求|需求变了|changed my mind|"
                             r"\binstead\b|actually,? let'?s|never ?mind)", re.I)
_STOP = {"我们", "可以", "这个", "那个", "一个", "没有", "不是", "就是", "需要", "已经", "如果", "因为", "所以", "用户", "时候", "the", "and", "for", "that", "with"}
_CJK = re.compile(r"[一-鿿]+")
_WORD = re.compile(r"[A-Za-z0-9_\-\.]{3,}")
MIN_SHARED, MIN_RATIO = 3, 0.15


def tokens(text: str) -> set:
    text = str(text or "")
    out = set()
    for run in _CJK.findall(text):
        out.update(run[i:i + 2] for i in range(len(run) - 1))
    out.update(w.lower() for w in _WORD.findall(text))
    return {t for t in out if t not in _STOP}


def shared_count(a: str, b: str) -> int:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0
    n = len(ta & tb)
    return n if n >= MIN_SHARED and n / min(len(ta), len(tb)) >= MIN_RATIO else 0


def _result(cause: str, reasons: list, kb: str | None) -> dict:
    return {"cause": cause, "kb_root_cause": kb, "scored": cause == MEMORY, "reasons": reasons}


def classify(*, signal_types: list[str] | None = None, correction_text: str | None = None, answer_text: str | None = None,
             memory_texts: list[str] | None = None, tool_error_class: str | None = None) -> dict:
    """返回 {cause, kb_root_cause, scored, reasons}。scored 仅在 cause==memory 时为 True。"""
    types = set(signal_types or [])
    memories = [m for m in (memory_texts or []) if m]
    if not memories:
        return _result(UNDETERMINED, ["no_memory_text"], None)
    if tool_error_class and tool_error_class in TOOL_ERROR_CLASSES:
        return _result(REASONING_OR_TOOL, [f"tool_error:{tool_error_class}"], "not_rule")
    corr = str(correction_text or "")
    answer = str(answer_text or "")
    ans_mem = bool(answer) and any(shared_count(answer, m) for m in memories)
    corr_mem = bool(corr) and any(shared_count(corr, m) for m in memories)
    if corr and CHANGED_MIND_RE.search(corr) and not ans_mem:
        return _result(USER_CHANGED_MIND, ["changed_mind_cue"], "not_rule")
    if not answer:
        return _result(UNDETERMINED, ["no_answer_text"], None)
    if ans_mem and not corr_mem:
        return _result(MEMORY, ["answer_relied_on_memory", "correction_rejects_it"], "rule_wrong")
    if corr_mem and not ans_mem:
        return _result(REASONING_OR_TOOL, ["memory_had_the_fact_answer_ignored_it"], "not_followed")
    if types & CODING_FAIL_TYPES and not ans_mem:
        return _result(REASONING_OR_TOOL, ["coding_failure_without_memory_overlap"], "not_rule")
    return _result(UNDETERMINED, ["ambiguous_overlap" if (ans_mem and corr_mem) else "no_overlap"], None)


def gate_delta(delta: int, rootcause: dict | None, *, measured: bool) -> tuple[int, str]:
    """把一次配对差值（+1 帮了 / 0 / -1 帮倒忙）过一遍根因分流，返回 (记入记忆分的值, 说明)。

    measured=True 表示这个差值来自反事实重放（去掉记忆就变好），因果已直接测到：
    只有在明确判为"推理/工具/用户改主意"时才不扣，"未定"仍扣。
    measured=False（被动线索）：必须明确判为"记忆的错"才扣，未定不计分。
    正向差值不受分流影响。"""
    if delta >= 0:
        return delta, "positive_or_neutral"
    cause = (rootcause or {}).get("cause", UNDETERMINED)
    if cause in (REASONING_OR_TOOL, USER_CHANGED_MIND):
        return 0, f"not_memory:{cause}"
    if cause == MEMORY:
        return delta, "memory_fault"
    return (delta, "measured_counterfactual") if measured else (0, "undetermined_not_scored")
