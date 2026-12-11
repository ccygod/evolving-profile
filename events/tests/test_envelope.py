import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import envelope as e  # noqa: E402


def test_event_id_stable():
    a = e.event_id("codex", "s1", "native_file", "5:user_message")
    assert a == e.event_id("codex", "s1", "native_file", "5:user_message")
    assert len(a) == 32 and a != e.event_id("codex", "s1", "native_file", "6:user_message")


def test_redact_patterns():
    samples = [
        "sk-" + "abcdefghijklmnop1234", "ghp_" + "a" * 20, "AKIA" + "A" * 16,
        "Bearer abcdefghijklmnop1234", "api_key = hunter2", "password: abc", "token=xyz",
        "postgresql://u:p@h/db", "postgres://u:p@h/db",
    ]
    for s in samples:
        assert e.redact("x " + s + " y") == "x [REDACTED]" + (" y" if "=" not in s and ":" not in s.replace("://", "") else "") or "[REDACTED]" in e.redact(s)
        assert "[REDACTED]" in e.redact(s)


def test_classify_error():
    cases = {
        "command timed out": "timeout", "No such file": "not_found", "Permission denied": "permission",
        "SyntaxError: x": "syntax", "3 failed": "test_fail", "ECONNREFUSED": "network", "boom": "other",
    }
    for text, cls in cases.items():
        assert e.classify_error(text) == cls


def test_error_head_limit():
    assert len(e.error_head("x" * 1000)) <= 300


def test_project_key_and_target():
    assert e.project_key("/Users/a/EP Memory") == "ep-memory" and e.project_key("") is None
    assert e.tool_target("Read", {"file_path": "/a/b"}) == "/a/b"
    assert e.tool_target("Bash", {"command": "ls"}) == "ls"
    assert len(e.tool_target("x", {"command": "a" * 900})) == 500


def test_unmapped_row_types_raise(tmp_path):
    import json
    import pytest
    from adapters import codex, claude_native

    def write(rows):
        f = tmp_path / "x.jsonl"
        f.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return str(f)

    meta = {"type": "session_meta", "ordinal": 1, "timestamp": "t", "payload": {"id": "s", "cwd": "/a"}}
    for bad in (
        {"type": "mystery", "ordinal": 2, "payload": {}},
        {"type": "response_item", "ordinal": 2, "payload": {"type": "mystery"}},
        {"type": "event_msg", "ordinal": 2, "payload": {"type": "mystery"}},
    ):
        with pytest.raises(codex.UnmappedRowType):
            list(codex.parse(write([meta, bad]), strict=True))
    row = {"type": "assistant", "uuid": "u", "sessionId": "s", "message": {"content": [{"type": "mystery"}]}}
    with pytest.raises(claude_native.UnmappedRowType):
        list(claude_native.parse(write([row]), strict=True))


def test_ignore_list_counts_and_dry_run(tmp_path):
    import json
    from adapters import codex, claude_native

    meta = {"type": "session_meta", "ordinal": 1, "timestamp": "t", "payload": {"id": "s", "cwd": "/a"}}
    started = {"type": "event_msg", "ordinal": 2, "payload": {"type": "task_started", "turn_id": "T1"}}
    msg = {"type": "response_item", "ordinal": 3, "payload": {"type": "message", "role": "user",
           "content": [{"text": "hi"}]}}
    ign = [{"type": "world_state", "ordinal": 4, "payload": {}},
           {"type": "response_item", "ordinal": 5, "payload": {"type": "reasoning"}},
           {"type": "response_item", "ordinal": 51, "payload": {"type": "message", "role": "developer"}},
           {"type": "event_msg", "ordinal": 6, "payload": {"type": "token_count"}},
           {"type": "event_msg", "ordinal": 7, "payload": {"type": "item_completed"}}]
    bad = {"type": "event_msg", "ordinal": 8, "payload": {"type": "mystery"}}
    f = tmp_path / "c.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in [meta, started, msg, *ign, bad]) + "\n")
    st = {}
    rows = list(codex.parse(str(f), stats=st))
    assert [r["event_type"] for r in rows] == ["session_start", "user_message"]
    assert rows[1]["turn_key"] == "T1"
    assert st["unmapped"] == {"event_msg/mystery": 1} and len(st["ignored"]) == 5

    row = {"type": "system", "sessionId": "s"}
    g = tmp_path / "n.jsonl"
    g.write_text("\n".join(json.dumps(r) for r in [
        row, {"type": "mystery-row"}, {"type": "mystery-msg", "message": {"content": "hi"}}]) + "\n")
    st = {}
    assert list(claude_native.parse(str(g), strict=False, stats=st)) == []
    assert st["ignored"] == {"system": 1, "claude/metadata/mystery-row": 1}
    assert st["unmapped"] == {"mystery-msg": 1}


