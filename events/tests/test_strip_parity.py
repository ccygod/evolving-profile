"""Claude 桌面端、Codex(content.py)、WorkBuddy 三处对同一组样例剥离结果一致（数据全为虚构）。

以后任何一处单独改标签识别，这里就会红。三处在已知的、有意保留的地方不同，样例刻意避开：
- 围栏代码块里的块：共享模块与 Codex/WorkBuddy 保留（用户原话），桌面端目前仍会剥（单独断言）。
- Codex 旧正则对 <evolving_profile_memories> 不要求行首；WorkBuddy 旧正则对行内 system-reminder 也剥。
"""
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "events"))
sys.path.insert(0, str(ROOT / "host-adapter"))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


desktop = _load("parity_desktop_rollout", ROOT / "claude-code" / "desktop_rollout.py")
from adapters import workbuddy  # noqa: E402
from lib import content as codex_content  # noqa: E402
from lib import host_block_strip as shared  # noqa: E402

PAIR = '<evolving_profile_memory_packet priority="reference_only">\n以下为虚构记忆。\n<full_prompt source="x">q</full_prompt>\n</evolving_profile_memory_packet>'
MEM = '<evolving_profile_memories>\n虚构候选\n</evolving_profile_memories>'
SELF = '<evolving_profile_navigation_map mode="m" deduped="与本会话此前送达的版本相同，仍然有效，不再重复"/>'
SELF2 = '<ep_knowledge_plane deduped="x" />'
BIND = '<ep_prompt_binding check_id="0123456789abcdef0123456789abcdef">use this id</ep_prompt_binding>'
NESTED = '<ep_knowledge_plane a="1">\n外层\n<ep_inner>内层</ep_inner>\n</ep_knowledge_plane>'
REMINDER = '<system-reminder>\n虚构的宿主提醒\n</system-reminder>'
REMINDER_ATTR = '<system-reminder source="x">另一条提醒</system-reminder>'
U = "请帮我把报告第三节改短一点。"

SAMPLES = {
    "plain": U,
    "lead_pair": f"{PAIR}\n{U}",
    "lead_self_then_pair": f"{SELF}\n{PAIR}\n{U}",
    "self_only_before_user": f"{SELF}\n{U}",
    "self_with_space_before_slash": f"{SELF2}\n{U}",
    "binding_lead": f"{BIND}\n{U}",
    "tail_pair": f"{U}\n{PAIR}",
    "middle_pair": f"第一段原话\n{PAIR}\n{U}",
    "nested": f"{NESTED}\n{U}",
    "mem_block": f"{MEM}\n{U}",
    "reminder_lead": f"{REMINDER}\n{U}",
    "reminder_attr_lead": f"{REMINDER_ATTR}{U}",
    "reminder_middle": f"{U}\n{REMINDER}\n补充一句",
    "mixed": f"{REMINDER}\n{SELF}\n{BIND}\n{U}\n{PAIR}\n{REMINDER_ATTR}\n{SELF2}",
    "inline_mention": f"请解释 <ep_prompt_binding> 这个标签，以及 `<evolving_profile_memory_route>`。{U}",
    "inline_mention_paired_ep": f"文字里写到 <ep_x>示例</ep_x> 只是举例。{U}",
    "only_injection": f"{SELF}\n{PAIR}\n{BIND}",
    "only_reminder": REMINDER,
    "user_between_blocks": f"{PAIR}\n{U}\n{SELF}\n补充",
}


def _desktop(text):
    return desktop._strip_host_blocks_anywhere(text)


def _codex(text):
    return codex_content.strip_claude_host_envelopes(codex_content.strip_memory_tags(text)).strip()


def _workbuddy(text):
    return workbuddy._extract_text(text, strip_reminders=True)


def _shared(text):
    return shared.strip_host_blocks(text)


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_three_hosts_agree(name):
    text = SAMPLES[name]
    # 只比字符，不比空行个数：WorkBuddy 沿用的 system-reminder 正则（行内也剥）会多留一个空行
    norm = lambda value: re.sub(r"\n{2,}", "\n", value)  # noqa: E731
    results = {"desktop": norm(_desktop(text)), "codex": norm(_codex(text)),
               "workbuddy": norm(_workbuddy(text)), "shared": norm(_shared(text))}
    assert len(set(results.values())) == 1, results


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_user_words_never_lost(name):
    text = SAMPLES[name]
    for out in (_desktop(text), _codex(text), _workbuddy(text)):
        for words in (U, "第一段原话", "补充一句", "补充"):
            if words in text:
                assert words in out, (name, words)
        if name.startswith("inline_mention"):
            assert out == text.strip()


def test_fenced_quote_is_kept_by_codex_and_workbuddy():
    text = f"贴一段样例：\n```xml\n{BIND}\n```\n{U}"
    assert BIND in _codex(text) and BIND in _workbuddy(text) and BIND in _shared(text)
    # 桌面端尚未采用围栏保护：这是已知差异，待 claude-code/ 的负责人改用共享模块后删掉本断言
    assert BIND not in _desktop(text)


def test_workbuddy_adapter_uses_the_shared_module():
    assert workbuddy._BLOCK_STRIP is not None
    assert workbuddy._BLOCK_STRIP.strip_ep_blocks(f"{SELF}\n{U}") == U


def test_workbuddy_parse_strips_ep_blocks_and_keeps_user_words(tmp_path):
    rows = [
        {"type": "message", "role": "user", "content": f"{SELF}\n{PAIR}\n<user_query>{U}</user_query>", "timestamp": 1700000000000},
        {"type": "message", "role": "user", "content": f"{BIND}\n{SELF}", "timestamp": 1700000001000},
        {"type": "message", "role": "assistant", "content": "好的"},
    ]
    path = tmp_path / "wb.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    stats = {}
    events = list(workbuddy.parse(str(path), stats=stats))
    users = [e["body"] for e in events if e["event_type"] == "user_message"]
    assert users == [U]
    assert stats["ignored"].get("workbuddy/empty_user_message") == 1
    assert not any("WARN_user_message_dropped" in key for key in stats["ignored"])


def test_workbuddy_drop_guard_counts_when_residue_is_lost(monkeypatch):
    monkeypatch.setattr(workbuddy, "_extract_text", lambda content, strip_reminders=False: "" if strip_reminders else str(content))
    assert workbuddy._user_text_survives_strip(U) is True
    assert workbuddy._user_text_survives_strip(f"{SELF}\n{PAIR}") is False
