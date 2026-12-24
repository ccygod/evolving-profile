import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ledger as L  # noqa: E402

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
WT = {"Write": "create", "Edit": "edit"}
_n = [0]


def ev(etype, role="assistant", body=None, turn_key=None, tool=None, side=False, ago=None):
    _n[0] += 1
    return {"event_id": "e%d" % _n[0], "seq": _n[0], "turn_key": turn_key, "event_type": etype, "role": role,
            "occurred_at": NOW - (ago if ago is not None else timedelta(days=1, minutes=-_n[0])),
            "time_quality": "native", "project_path": "/p", "project_key": "p", "body": body, "tool": tool,
            "is_sidechain": side}


def user(body="do it", **kw):
    return ev("user_message", "user", body, **kw)


def asst(body="done", **kw):
    return ev("assistant_message", "assistant", body, **kw)


def call(cid, name, target, **kw):
    return ev("tool_call", "assistant", tool={"name": name, "target": target, "call_id": cid, "input_chars": 1}, **kw)


def res(cid, ok, **kw):
    tk = kw.pop("turn_key", None)
    return ev("tool_result", "tool", turn_key=tk, tool=dict({"ok": ok, "call_id": cid, "output_chars": 5}, **kw))


def build(events, as_of=NOW):
    return L.build_session("h", "s", events, as_of, WT)


def statuses(b):
    return [t["status"] for t in b["turns"]]


def test_split_by_turn_key():
    b = build([user(turn_key="A"), asst(turn_key="A"), user("again", turn_key="B"), asst("ok", turn_key="B")])
    assert [t["turn_seq"] for t in b["turns"]] == [1, 2]
    assert b["turns"][1]["user_request"] == "again" and b["turns"][1]["turn_key"] == "B"


def test_split_by_user_message_without_turn_key():
    b = build([user("one"), asst("a"), user("two"), asst("b")])
    assert [t["user_request"] for t in b["turns"]] == ["one", "two"]
    assert [t["final_answer"] for t in b["turns"]] == ["a", "b"]


def test_interleaved_turn_keys_stay_one_group_each():
    b = build([user("u1", turn_key="A"), user("u2", turn_key="B"), asst("a1", turn_key="A"),
               asst("b1", turn_key="B"), asst("a2", turn_key="A")])
    assert [t["user_request"] for t in b["turns"]] == ["u1", "u2"]
    assert [t["final_answer"] for t in b["turns"]] == ["a2", "b1"]
    assert [t["event_count"] for t in b["turns"]] == [3, 2]


def test_group_without_user_message_merges_into_previous_anchor_turn():
    evs = [user("main", turn_key="A"), call("1", "Bash", "ls", turn_key="A"), res("1", True, turn_key="A"),
           asst("main answer", turn_key="A"),
           call("2", "Bash", "ls -l", turn_key="S"), asst("sub answer", turn_key="S"),
           ev("turn_abort", "system", turn_key="S")]
    b = build(evs)
    assert len(b["turns"]) == 1
    t = b["turns"][0]
    assert t["final_answer"] == "main answer"       # sub-thread answer does not become final_answer
    assert t["status"] == "completed"                 # sub-thread abort does not abort the main turn
    assert t["action_count"] == 2                     # sub-thread tool call counts for the main turn


def test_events_before_first_user_message_go_to_turn_zero():
    b = build([ev("session_start", "system"), asst("pre", turn_key="X"), user("one", turn_key="A"),
               asst("a", turn_key="A")])
    assert [t["turn_seq"] for t in b["turns"]] == [0, 1]
    assert b["turns"][0]["status"] == "no_answer" and b["turns"][1]["user_request"] == "one"
    assert build([ev("session_start", "system")])["turns"] == []


def test_session_without_any_user_message_one_turn_per_key():
    b = build([asst("x", turn_key="A"), asst("y", turn_key="B"), asst("z", turn_key="A")])
    assert [t["turn_seq"] for t in b["turns"]] == [1, 2]
    assert [t["final_answer"] for t in b["turns"]] == ["z", "y"]
    assert all(t["is_automated"] for t in b["turns"])


