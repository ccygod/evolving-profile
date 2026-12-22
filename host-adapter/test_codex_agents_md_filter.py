"""Codex's injected AGENTS.md block is never retained as something the user said."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.content import is_synthetic_codex_user_message, prepare_retention_transcript, read_transcript  # noqa: E402

BLOCK = "<INSTRUCTIONS>\n规则：先读 README。\n</INSTRUCTIONS>"
OLD = "# AGENTS.md instructions for /work/demo\n\n" + BLOCK
NEW = "# AGENTS.md instructions\n\n" + BLOCK
ENV = "<environment_context>\n  <cwd>/work/demo</cwd>\n</environment_context>"


def _rollout(tmp_path, *user_messages):
    path = tmp_path / "rollout.jsonl"
    rows = [{"type": "response_item", "payload": {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": t} for t in blocks]}} for blocks in user_messages]
    rows.append({"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                 "content": [{"type": "output_text", "text": "已完成导出脚本。"}]}})
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("rich", [False, True])
@pytest.mark.parametrize("injected", [[OLD], [NEW], [NEW, ENV]])
def test_retained_text_has_the_request_but_not_the_instructions(tmp_path, rich, injected):
    messages = read_transcript(_rollout(tmp_path, injected, ["请把导出脚本改成按月分表"]), include_tool_calls=rich)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    text, count = prepare_retention_transcript(messages, retain_full_window=True, include_tool_calls=rich)
    assert count == 2
    assert "按月分表" in text and "AGENTS.md" not in text and "先读 README" not in text


@pytest.mark.parametrize("rich", [False, True])
def test_user_text_behind_the_block_survives(tmp_path, rich):
    messages = read_transcript(_rollout(tmp_path, [NEW, "请把导出脚本改成按月分表"]), include_tool_calls=rich)
    text, _ = prepare_retention_transcript(messages, retain_full_window=True, include_tool_calls=rich)
    assert "按月分表" in text and "先读 README" not in text


def test_talking_about_agents_md_is_not_synthetic():
    assert is_synthetic_codex_user_message(NEW) and is_synthetic_codex_user_message(NEW + "\n" + ENV)
    for said in ("# AGENTS.md instructions 这个标题要改吗？", "请看这段：\n" + NEW, NEW + "\n这段规则哪里错了？"):
        assert not is_synthetic_codex_user_message(said)
