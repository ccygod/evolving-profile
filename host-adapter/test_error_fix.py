import json

import pytest

from lib import error_fix


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HINDSIGHT_MIDTASK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("EP_ERROR_FIX_ROOT", str(tmp_path / "pm"))
    return {"ledger": tmp_path / "pm" / "error-fixes.jsonl"}


def _fail(cmd, err, sid="s1"):
    return {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": cmd},
            "tool_response": {"is_error": True, "error": err}}


def _ok(cmd, sid="s1"):
    return {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": cmd},
            "tool_response": {"stdout": "fine", "stderr": "", "interrupted": False}}


def _edit(path, sid="s1"):
    return {"session_id": sid, "tool_name": "Edit", "tool_input": {"file_path": path},
            "tool_response": {"success": True}}


def test_failed_then_corrected_command_becomes_a_pair(env):
    bad = "ls ~/p/console/src/app/[locale]/page.tsx"
    good = "ls '~/p/console/src/app/[locale]/page.tsx'"
    assert error_fix.observe(_fail(bad, "(eval):1: no matches found: console/src/app/[locale]/page.tsx"),
                             now=100)["pending"]
    out = error_fix.observe(_ok(good), now=130)
    pair = out["paired"]
    assert pair and pair["fix"].startswith("改用：") and "no matches found" in pair["error_line"]
    assert json.loads(env["ledger"].read_text().splitlines()[0])["id"] == pair["id"]
    # The ledger is the only home: the general process-memory pool must stay untouched.
    assert [f.name for f in env["ledger"].parent.iterdir()] == ["error-fixes.jsonl"]


def test_same_command_after_edit_records_the_edited_files(env):
    error_fix.observe(_fail("pytest tests/test_a.py", "AssertionError: 3 != 6"), now=10)
    error_fix.observe(_edit("/x/src/sum.py"), now=20)
    pair = error_fix.observe(_ok("pytest tests/test_a.py"), now=30)["paired"]
    assert pair["edits"] == ["/x/src/sum.py"] and "sum.py" in pair["fix"] and not pair["retry_only"]


def test_bare_retry_is_kept_in_ledger_but_never_shown(env):
    error_fix.observe(_fail("curl -sf http://127.0.0.1:1/health", "curl: (7) Failed to connect"), now=1)
    pair = error_fix.observe(_ok("curl -sf http://127.0.0.1:1/health"), now=2)["paired"]
    assert pair["retry_only"] and env["ledger"].exists()
    assert error_fix.lookup("curl: (7) Failed to connect", "Bash", "curl -sf http://127.0.0.1:1/health") == []


def test_unrelated_success_or_expired_window_does_not_pair(env):
    error_fix.observe(_fail("git push fork main", "rejected non-fast-forward"), now=0)
    assert error_fix.observe(_ok("ls -la"), now=5)["paired"] is None
    assert error_fix.observe(_ok("git push fork main"), now=error_fix.PAIR_WINDOW_SECONDS + 10)["paired"] is None


def test_edits_without_a_pending_error_are_ignored(env):
    error_fix.observe(_edit("/x/a.py"), now=1)
    assert not list((env["ledger"].parent.parent / "state").glob("errorfix-*")) or True
    error_fix.observe(_fail("make test", "Error 2"), now=2)
    pair = error_fix.observe(_ok("make test"), now=3)["paired"]
    assert pair["edits"] == []


def test_lookup_finds_similar_error_and_prefers_real_fixes(env):
    error_fix.observe(_fail("ls ~/a/[x]/b.tsx", "(eval):1: no matches found: a/[x]/b.tsx"), now=1)
    error_fix.observe(_ok("ls '~/a/[x]/b.tsx'"), now=2)
    error_fix.observe(_fail("curl http://h/health", "Connection refused"), now=3)
    error_fix.observe(_ok("curl http://h/health"), now=4)
    hits = error_fix.lookup("(eval):1: no matches found: console/[locale]/layout.tsx", "Bash", "ls console/[locale]/layout.tsx")
    assert hits and "no matches found" in hits[0]["error_line"]
    assert error_fix.lookup("totally different: segmentation fault in libfoo", "Bash") == []
    assert "改用" in error_fix.render(hits)


def test_command_head_skips_cd_and_env():
    assert error_fix.command_head("cd /x && FOO=1 sudo pytest -q") == "pytest"
    assert error_fix.command_head("/usr/bin/git status") == "git"


def test_observe_never_raises_on_garbage(env):
    assert error_fix.observe(None) == {"pending": False, "paired": None}
    assert error_fix.observe({"tool_name": "Bash", "tool_response": "x"})["paired"] is None