def test_new_mappings_no_body_and_bad_lines(tmp_path):
    import json
    from adapters import codex

    rows = [
        {"type": "session_meta", "ordinal": 1, "timestamp": "t", "payload": {"id": "s", "cwd": "/a"}},
        {"type": "response_item", "ordinal": 2, "payload": {"type": "web_search_call", "status": "completed",
         "action": {"query": "hello world", "type": "search"}}},
        {"type": "response_item", "ordinal": 3, "payload": {"type": "tool_search_output", "call_id": "c",
         "status": "failed", "tools": [{"name": "SECRETTOOLBODY"}]}},
        {"type": "response_item", "ordinal": 4, "payload": {"type": "image_generation_call", "id": "i",
         "status": "completed", "result": "AAAABASE64", "revised_prompt": "REVISEDTEXT"}},
        {"type": "compacted", "ordinal": 5, "payload": {"message": "SUMMARYTEXT"}},
    ]
    f = tmp_path / "n.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows[:2]) + "\n{\"truncated\n"
                 + "\n".join(json.dumps(r) for r in rows[2:]) + "\n")
    st = {}
    ev = list(codex.parse(str(f), stats=st))
    assert [e["event_type"] for e in ev] == ["session_start", "tool_call", "tool_result", "tool_call", "compaction"]
    assert all(e["body"] is None for e in ev)
    blob = json.dumps(ev)
    for leak in ("SECRETTOOLBODY", "AAAABASE64", "REVISEDTEXT", "SUMMARYTEXT"):
        assert leak not in blob
    assert ev[1]["tool"]["target"] == "hello world" and ev[2]["tool"]["ok"] is False
    assert list(st["bad_lines"].values()) == [[3]] and st["lines_read"] == 6
    assert ev[2]["source_locator"] == "4"


def test_u2028_inside_json_string_is_not_a_line_break(tmp_path):
    import json
    from adapters import codex, claude_native

    text = "a b c\x85d"
    meta = {"type": "session_meta", "ordinal": 1, "timestamp": "t", "payload": {"id": "s", "cwd": "/a"}}
    msg = {"type": "response_item", "ordinal": 2, "payload": {"type": "message", "role": "user",
           "content": [{"text": text}]}}
    f = tmp_path / "u.jsonl"
    f.write_bytes((json.dumps(meta) + "\n" + json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
    st = {}
    ev = list(codex.parse(str(f), stats=st))
    assert st["bad_lines"] == {} and ev[1]["body"] == text

    row = {"type": "user", "uuid": "u", "sessionId": "s", "message": {"content": text}}
    g = tmp_path / "c.jsonl"
    g.write_bytes((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
    st = {}
    ev = list(claude_native.parse(str(g), stats=st))
    assert st["bad_lines"] == {} and ev[0]["body"] == text


def test_clean_text_and_clean_row():
    import json

    assert e.clean_text("a\x00b\x00") == ("ab", 2, 0)
    assert e.clean_text("x\ud800y") == ("x�y", 0, 1)
    assert e.clean_text("plain") == ("plain", 0, 0)
    row = {"session_id": "s", "body": None, "tool": {"name": "t", "error_head": "bad\x00head",
           "nested": {"call_id": "c\x00"}}, "seq": 1}
    out, st = e.clean_row(row)
    assert "\x00" not in json.dumps(out) and "\\u0000" not in json.dumps(out["tool"])
    assert st["tool.error_head"] == 1 and st["tool.nested.call_id"] == 1 and st.nul == 2
    assert out["seq"] == 1 and e.clean_row({"a": "ok"})[1] == {}


def test_redact_body_keeps_secrets_verbatim():
    for src in ["key " + "sk-" + "a1" * 10 + " end", "t ghp_" + "a" * 20 + " e", "k AKIA" + "A" * 16 + " e",
                "h Bearer " + "abcdefgh12345678" + " e", "u postgres://usr:" + "pw123" + "@host/db e"]:
        assert e.redact_body(src) == (src, {})


def test_redact_body_leaves_normal_text():
    for s in ["postgres://host/db", "token: 用量太高", "password 怎么设", "risk-assessment-framework",
              "task-management-system", "sk-" + "abcdefghijklmnopqrstuv"]:
        assert e.redact_body(s) == (s, {})


def test_clean_row_keeps_body_and_hash():
    import hashlib

    secret = "sk-" + "b2" * 10
    row = {"event_type": "user_message", "body": "a\x00 " + secret, "session_id": "s"}
    out, st = e.clean_row(row)
    assert out["body"] == "a " + secret and st.redacted == {}
    assert "body_sha256" not in out  # hash is added by the caller after clean_row
    # replay.finish_row computes the hash from the cleaned body
    import replay

    r = dict(row, native_key="k", host="h", source_kind="native_file", source_uri="u")
    fin = replay.finish_row(r, "t")
    assert fin["body"] == "a " + secret
    assert fin["body_sha256"] == hashlib.sha256(fin["body"].encode()).hexdigest()
    assert fin["body_chars"] == len(fin["body"])
    # other event types untouched
    out2, st2 = e.clean_row({"event_type": "tool_call", "body": secret})
    assert out2["body"] == secret and st2.redacted == {}
