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
