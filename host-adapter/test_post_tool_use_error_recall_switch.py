"""After a failed tool call only the error-fix ledger answers, unless free memory search is switched on."""
import contextlib
import io
import json
import sys

import pytest

import post_tool_use as hook
from lib import error_fix


@pytest.mark.parametrize("enabled, known_fix, searches", [(False, False, 0), (True, False, 1), (True, True, 0), (False, True, 0)])
def test_free_search_runs_only_when_enabled_and_no_fix_is_known(monkeypatch, enabled, known_fix, searches):
    calls = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def recall(self, **kwargs):
            calls.append(kwargs["query"])
            return {"results": []}

    pair = {"error_line": "command not found: foo", "fix": "改用 bar", "fix_command": "bar", "failed_command": "foo"}
    monkeypatch.setattr(hook, "load_config", lambda: {"autoRecall": True, "errorMemoryRecall": enabled})
    monkeypatch.setattr(hook, "source_driven_enabled", lambda *a: False)
    monkeypatch.setattr(hook, "get_api_url", lambda *a, **k: "http://127.0.0.1:1")
    monkeypatch.setattr(hook, "derive_bank_id", lambda *a: "bank")
    monkeypatch.setattr(hook, "HindsightClient", Client)
    monkeypatch.setattr(hook, "ham_emit", lambda *a, **k: None)
    monkeypatch.setattr(hook, "error_recall_slot", lambda: contextlib.nullcontext(True))
    monkeypatch.setattr(hook, "record_tool_event", lambda event: {"new_error": True, "recall_query": "q"})
    monkeypatch.setattr(error_fix, "observe", lambda *a, **k: {})
    monkeypatch.setattr(error_fix, "lookup", lambda *a, **k: [pair] if known_fix else [])
    monkeypatch.setattr(error_fix, "unseen", lambda session, pairs: pairs)
    payload = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "foo"},
               "tool_response": {"is_error": True, "error": "Exit code 127\ncommand not found: foo"}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    hook.main()
    assert len(calls) == searches
    assert ("改用 bar" in out.getvalue()) == known_fix