def test_sidechain_events_follow_previous_main_event():
    b = build([user("one"), user("sub", side=True, turn_key="ZZ"), asst("a"), user("two"), asst("b")])
    assert [t["user_request"] for t in b["turns"]] == ["one", "two"]
    assert b["turns"][0]["event_count"] == 3


def test_status_completed_and_final_prefers_assistant_final():
    b = build([user(), asst("mid"), ev("assistant_final", body="fin")])
    assert statuses(b) == ["completed"] and b["turns"][0]["final_answer"] == "fin"


def test_status_aborted():
    assert statuses(build([user(), asst(), ev("turn_abort", "system")])) == ["aborted"]


def test_status_no_answer_with_and_without_user_message():
    assert statuses(build([user()])) == ["no_answer"]
    b = build([call("1", "Bash", "ls", turn_key="A"), res("1", True, turn_key="A")])
    assert statuses(b) == ["no_answer"] and b["turns"][0]["is_automated"] is True


def test_status_failed():
    assert statuses(build([user(), asst(), call("c", "Bash", "pytest x"), res("c", False)])) == ["failed"]
    assert statuses(build([user(), call("c", "Bash", "pytest x"), res("c", False)])) == ["no_answer"]


def test_status_open_only_for_last_turn_with_recent_events():
    evs = [user("a", ago=timedelta(minutes=30)), asst(ago=timedelta(minutes=29)), user("b", ago=timedelta(minutes=6)),
           asst(ago=timedelta(minutes=5))]
    assert statuses(build(evs)) == ["completed", "open"]
    assert statuses(build(evs, as_of=NOW + timedelta(hours=1))) == ["completed", "completed"]


def test_user_request_skips_injected_and_flags_automated():
    b = build([user("<hook>x"), asst()])
    assert b["turns"][0]["user_request"] is None and b["turns"][0]["is_automated"] is True


def _fix_events(edit_between):
    evs = [user(), call("1", "Bash", "pytest tests/ -q"), res("1", False, error_class="test_fail")]
    if edit_between:
        evs += [call("2", "Edit", "/p/a.py"), res("2", True)]
    evs += [call("3", "Bash", "pytest tests/ -x"), res("3", True), asst("fixed")]
    return evs


def test_fix_episode_positive():
    b = build(_fix_events(True))
    assert len(b["fix_episodes"]) == 1
    f = b["fix_episodes"][0]
    assert f["cmd_signature"] == "pytest tests/" and f["edited_paths"] == ["/p/a.py"]
    assert f["error_class"] == "test_fail" and f["narrative_event_id"] == b["turns"][0]["final_answer_event_id"]
    assert b["artifacts"][0]["op"] == "edit"


def test_fix_episode_negative_without_edit():
    assert build(_fix_events(False))["fix_episodes"] == []


def test_error_head_only_when_failed_and_counts():
    b = build([user(), call("1", "Bash", "ls"), res("1", False, error_head="boom"), asst()])
    assert b["actions"][0]["error_head"] == "boom" and b["turns"][0]["error_count"] == 1


def test_unmatched_call_has_empty_result_columns():
    b = build([user(), call("x", "Bash", "ls"), asst()])
    assert b["actions"][0]["ok"] is None and b["actions"][0]["result_event_id"] is None


def test_empty_call_id_pairs_with_adjacent_empty_result_only():
    def tc(target):
        return ev("tool_call", "assistant", tool={"name": "Bash", "target": target, "input_chars": 1})

    def tr(ok):
        return ev("tool_result", "tool", tool={"ok": ok, "output_chars": 3})
    a, ra, b_, c, rc = tc("a"), tr(False), tc("b"), tc("c"), tr(True)
    out = build([user(), a, ra, b_, c, rc, asst()])
    ok = {x["target"]: (x["ok"], x["result_event_id"]) for x in out["actions"]}
    assert ok["a"] == (False, ra["event_id"])
    assert ok["b"] == (None, None)            # next event is a tool_call, not a result
    assert ok["c"] == (True, rc["event_id"])


