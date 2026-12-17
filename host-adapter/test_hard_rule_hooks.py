"""C4：硬规则盘点与告警版检查。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import hard_rule_hooks as hr


def test_inventory_splits_hookable_and_judgement():
    text = "每次调用带上本轮 check_id，必须带。\n询问偏好必须调用 user_preference；不能用 user_recall 替代。\n不同会话的候选不能拼成一个现行结论。\n普通句子。"
    rows = hr.inventory(text)
    assert [r["class"] for r in rows] == ["hookable", "hookable", "judgement"]
    assert rows[0]["candidate_check"] == "ep_call_has_check_id"


def test_check_ep_call_warns_only():
    assert hr.check_ep_call("user_recall", {}) and hr.check_ep_call("user_recall", {"check_id": "x"})
    assert hr.check_ep_call("user_recall", {"check_id": "a" * 32}) == []
    assert hr.check_ep_call("kb_search", {}) == []
    assert hr.check_ep_call(None, None) == []


def test_real_instruction_has_hookable_rules():
    from lib.instruction_entry import _guidance_instruction_block
    rows = hr.inventory(_guidance_instruction_block("user-prompt-submit"))
    assert any(r["class"] == "hookable" for r in rows) and any(r["class"] == "judgement" for r in rows)
