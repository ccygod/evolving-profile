"""When the health watch stops, somebody has to say so."""
import os

from v6.health_watch_alive import check

NOW = 1_800_000_000.0


def _result(root, age):
    path = root / "control-plane" / "health-alerts.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}")
    os.utime(path, (NOW - age, NOW - age))


def test_fresh_result_is_quiet(tmp_path):
    _result(tmp_path, 600)
    sent = []
    assert check(tmp_path, now=NOW, send=sent.append)["status"] == "ok" and not sent


def test_one_stale_run_after_wake_is_not_reported_the_second_is_once(tmp_path):
    _result(tmp_path, 3 * 3600)
    sent = []
    send = lambda m: sent.append(m) or True  # noqa: E731
    assert check(tmp_path, now=NOW, send=send)["status"] == "ok"
    assert check(tmp_path, now=NOW + 1800, send=send)["status"] == "stopped"
    assert check(tmp_path, now=NOW + 3600, send=send)["status"] == "stopped"
    assert len(sent) == 1 and "3.5 hours" in sent[0]


def test_recovery_resets_and_a_missing_result_counts_as_stopped(tmp_path):
    send = lambda m: True  # noqa: E731
    check(tmp_path, now=NOW, send=send)
    assert check(tmp_path, now=NOW, send=send)["status"] == "stopped"
    _result(tmp_path, 60)
    assert check(tmp_path, now=NOW, send=send) == {"status": "ok", "age_hours": 0.0, "stale_runs": 0}