def test_entities_literal_case_sensitive():
    idx = L.EntityIndex([("id1", "Codex"), ("id2", "abc")])
    assert idx.find("use Codex now") == {"id1": "Codex"}
    assert idx.find("use codex now") == {}


def test_pick_session_for_multi_host_session_id():
    c = [("claude-code,codex", "s", "native_file", 99), ("unknown", "s", "native_file", 50),
         ("codex", "s", "document_replay", 80), ("claude-code", "s", "native_file", 3),
         ("trae", "s", "native_file", 3)]
    assert L.pick_session(c)[0] == "claude-code"                      # source rank, then rows, then host name
    assert L.pick_session([c[0], c[1]])[0] == "claude-code,codex"     # only excluded kinds -> not excluded
    assert L.pick_session(c[:3])[0] == "codex"                        # comma/unknown excluded first


# ---- WP-219: deterministic event order ------------------------------------------------------
import random  # noqa: E402
import ordering as O  # noqa: E402


def _two_files():
    """Two user messages with the SAME seq in different source files (one session, two files)."""
    a = user("first", turn_key="ka")
    b = user("second", turn_key="kb")
    for e, uri in ((a, "/x/rollout-2026-07-01T10-00-00.jsonl"), (b, "/x/rollout-2026-07-02T10-00-00.jsonl")):
        e["seq"] = 95
        e["source_uri"] = uri
        e["source_kind"] = "native_file"
    return [a, b]


def test_same_seq_different_files_turn_numbers_stable():
    base = _two_files()
    want = None
    for i in range(12):
        evs = [dict(e) for e in base]
        random.Random(i).shuffle(evs)
        out = build(evs)
        got = [(t["turn_seq"], t["user_request"]) for t in out["turns"]]
        want = want or got
        assert got == want
    assert want == [(1, "first"), (2, "second")]


def test_hook_live_sorted_by_time():
    a, b = user("late"), user("early")
    for e in (a, b):
        e["source_kind"], e["source_uri"], e["seq"] = "hook_live", "/h/day.jsonl", 1
    a["occurred_at"] = NOW - timedelta(hours=1)
    b["occurred_at"] = NOW - timedelta(hours=5)
    a["source_uri"], b["source_uri"] = "/h/a.jsonl", "/h/z.jsonl"  # file order would say the opposite
    assert [e["body"] for e in O.sort_events([a, b])] == ["early", "late"]


def test_order_sql_has_event_id_last():
    assert "event_id" in O.EVENT_ORDER_SQL
    assert O.EVENT_ORDER_SQL.rstrip().rsplit(",", 1)[-1].strip().startswith("event_id")


# ---------------------------------------------------------------- WP-220 session filter
def _doc_events(host_body=("real ask", "real answer"), unsplit=False):
    u = user(host_body[0], tool={"unsplit": True} if unsplit else None)
    return [u, asst(host_body[1])]


def test_eligible_native_sources_without_assistant():
    for src in ("native_file", "hook_live", "ep_transcript"):
        ok, why = L.session_eligible("codex", src, [user("hi")])
        assert ok, (src, why)
    ok, _ = L.session_eligible("unknown", "native_file", [user("hi")])
    assert ok


def test_excluded_host_unknown():
    assert L.session_eligible("unknown", "document_replay", _doc_events()) == (False, "host_unknown")
    assert L.session_eligible("claude-code,codex", "document_replay", _doc_events()) == (False, "host_unknown")


def test_excluded_no_real_request():
    evs = [user("[pending item x]"), asst("answer")]
    assert L.session_eligible("codex", "document_replay", evs) == (False, "no_real_request")
    evs = [user("real", tool={"unsplit": True}), asst("answer")]
    assert L.session_eligible("codex", "document_replay", evs) == (False, "no_real_request")


def test_excluded_no_assistant():
    assert L.session_eligible("codex", "document_replay", [user("real ask")]) == (False, "no_assistant")
    assert L.session_eligible("codex", "document_replay", [user("real ask"), asst("  ")]) == (False, "no_assistant")