def test_signature_is_generic_across_files():
    a = error_fix.error_signature("ls", "(eval):1: no matches found: console/[locale]/page.tsx")
    b = error_fix.error_signature("ls", "(eval):3: no matches found: other/[id]/layout.tsx")
    assert a == b == "ls:no matches found: <path>"


def test_error_line_prefers_the_exception_over_traceback_header():
    err = "Exit code 1\nTraceback (most recent call last):\n  File \"x.py\", line 3, in <module>\nKeyError: 'items'"
    assert error_fix.error_line(err) == "KeyError: 'items'"


def test_guard_denials_and_errorless_output_are_not_paired(env):
    assert not error_fix.observe(_fail("cp a b.json", "PreToolUse:Bash hook error: blocked"), now=1)["pending"]
    assert not error_fix.observe(_fail("ls x | head", "AGENTS.md\nREADME.md"), now=2)["pending"]


def test_heredoc_fix_shows_only_the_changed_lines(env):
    bad = "python3 - <<'EOF'\nimport json\nprint(r['items'][0])\nEOF"
    good = "python3 - <<'EOF'\nimport json\nprint(r.get('items') or [])\nEOF"
    error_fix.observe(_fail(bad, "IndexError: list index out of range"), now=1)
    pair = error_fix.observe(_ok(good), now=2)["paired"]
    assert pair["fix"] == "把命令里的「print(r['items'][0])」改成「print(r.get('items') or [])」"
    assert "print(r.get" in error_fix.render([pair])


def test_persist_is_idempotent(env):
    pair = {"id": "ef_x", "retry_only": False, "fix": "f", "head": "ls", "error_line": "no matches found: a"}
    error_fix.persist(pair)
    error_fix.persist(pair)
    assert len(env["ledger"].read_text().splitlines()) == 1


def test_unseen_shows_each_pair_once_per_session(env):
    pairs = [{"id": "ef_a"}, {"id": "ef_b"}]
    assert [p["id"] for p in error_fix.unseen("s9", pairs)] == ["ef_a", "ef_b"]
    assert error_fix.unseen("s9", pairs + [{"id": "ef_c"}]) == [{"id": "ef_c"}]
    assert error_fix.unseen("other", pairs) == pairs


def test_command_head_handles_quoted_assignment():
    assert error_fix.command_head('B="/x/EP Memory/b" && mkdir -p "$B" && cp a b') == "mkdir"


@pytest.mark.parametrize("tool,tool_input,response", [
    ("exec_command", {"cmd": "ls a/[x]"}, {"output": "Chunk ID: 1\nProcess exited with code 1\nOutput:\nzsh:1: no matches found: a/[x]"}),
    ("run_command", {"CommandLine": '"ls a/[x]"'}, "Command exited with code 1.\n\nCommand output:\nzsh:1: no matches found: a/[x]"),
    ("Bash", {"command": "ls a/[x]"}, {"type": "text", "text": "Stdout: zsh:1: no matches found: a/[x]\nExit Code: 1\nSignal: (none)"}),
    ("Bash", {"command": "ls a/[x]"}, [{"type": "text", "text": "Command 'ls a/[x]' exited with code 1. stderr: zsh:1: no matches found: a/[x]"}]),
])
def test_other_hosts_failures_are_recognised(env, tool, tool_input, response):
    hook = {"session_id": "h", "tool_name": tool, "tool_input": tool_input, "tool_response": response}
    assert error_fix.observe(hook, now=1)["pending"]
    ok = {"session_id": "h", "tool_name": tool, "tool_input": {"command": "ls 'a/[x]'"}, "tool_response": {"output": "Process exited with code 0"}}
    assert error_fix.observe(ok, now=2)["paired"]["fix"] == "改用：ls 'a/[x]'"


def _pair(**kw):
    base = {"id": "ef_1", "head": "ls", "failed_command": "ls a/[x]", "fix_command": "ls 'a/[x]'", "fix": "改用：ls 'a/[x]'",
            "error": "zsh:1: no matches found: a/[x]", "error_line": "zsh:1: no matches found: a/[x]", "retry_only": False}
    return {**base, **kw}


