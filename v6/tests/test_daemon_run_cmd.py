"""Scheduled jobs report a budget pause as a pause and keep the real cause of a failure."""

import sys

import pytest

from v6.daemon import _run_cmd


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_ex_tempfail_is_a_budget_pause_not_an_error():
    out = _run_cmd(_py("import sys; sys.stderr.write('paused\\n'); sys.exit(75)"))
    assert out["status"] == "paused_budget"


def test_escaped_budget_paused_exception_is_a_budget_pause():
    code = (
        "class BudgetPaused(RuntimeError): pass\n"
        "raise BudgetPaused('daily token budget hard_cap')\n"
    )
    out = _run_cmd(_py(code))
    assert out["status"] == "paused_budget"


def test_failure_detail_leads_with_the_exception_line():
    code = "\n".join(
        ["import sys", "for i in range(40): sys.stderr.write('  File frame %d, line %d\\n' % (i, i))",
         "raise TimeoutError('The read operation timed out')"]
    )
    with pytest.raises(RuntimeError) as info:
        _run_cmd(_py(code))
    # The scheduler keeps only the first 200 characters of the message.
    assert "TimeoutError: The read operation timed out" in str(info.value)[:200]


def test_success_still_parses_the_last_json_line():
    out = _run_cmd(_py("print('noise'); print('{\"status\": \"published\"}')"))
    assert out["status"] == "published"


def test_switch_file_reaches_children_without_overriding_the_environment(tmp_path, monkeypatch):
    import v6.daemon as daemon

    (tmp_path / "config").mkdir()
    switch_file = tmp_path / "config" / "switches.env"
    switch_file.write_text("EP_FORWARD_INTENTS=1\nEP_PROACTIVE_MODE=shadow\nEP_API_KEY=nope\n", encoding="utf-8")
    monkeypatch.delenv("EVOLVING_PROFILE_SWITCH_FILE", raising=False)
    monkeypatch.delenv("EP_FORWARD_INTENTS", raising=False)
    monkeypatch.setenv("EP_PROACTIVE_MODE", "off")
    monkeypatch.setattr(daemon, "_SWITCHES", None)
    status = daemon.enable_switch_file(tmp_path)
    try:
        assert status == {"status": "enabled", "path": str(switch_file)}
        code = "import os, json; print(json.dumps([os.environ.get(k) for k in ('EP_FORWARD_INTENTS', 'EP_PROACTIVE_MODE', 'EP_API_KEY', 'EP_JOB')]))"
        out = daemon._run_cmd(_py(code), env={"EP_JOB": "x"})
        assert out["tail"] == '["1", "off", null, "x"]'  # a JSON list is not a status line, so it comes back as tail
        # re-read at every spawn: a later `ep switch set` reaches the next run without a restart
        switch_file.write_text("EP_FORWARD_INTENTS=0\n", encoding="utf-8")
        assert daemon._run_cmd(_py(code))["tail"] == '["0", "off", null, null]'
        # the daemon's own environment is untouched
        import os
        assert "EP_FORWARD_INTENTS" not in os.environ
    finally:
        monkeypatch.setattr(daemon, "_SWITCHES", None)


def test_children_are_untouched_when_the_switch_file_is_not_enabled(monkeypatch):
    import v6.daemon as daemon

    monkeypatch.setattr(daemon, "_SWITCHES", None)
    assert daemon._child_env(None) is None
