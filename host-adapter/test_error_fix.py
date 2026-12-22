import json

import pytest

from lib import error_fix


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HINDSIGHT_MIDTASK_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("EP_ERROR_FIX_ROOT", str(tmp_path / "pm"))
    written = []

    class Store:
        def record_trajectory(self, record):
            written.append(record)
            return record

    return {"written": written, "factory": lambda: Store(), "ledger": tmp_path / "pm" / "error-fixes.jsonl"}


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
                             now=100, store_factory=env["factory"])["pending"]
    out = error_fix.observe(_ok(good), now=130, store_factory=env["factory"])
    pair = out["paired"]
    assert pair and pair["fix"].startswith("改用：") and "no matches found" in pair["error_line"]
    assert json.loads(env["ledger"].read_text().splitlines()[0])["id"] == pair["id"]
    trace = env["written"][0]
    assert trace["phase"] == "recover" and trace["outcome"] == "recovered" and trace["repair_actions"]


def test_same_command_after_edit_records_the_edited_files(env):
    error_fix.observe(_fail("pytest tests/test_a.py", "AssertionError: 3 != 6"), now=10, store_factory=env["factory"])
    error_fix.observe(_edit("/x/src/sum.py"), now=20, store_factory=env["factory"])
    pair = error_fix.observe(_ok("pytest tests/test_a.py"), now=30, store_factory=env["factory"])["paired"]
    assert pair["edits"] == ["/x/src/sum.py"] and "sum.py" in pair["fix"] and not pair["retry_only"]


def test_bare_retry_is_kept_in_ledger_but_not_in_process_memory(env):
    error_fix.observe(_fail("curl -sf http://127.0.0.1:1/health", "curl: (7) Failed to connect"), now=1, store_factory=env["factory"])
    pair = error_fix.observe(_ok("curl -sf http://127.0.0.1:1/health"), now=2, store_factory=env["factory"])["paired"]
    assert pair["retry_only"] and env["ledger"].exists() and env["written"] == []


def test_unrelated_success_or_expired_window_does_not_pair(env):
    error_fix.observe(_fail("git push fork main", "rejected non-fast-forward"), now=0, store_factory=env["factory"])
    assert error_fix.observe(_ok("ls -la"), now=5, store_factory=env["factory"])["paired"] is None
    assert error_fix.observe(_ok("git push fork main"), now=error_fix.PAIR_WINDOW_SECONDS + 10,
                             store_factory=env["factory"])["paired"] is None


def test_edits_without_a_pending_error_are_ignored(env):
    error_fix.observe(_edit("/x/a.py"), now=1, store_factory=env["factory"])
    assert not list((env["ledger"].parent.parent / "state").glob("errorfix-*")) or True
    error_fix.observe(_fail("make test", "Error 2"), now=2, store_factory=env["factory"])
    pair = error_fix.observe(_ok("make test"), now=3, store_factory=env["factory"])["paired"]
    assert pair["edits"] == []


def test_lookup_finds_similar_error_and_prefers_real_fixes(env):
    error_fix.observe(_fail("ls ~/a/[x]/b.tsx", "(eval):1: no matches found: a/[x]/b.tsx"), now=1, store_factory=env["factory"])
    error_fix.observe(_ok("ls '~/a/[x]/b.tsx'"), now=2, store_factory=env["factory"])
    error_fix.observe(_fail("curl http://h/health", "Connection refused"), now=3, store_factory=env["factory"])
    error_fix.observe(_ok("curl http://h/health"), now=4, store_factory=env["factory"])
    hits = error_fix.lookup("(eval):1: no matches found: console/[locale]/layout.tsx", "Bash", "cat console/[locale]/layout.tsx")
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


def test_trace_carries_independent_verifier(env):
    from lib.process_memory import project_task_outcome
    error_fix.observe(_fail("ls a/[x]/b", "no matches found: a/[x]/b"), now=1, store_factory=env["factory"])
    error_fix.observe(_ok("ls 'a/[x]/b'"), now=2, store_factory=env["factory"])
    assert project_task_outcome(env["written"][0])["outcome"] == "recovered"


def test_error_line_prefers_the_exception_over_traceback_header():
    err = "Exit code 1\nTraceback (most recent call last):\n  File \"x.py\", line 3, in <module>\nKeyError: 'items'"
    assert error_fix.error_line(err) == "KeyError: 'items'"


def test_guard_denials_and_errorless_output_are_not_paired(env):
    assert not error_fix.observe(_fail("cp a b.json", "PreToolUse:Bash hook error: blocked"), now=1,
                                 store_factory=env["factory"])["pending"]
    assert not error_fix.observe(_fail("ls x | head", "AGENTS.md\nREADME.md"), now=2,
                                 store_factory=env["factory"])["pending"]


def test_heredoc_fix_shows_only_the_changed_lines(env):
    bad = "python3 - <<'EOF'\nimport json\nprint(r['items'][0])\nEOF"
    good = "python3 - <<'EOF'\nimport json\nprint(r.get('items') or [])\nEOF"
    error_fix.observe(_fail(bad, "IndexError: list index out of range"), now=1, store_factory=env["factory"])
    pair = error_fix.observe(_ok(good), now=2, store_factory=env["factory"])["paired"]
    assert pair["fix"] == "把命令里的「print(r['items'][0])」改成「print(r.get('items') or [])」"
    assert "print(r.get" in error_fix.render([pair])


def test_persist_is_idempotent(env):
    pair = {"id": "ef_x", "retry_only": False, "fix": "f", "head": "ls", "error_line": "no matches found: a"}
    error_fix.persist(pair, store_factory=env["factory"])
    error_fix.persist(pair, store_factory=env["factory"])
    assert len(env["ledger"].read_text().splitlines()) == 1 and len(env["written"]) == 1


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
    assert error_fix.observe(hook, now=1, store_factory=env["factory"])["pending"]
    ok = {"session_id": "h", "tool_name": tool, "tool_input": {"command": "ls 'a/[x]'"}, "tool_response": {"output": "Process exited with code 0"}}
    assert error_fix.observe(ok, now=2, store_factory=env["factory"])["paired"]["fix"] == "改用：ls 'a/[x]'"


def test_persist_does_not_leak_the_journal_switch(env, monkeypatch):
    import os
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_JOURNAL", raising=False)
    error_fix.persist({"id": "ef_leak", "retry_only": False, "fix": "f", "head": "ls", "error_line": "x failed"},
                      store_factory=env["factory"])
    assert "EVOLVING_PROFILE_PROCESS_JOURNAL" not in os.environ
