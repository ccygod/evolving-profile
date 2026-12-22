"""An optional step that fails on every try for days must raise an alert, although no single failure is an error."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch_never", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)
NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)


def _write(path, rows):
    rows = sorted(rows, key=lambda r: r["at"])
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _tries(name, n, *, hours=48, ok=(), **extra):
    return [{"at": (NOW - timedelta(hours=hours * (n - i) / n)).isoformat(), "feature": name, "ok": i in ok,
             "reason": "not_configured", **extra} for i in range(n)]


def _check(tmp_path, rows, usage=()):
    return hw.check_never_succeeds(_write(tmp_path / "o.jsonl", rows), _write(tmp_path / "u.jsonl", list(usage)), NOW.timestamp())


def test_days_without_one_success_alert_with_the_reason(tmp_path):
    res = _check(tmp_path, _tries("a", 20))
    assert [a["id"] for a in res["alerts"]] == ["never_succeeds:a"] and "not_configured" in res["alerts"][0]["message"]


def test_one_success_few_tries_short_span_or_test_rows_are_quiet(tmp_path):
    rows = (_tries("one_ok", 20, ok=(3,)) + _tries("few", 5) + _tries("today_only", 40, hours=5)
            + _tries("eval", 40, synthetic="eval"))
    assert _check(tmp_path, rows)["alerts"] == []


def test_model_caller_that_always_fails(tmp_path):
    usage = [{"at": r["at"], "caller": "judge", "status": "error"} for r in _tries("x", 20)]
    assert [a["id"] for a in _check(tmp_path, [], usage)["alerts"]] == ["never_succeeds:model calls of judge"]


def test_no_files_yet(tmp_path):
    assert hw.check_never_succeeds(tmp_path / "a", tmp_path / "b")["status"] == "ok"
