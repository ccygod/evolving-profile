import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ham-os"))


def test_tool_output_is_stored_in_full_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HAM_CAPTURE_STATE_DIR", str(tmp_path))
    from ham.adapter import event_from_hook, read_archived_tool_response

    small = "x" * 20_000                       # stays inline, below the archive threshold
    event = event_from_hook("PostToolUse", {"session_id": "s", "tool_name": "Bash", "tool_response": small},
                            event_type="tool", occurrence_id="1")
    assert event["source_payload"]["tool_response"] == small
    assert event["body_text"] == event["body_preview"] == small[:4096]

    large = "y" * 60_000                       # moved to the archive
    event = event_from_hook("PostToolUse", {"session_id": "s", "tool_name": "Bash", "tool_response": large},
                            event_type="tool", occurrence_id="2")
    assert "tool_response" not in event["source_payload"] and len(event["body_text"]) == 4096
    assert read_archived_tool_response(event["source_payload"], tmp_path) == large

    prompt = "z" * 9_000                       # a turn has no other full copy: keep all of it
    event = event_from_hook("UserPromptSubmit", {"session_id": "s", "prompt": prompt}, occurrence_id="3")
    assert event["body_text"] == prompt
