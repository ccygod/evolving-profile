"""Tool outcomes from the hosts' transcripts to the ledger. All fixtures are invented."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import envelope  # noqa: E402
import ledger as L  # noqa: E402
import ordering as O  # noqa: E402
import outcome_stats as S  # noqa: E402
import refresh_tool_outcomes as R  # noqa: E402
import replay  # noqa: E402
from adapters import antigravity, codex, doubao, workbuddy  # noqa: E402

NOW = datetime(2030, 1, 2, tzinfo=timezone.utc)
WRITE_TOOLS = L.load_write_tools()


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return str(path)


def build(rows):
    events = [{"is_automated": False, **replay.finish_row(dict(r), None)} for r in rows]
    for e in events:
        if isinstance(e["occurred_at"], str):
            e["occurred_at"] = datetime.fromisoformat(e["occurred_at"].replace("Z", "+00:00"))
    return L.build_session(events[0]["host"], events[0]["session_id"], events, NOW, WRITE_TOOLS)


def oks(rows):
    return [(a["tool_name"], a["ok"], a["exit_code"], a["error_class"]) for a in build(rows)["actions"]]


# ---------------------------------------------------------------- Antigravity
def ag(tmp_path, *steps, name="transcript.jsonl"):
    rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>\n检查示例\n</USER_REQUEST>"}]
    for s in steps:
        rows.append({"source": "MODEL", "status": "DONE", **s})
    for i, r in enumerate(rows):
        r.update(step_index=i, created_at="2030-01-01T00:00:%02dZ" % i)
    return write(tmp_path / "brain" / "conv-1" / ".system_generated" / "logs" / name, rows)


def step(name, **args):
    return {"name": name, "args": args}


def test_antigravity_results_pair_in_call_order_and_targets_are_paths(tmp_path):
    path = ag(tmp_path,
              {"type": "PLANNER_RESPONSE", "tool_calls": [step("run_command", CommandLine="a"), step("edit_file", Path="/demo/a.py", Replacement="x"),
                                                          step("run_command", CommandLine="b")]},
              {"type": "GENERIC", "content": "Command exited with code 1.\n\nCommand output:\nNo such file"},
              {"type": "GENERIC", "content": "Made 1 replacement"},
              {"type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: c/task-3\n"},
              {"type": "PLANNER_RESPONSE", "content": "完成"})
    rows = list(antigravity.parse(path))
    assert oks(rows) == [("run_command", False, 1, "not_found"), ("edit_file", True, None, None), ("run_command", None, None, "running")]
    assert [(a["path"], a["op"]) for a in build(rows)["artifacts"]] == [("/demo/a.py", "edit")]


def test_antigravity_background_command_takes_its_reported_end(tmp_path):
    path = ag(tmp_path, {"type": "PLANNER_RESPONSE", "tool_calls": [step("run_command", CommandLine="a")]},
              {"type": "GENERIC", "status": "RUNNING", "content": "Tool is running as a background task with task id: c/task-3\n"},
              {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": 'Task id "c/task-3" finished with result:\nCommand exited with code 0.\n\nCommand output:\n'})
    assert oks(list(antigravity.parse(path))) == [("run_command", True, 0, None)]


def test_rows_read_from_the_cut_and_the_uncut_file_keep_their_order():
    def ev(seq, name, kind="assistant_message"):
        return {"event_id": str(seq), "seq": seq, "source_kind": "native_file", "source_uri": "/demo/logs/" + name, "event_type": kind}
    mixed = [ev(1, "transcript.jsonl"), ev(2, "transcript_full.jsonl"), ev(3, "transcript.jsonl"), ev(4, "transcript_full.jsonl")]
    assert [e["seq"] for e in O.sort_events(reversed(mixed))] == [1, 2, 3, 4]
    assert "transcript_full.jsonl" in O.EVENT_ORDER_SQL


# ---------------------------------------------------------------- stored rows without ids
def pair(*kinds):
    events = [{"event_id": "%s%d" % (k, i), "event_type": {"c": "tool_call", "r": "tool_result", "u": "user_message", "m": "assistant_message",
                                                           "s": "tool_call"}[k], "tool": {"ok": True} if k == "s" else {}} for i, k in enumerate(kinds)]
    return {c: r["event_id"] for c, r in L._pair_results(events)[1].items()}


def test_id_less_events_pair_in_order_only_when_complete():
    assert pair(*"ccrr") == {"c0": "r2", "c1": "r3"}
    assert pair(*"ccmrrcr") == {"c0": "r3", "c1": "r4", "c5": "r6"}
    assert pair(*"cccrr") == {}                 # one is missing: which one is unknown
    assert pair(*"ccur") == {}                  # a new request ends the run
    assert pair(*"sr") == {}                    # a call with its own verdict takes nobody's result


# ---------------------------------------------------------------- WorkBuddy
def test_workbuddy_results_carry_the_call_id(tmp_path):
    at = {"timestamp": 1893456000000, "sessionId": "wb-1", "cwd": "/demo"}
    path = write(tmp_path / "wb-1.jsonl", [
        {**at, "type": "message", "role": "user", "id": "u", "content": [{"type": "input_text", "text": "跑一下示例"}]},
        {**at, "type": "function_call", "id": "1", "callId": "a", "name": "Bash", "arguments": '{"command": "demo"}'},
        {**at, "type": "function_call", "id": "2", "callId": "b", "name": "Write", "arguments": '{"file_path": "/demo/x.md"}'},
        {**at, "type": "function_call_result", "id": "3", "callId": "b", "name": "Write", "status": "completed", "output": {"type": "text", "text": "ok"}},
        {**at, "type": "function_call_result", "id": "4", "callId": "a", "name": "Bash", "status": "completed",
         "output": {"type": "text", "text": "Command: demo\nStderr: x\nExit Code: 2\nSignal: (none)"}}])
    assert oks(list(workbuddy.parse(path))) == [("Bash", False, 2, "other"), ("Write", True, None, None)]


# ---------------------------------------------------------------- Doubao
def db(tmp_path, rows):
    system = tmp_path / ".doubao" / "agent_mode" / "workspace" / ".sessions" / "77" / "agents" / "m_1" / "system"
    path = write(system / "trajectory.jsonl", rows)
    (system / "assignment.md").write_text("- Assigned by: user\n\n## [2030-01-01T00:00:00Z] 需求\n做一份示例\n", encoding="utf-8")
    return path


def call(cid, name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": cid, "function": {"name": name, "arguments": args}}]}


def test_doubao_targets_artifacts_and_a_wordless_delivery(tmp_path):
    rows = list(doubao.parse(db(tmp_path, [
        call("1", "Write", file_path="/demo/make.py"), {"role": "tool", "tool_call_id": "1", "content": "File created successfully at: /demo/make.py"},
        call("2", "Bash", command="python3 make.py"), {"role": "tool", "tool_call_id": "2", "content": "Command 'python3 make.py' exited with code 0. stdout: "},
        call("3", "present_files", artifacts=[{"name": "a", "source": "/demo/a.docx"}, {"name": "b", "source": "https://example.com/b"}]),
        {"role": "tool", "tool_call_id": "3", "content": '{"type":"local_file","local_file":{}}'}])))
    built = build(rows)
    assert [(a["target"], a["ok"]) for a in built["actions"]][:2] == [("/demo/make.py", True), ("python3 make.py", True)]
    assert [(a["path"], a["op"]) for a in built["artifacts"]] == [("/demo/make.py", "create"), ("/demo/a.docx", "create")]
    turn = built["turns"][0]
    assert turn["status"] == "completed" and turn["final_answer"] == "[交付文件，未附文字]\n/demo/a.docx\nhttps://example.com/b"


def test_an_unknown_format_is_counted_not_guessed(tmp_path):
    stats = {}
    list(doubao.parse(db(tmp_path, [call("1", "a_new_tool"), {"role": "tool", "tool_call_id": "1", "content": "??"}]), stats=stats))
    assert stats["unknown_outcomes"] == {"doubao/a_new_tool": 1}


# ---------------------------------------------------------------- Codex
def cx(tmp_path, *rows):
    base = datetime(2030, 1, 1, tzinfo=timezone.utc)
    out = [{"type": "session_meta", "payload": {"id": "cx-1", "cwd": "/demo"}}] + [
        {"type": "event_msg" if p["type"] == "item_completed" else "response_item", "payload": p} for p in rows]
    for i, r in enumerate(out):
        r["timestamp"] = (base + timedelta(seconds=i)).isoformat().replace("+00:00", "Z")
        if "started" in r["payload"]:
            r["payload"]["started_at_ms"] = (base + timedelta(seconds=r["payload"].pop("started"))).timestamp() * 1000
    return write(tmp_path / "rollout-demo.jsonl", out)


def script(cid):
    return {"type": "custom_tool_call", "name": "exec", "call_id": cid, "input": 'text((await tools.exec_command({cmd:"x"})).output)'}


def out(cid, text):
    return {"type": "custom_tool_call_output", "call_id": cid, "output": [{"type": "input_text", "text": text}]}


def item(code, started, iid="exec-1"):
    return {"type": "item_completed", "started": started,
            "item": {"type": "CommandExecution", "id": iid, "status": "completed" if code == 0 else "failed", "exit_code": code, "aggregated_output": "timed out"}}


def results(path):
    return [(e["tool"]["outcome"], e["tool"]["exit_code"]) for e in codex.parse(path) if e["event_type"] == "tool_result"]


def test_codex_inner_exit_code_decides_a_finished_script(tmp_path):
    done = "Script completed\nWall time 0.1 seconds\nOutput:\n\n"
    # rows are one second apart, starting at 1; the second command ends after its script's output
    path = cx(tmp_path, script("a"), item(1, 1.5), out("a", done), script("b"), out("b", done), item(0, 4.5), script("c"), out("c", done))
    assert results(path) == [("failed", 1), ("ok", 0), ("unknown", None)]


def test_codex_wait_is_judged_by_the_script_it_waited_for(tmp_path):
    path = cx(tmp_path, script("a"), out("a", "Script running with cell ID 7\nWall time 9 seconds"),
              {"type": "function_call", "name": "wait", "call_id": "w", "arguments": '{"cell_id": "7"}'}, item(1, 1.5),
              out("w", "Script completed\nWall time 0.1 seconds\nOutput:\n"))
    assert results(path) == [("running", None), ("failed", 1)]


def test_codex_failure_of_overlapping_scripts_is_not_pinned_on_one(tmp_path):
    done = "Script completed\nWall time 0.1 seconds\nOutput:\n\n"
    assert results(cx(tmp_path, script("a"), script("b"), item(1, 2.5), out("a", done), out("b", done))) == [("unknown", None)] * 2


# ---------------------------------------------------------------- patrol, late verdicts, refresh
def test_unknown_rates_keep_known_reasons_apart():
    stats = S.summarize([("h", True, None, 6), ("h", False, "timeout", 1), ("h", None, "rejected", 1), ("h", None, None, 2), ("k", True, None, 9)])
    assert stats["h"]["unknown_rate"] == 0.2 and stats["h"]["rejected"] == 1 and stats["h"]["failed"] == 1
    assert S.over_limit(stats, max_unknown=0.1, min_actions=5) == ["h"] and S.over_limit(stats, 0.1, 50) == []


class Cursor:
    def __init__(self, running):
        self.running, self.updated = running, []

    def execute(self, sql, params):
        if sql.startswith("SELECT"):
            self.found = [(e,) for e in params[0] if e in self.running]
        else:
            self.updated.append(params[1])

    def fetchall(self):
        return self.found


def test_a_running_result_is_settled_once_and_nothing_else_changes():
    def row(eid, outcome, kind="tool_result"):
        return {"event_id": eid, "event_type": kind, "tool": {"outcome": outcome}}
    cur = Cursor({"a", "c"})
    envelope._settle_running(cur, [row("a", "ok"), row("b", "ok"), row("c", "running"), row("d", "ok", "tool_call"), {"event_id": "e", "event_type": "user_message"}])
    assert cur.updated == ["a"]


def test_refresh_plan_changes_only_what_the_ledger_reads():
    stored = {"1": ("s", "tool_result", {"ok": True, "output_chars": 3}), "2": ("s", "tool_result", {"ok": True}), "3": ("s", "tool_result", {"ok": None})}
    parsed = {"1": {"ok": False, "exit_code": 1, "error_class": "other", "outcome": "failed"}, "2": {"ok": True, "exit_code": None, "outcome": "ok"}}
    changes, counts = R.plan(stored, parsed)
    assert [c["event_id"] for c in changes] == ["1"] and changes[0]["new_tool"]["output_chars"] == 3 and changes[0]["tool"] == stored["1"][2]
    assert counts["before_ok"] == 2 and counts["after_failed"] == 1 and counts["original_missing"] == 1


def test_refresh_finds_moved_originals(tmp_path):
    full = tmp_path / "transcript_full.jsonl"
    full.write_text("{}\n", encoding="utf-8")
    assert R.original(str(tmp_path / "transcript.jsonl")) == str(full)
    (tmp_path / "r.jsonl.zst").write_bytes(b"x")
    assert R.original(str(tmp_path / "r.jsonl")) == str(tmp_path / "r.jsonl.zst") and R.original(str(tmp_path / "gone.jsonl")) is None