def test_eligible_document_replay_conversation():
    assert L.session_eligible("codex", "document_replay", _doc_events()) == (True, None)
    evs = [user("real ask"), ev("assistant_final", "assistant", "final")]
    assert L.session_eligible("claude-code", "document_replay", evs) == (True, None)


def test_is_real_request_rules():
    assert L.is_real_request(user("hello"))
    assert not L.is_real_request(user("   "))
    assert not L.is_real_request(user("<hook>x"))
    assert not L.is_real_request(user("  [pending item 3]"))
    assert not L.is_real_request(user("[source_record 9]"))
    assert not L.is_real_request(user("x", tool={"unsplit": True}))
    assert not L.is_real_request(user("x", side=True))
    assert not L.is_real_request(asst("x"))


def test_pending_item_is_injected_and_does_not_open_a_turn():
    # WP-221: `[pending item` is an injected prefix -> no anchor; its events stay with turn 0 (before the first anchor)
    b = build([user("[pending item a]"), asst("a1"), user("real"), asst("a2")])
    assert [t["turn_seq"] for t in b["turns"]] == [0, 1]
    assert b["turns"][0]["user_request"] is None and b["turns"][0]["is_automated"] is True
    assert b["turns"][1]["user_request"] == "real"


def test_unsplit_event_is_not_user_request_and_does_not_open_a_turn():
    b = build([user("big doc", tool={"unsplit": True}), asst("a"), user("real"), asst("b")])
    assert [t["turn_seq"] for t in b["turns"]] == [0, 1] and b["turns"][0]["user_request"] is None


# ---------------------------------------------------------------- WP-221 three kinds of user messages
def cls(body, **kw):
    return L.classify(user(body, **kw))[0]


def test_five_classes_one_example_each():
    assert cls("请帮我改一下") == "human"
    assert cls("# Files mentioned by the user:\n\n## a.txt\n\n## My request for Codex:\nfix it") == "wrapped"
    assert cls("Another Claude session sent a message:\nplease run X") == "agent"
    assert cls("Plan shown (4 steps).") == "injected"
    assert cls("big", tool={"unsplit": True}) == "injected"
    assert cls("<environment_context>x</environment_context>") == "tagged"
    assert cls("   ") == "tagged"                 # empty body: keeps the old "opens a turn, no request" behaviour
    assert L.classify(asst("x"))[0] is None and L.classify(user("x", side=True))[0] is None


def test_class_order_agent_before_tagged_and_whitespace_is_ignored():
    assert cls("<cross-session-message from=x>hi") == "agent"
    assert cls("<teammate-message id=1>hi") == "agent"
    assert cls("\n  Another Claude session sent a message: hi") == "agent"
    assert cls("The user doesn't want to proceed with this tool use. x") == "injected"


def test_prefix_file_is_loaded_and_well_formed():
    p = L.load_prefixes()
    assert set(p) == {"agent", "wrapped", "injected"}
    assert "Another Claude session sent a message:" in p["agent"] and "Plan shown (" in p["injected"]
    assert "# Files mentioned by the user:" in p["wrapped"]


def test_injected_does_not_open_turn_without_turn_keys():
    b = build([user("one"), asst("a"), user("Async agent launched successfully: x"), asst("b"), user("two"),
               asst("c")])
    assert [t["user_request"] for t in b["turns"]] == ["one", "two"]
    assert b["turns"][0]["event_count"] == 4 and b["turns"][0]["final_answer"] == "b"


def test_injected_only_group_merges_into_previous_turn_with_keys():
    b = build([user("one", turn_key="A"), asst("a", turn_key="A"),
               user("Permission for this command was denied", turn_key="B"), asst("b", turn_key="B"),
               user("two", turn_key="C"), asst("c", turn_key="C")])
    assert [t["user_request"] for t in b["turns"]] == ["one", "two"]
    assert b["turns"][0]["event_count"] == 4