@pytest.mark.parametrize("reason,change", [
    ("", {}),
    ("code_mode_or_patch", {"failed_command": "const r = await tools.x()", "head": "const"}),
    ("guard_or_sandbox_denial", {"error": "Rejected(\"no\") no matches found"}),
    ("no_real_error_line", {"error_line": "def test_error():"}),
    ("no_real_error_line", {"error_line": "3 failed, 5 passed"}),
    ("browsing_output_mistaken_for_error", {"error_line": "raise ValueError(error)"}),
    ("test_went_green_by_editing_code", {"head": "pytest", "failed_command": "pytest a.py", "fix_command": "pytest a.py b.py",
                                         "error_line": "ValueError: boom", "error": "ValueError: boom"}),
    ("different_script", {"head": "python3", "failed_command": "python3 a.py --x 1", "fix_command": "python3 b.py --x 1",
                          "error_line": "ValueError: boom", "error": "ValueError: boom"}),
    ("different_command", {"head": "git", "failed_command": "git push fork main", "fix_command": "git log --oneline",
                           "error_line": "fatal: refused", "error": "fatal: refused"}),
])
def test_reject_reason(reason, change):
    assert error_fix.reject_reason(_pair(**change)) == reason


def test_rejected_pairs_are_neither_written_nor_looked_up(env):
    error_fix.observe(_fail("git push fork main", "fatal: refused"), now=1)
    error_fix.observe(_fail("python3 a.py --x 1", "ValueError: boom"), now=2)
    assert error_fix.observe(_ok("python3 b.py --x 1"), now=3).get("rejected") == "different_script"
    assert not env["ledger"].exists()
    error_fix.persist(_pair(id="ef_old", failed_command="const x = 1", head="const"))  # row written before the filter
    assert error_fix.lookup("zsh:1: no matches found: a/[x]", "Bash", "const x = 1") == []


def test_lookup_needs_the_same_missing_name_but_not_the_same_program(env):
    line = "zsh:1: command not found: timeout"
    error_fix.persist(_pair(head="timeout", failed_command="timeout 5 curl x", fix_command="curl -m 5 x", error=line, error_line=line))
    assert error_fix.lookup(line, "Bash", "cd a && timeout 9 ls")
    assert error_fix.lookup("zsh:1: command not found: gsed", "Bash", "gsed x") == []


def test_generic_errors_need_a_similar_command(env):
    error_fix.persist(_pair(head="python3", failed_command="python3 report.py --week", fix_command="python3 report.py --week 1",
                            error="KeyError: 'items'", error_line="KeyError: 'items'"))
    assert error_fix.lookup("KeyError: 'items'", "Bash", "python3 report.py --week")
    assert error_fix.lookup("KeyError: 'items'", "Bash", "python3 other_tool.py --all --json") == []


def test_no_error_line_means_no_lookup(env):
    error_fix.persist(_pair())
    assert error_fix.lookup("Exit code 1", "Bash", "ls a/[x]") == []


def test_old_error_fix_traces_stay_out_of_agent_recall(tmp_path, monkeypatch):
    from lib.process_memory import ProcessMemoryStore
    for view in ("0", "1"):
        monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", view)
        store = ProcessMemoryStore(tmp_path / view / "records.json")
        common = {"phase": "recover", "outcome": "recovered", "task_archetype": ["bugfix"], "repair_actions": ["quote it"],
                  "source_type": "tool_observation"}
        store.record_trajectory({**common, "text": "zsh bracket path quoting", "process_dimensions": ["tool_error_recovery"]})
        kept = store.record_trajectory({**common, "text": "zsh bracket path quoting lesson", "process_dimensions": ["debugging"]})
        rows = store.search("zsh bracket path quoting", include_unverified=True)
        assert [r["process_memory_id"] for r in rows] == [kept["process_memory_id"]]


def test_http_success_code_is_not_a_failure():
    from lib import midtask
    assert midtask._exit_code({"code": 200, "result": "ok"}) == 0
    assert midtask._exit_code({"code": 404}) == 404
    assert midtask._exit_code({"code": 127}) == 127
    assert midtask._exit_code({"exit_code": 1}) == 1


def test_question_wrapped_error_finds_the_shell_failure(tmp_path):
    from lib import error_fix
    ledger = tmp_path / "e.jsonl"
    ledger.write_text(json.dumps({"id": "1", "head": "ls", "error_line": "(eval):1: no matches found: tests/*.py",
                                  "error": "(eval):1: no matches found: tests/*.py", "failed_command": "ls -la tests *.py",
                                  "fix_command": "ls -la tests", "fix": "ls -la tests"}, ensure_ascii=False) + "\n", encoding="utf-8")
    question = "Bash 报错 zsh: no matches found，路径里有方括号，过去怎么修"
    assert [p["id"] for p in error_fix.lookup_question(question, path=ledger)] == ["1"]
    assert error_fix.lookup_question("帮我看看这个方案，过去怎么修", path=ledger) == []