def test_agent_opens_turn_is_automated_and_keeps_text():
    b = build([user("Another Claude session sent a message:\ndo X"), asst("done")])
    t = b["turns"][0]
    assert t["is_automated"] is True and t["user_request"].startswith("Another Claude session")
    assert t["user_request_event_id"] is not None and t["status"] == "completed"


def test_agent_and_human_in_same_turn_take_human():
    b = build([user("Another Claude session sent a message:\ndo X", turn_key="A"), user("my own words", turn_key="A"),
               asst("ok", turn_key="A")])
    assert len(b["turns"]) == 1
    assert b["turns"][0]["user_request"] == "my own words" and b["turns"][0]["is_automated"] is False
    # and the other order
    b = build([user("my own words", turn_key="A"), user("Another Claude session sent a message:\nX", turn_key="A")])
    assert b["turns"][0]["user_request"] == "my own words"


def test_agent_messages_each_open_their_own_turn():
    b = build([user("Another Claude session sent a message:\n1"), asst("a"),
               user("Another Claude session sent a message:\n2"), asst("b")])
    assert len(b["turns"]) == 2 and all(t["is_automated"] for t in b["turns"])


def test_unwrap_new_message_while_working():
    body = ("The user sent a new message while you were working:\nplease also fix B\n\n"
            "IMPORTANT: After completing your current task, you MUST address the user's message above.\nmore")
    b = build([user(body), asst("ok")])
    t = b["turns"][0]
    assert t["user_request"] == "please also fix B" and t["is_automated"] is False
    assert t["user_request_event_id"] == b["turns"][0]["user_request_event_id"]


def test_unwrap_files_mentioned_with_and_without_request_line():
    with_req = "# Files mentioned by the user:\n\n## a.txt: /x/a.txt\n\n## My request for Codex:\n  fix it now \n"
    assert L.classify(user(with_req)) == ("wrapped", "fix it now")
    ide = "# Context from my IDE setup:\n## Open tabs\n- a\n## My request for Codex:\nrename x"
    assert L.classify(user(ide)) == ("wrapped", "rename x")
    no_req = "# Files mentioned by the user:\n\n## a.txt: /x/a.txt"
    assert L.classify(user(no_req)) == ("wrapped", no_req)


def test_unwrap_to_empty_becomes_tagged_and_opens_turn_without_request():
    body = "The user sent a new message while you were working:\n"
    assert L.classify(user(body)) == ("tagged", None)
    b = build([user(body), asst("a")])
    assert b["turns"][0]["user_request"] is None and b["turns"][0]["is_automated"] is True
    empty_req = "# Files mentioned by the user:\n\n## My request for Codex:\n   \n"
    assert L.classify(user(empty_req))[0] == "tagged"


def test_session_eligible_agent_counts_as_real_request():
    evs = [user("Another Claude session sent a message:\nX"), asst("done")]
    assert L.session_eligible("claude-code", "document_replay", evs) == (True, None)
    evs = [user("Plan shown (1 steps)."), asst("done")]
    assert L.session_eligible("claude-code", "document_replay", evs) == (False, "no_real_request")


def test_dup_other_host_is_checked_first_and_only_for_document_replay():
    evs = [user("real ask"), asst("answer")]
    assert L.session_eligible("codex", "document_replay", evs, dup_other_host=True) == (False, "dup_other_host")
    assert L.session_eligible("unknown", "document_replay", evs, dup_other_host=True) == (False, "dup_other_host")
    assert L.session_eligible("codex", "native_file", evs, dup_other_host=True) == (True, None)
    assert L.session_eligible("codex", "document_replay", evs, dup_other_host=False) == (True, None)


def test_count_user_message_classes():
    evs = [user("hi"), user("Plan shown (1 steps)."), user("<x>"), user("Another Claude session sent a message:\nq"),
           user("# Files mentioned by the user:\n## My request for Codex:\nz"), asst("a"), user("s", side=True)]
    assert L.count_classes(evs) == {"human": 1, "wrapped": 1, "agent": 1, "injected": 1, "tagged": 1}


# ---- WP-222 ----
def test_unwrap_surfaces_marker_cuts_tail():
    body = ("The user sent a new message while you were working:\nfix C please\n\n"
            "This is how Claude Code surfaces messages the user sends mid-turn, so keep going.\nmore text")
    assert L.classify(user(body)) == ("wrapped", "fix C please")


def test_unwrap_first_cut_point_wins():
    marker = "This is how Claude Code surfaces messages the user sends mid-turn"
    imp = "IMPORTANT: After completing your current task, you MUST address the user's message above."
    head = "The user sent a new message while you were working:\n"
    assert L.classify(user(head + "A\n" + marker + "\nB\n" + imp + "\nC")) == ("wrapped", "A")
    assert L.classify(user(head + "A\n" + imp + "\nB\n" + marker + "\nC")) == ("wrapped", "A")


def test_wp222_new_prefixes_loaded_and_classified():
    p = L.load_prefixes()
    assert "Exit code " in p["injected"]
    assert "[SCHEDULED TASK" in p["agent"] and "Continue mission " in p["agent"]
    assert L.classify(user("Exit code 1\n/tmp/x")) == ("injected", None)
    assert L.classify(user("[SCHEDULED TASK name=x]\ngo"))[0] == "agent"
    assert L.classify(user("Continue mission 12 now"))[0] == "agent"
    assert L.classify(user("Exit codes are fun, explain")) [0] == "human"


def test_ledger_version_is_5():
    assert L.LEDGER_VERSION == 5


def _resumed():
    return [user("go", turn_key="A"), asst("waiting for the background run", turn_key="A"),
            asst("all done", turn_key="B"), asst("sub answer", turn_key="C", side=True),
            user("next", turn_key="D"), asst("ok", turn_key="D")]


def test_claude_turn_resumed_by_background_task_ends_with_the_last_answer():
    for host in ("claude-code", "claude-desktop"):
        turns = L.build_session(host, "s", _resumed(), NOW, WT)["turns"]
        assert [t["final_answer"] for t in turns] == ["all done", "ok"]
        assert [t["user_request"] for t in turns] == ["go", "next"]


def test_other_hosts_still_treat_an_unanchored_group_as_a_sub_thread():
    turns = L.build_session("codex", "s", _resumed(), NOW, WT)["turns"]
    assert turns[0]["final_answer"] == "waiting for the background run"


def test_claude_events_before_the_first_request_stay_unanswered():
    turns = L.build_session("claude-code", "s", [asst("pre", turn_key="X"), user("one", turn_key="A"),
                                                 asst("a", turn_key="A")], NOW, WT)["turns"]
    assert turns[0]["status"] == "no_answer" and turns[1]["final_answer"] == "a"


def test_a_usage_limit_notice_is_not_the_final_answer():
    b = build([user("go"), asst("real answer"), asst("You've hit your 5-hour limit \u00b7 resets 11:30am")])
    assert b["turns"][0]["final_answer"] == "real answer"
    assert build([user("go"), asst("API Error: 500")])["turns"][0]["final_answer"] == "API Error: 500"


def test_an_answer_older_than_the_request_is_not_its_answer():
    b = build([user("fix the page", ago=timedelta(hours=2)), asst("the answer", ago=timedelta(hours=1)),
               asst("from another file", ago=timedelta(hours=9))])
    assert b["turns"][0]["final_answer"] == "the answer"
    b = build([user("fix the page", ago=timedelta(hours=2)), asst("only one", ago=timedelta(hours=9))])
    assert b["turns"][0]["final_answer"] == "only one"


def test_a_pasted_or_dictated_message_is_the_persons_own_request():
    said = '<pasted_content id="0be3">\n把标题改短一点\n</pasted_content id="0be3">\n谢谢'
    t = build([user(said), asst("改好了")])["turns"][0]
    assert t["is_automated"] is False and t["user_request"] == "把标题改短一点\n\n谢谢"
    assert L.classify(user('<pasted_content id="1">\n</pasted_content>')) == ("tagged", None)
    assert L.classify(user('<pasted_content id="1"><task-notification>x</task-notification></pasted_content>'))[0] == "tagged"
