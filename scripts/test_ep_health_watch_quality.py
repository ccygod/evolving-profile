"""Health watch: things that succeed and still do nothing (empty recalls, dead lanes, heavy writes, a sliding knowledge base)."""
import datetime as dt
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)

NOW = 1_800_000_000.0
HOUR = 3600


def ids(out):
    return [a["id"] for a in out["alerts"]]


def recall(found, returned, **more):
    return {"client": "codex-hook", "prompt_origin": "user_direct", "result_count": returned,
            "relevance_admission": {"candidate_count": found}, **more}


def test_recalls_that_refuse_everything_are_reported(tmp_path):
    log = tmp_path / "none.log"
    good, empty = [recall(30, 3)] * 14, [recall(30, 0)] * 8
    out = hw.check_recall_yield(good + empty, log, NOW)
    assert ids(out) == ["recall_yield:empty"]
    assert out["details"]["empty_24h"] == 8
    # few candidates, probes, reused answers and other clients say nothing about the gate
    noise = [recall(3, 0), recall(30, 0, prompt_origin="test_probe"), recall(None, 0), recall(30, 0, client="mcp")] * 10
    assert ids(hw.check_recall_yield(good * 2 + empty[:2] + noise, log, NOW)) == []
    assert ids(hw.check_recall_yield(empty, log, NOW)) == []  # too few to judge


def test_a_lane_that_keeps_failing_is_reported(tmp_path):
    log = tmp_path / "c.log"
    stamp = lambda h: dt.datetime.fromtimestamp(NOW - h * HOUR).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
    line = ",000 optional recall lane database_lanes failed: QueryCanceled: timeout\n"
    log.write_text("".join(stamp(h) + line for h in (40, 30, 5, 4, 3, 2)))
    assert ids(hw.check_recall_yield([], log, NOW)) == []
    log.write_text("".join(stamp(h) + line for h in (30, 5, 4, 3, 2, 1)))
    assert ids(hw.check_recall_yield([], log, NOW)) == ["recall_yield:lane:database_lanes"]


def test_database_write_rate_needs_a_span_and_survives_a_reset():
    def after(samples):
        return {"checks": {"database_writes": {"details": {"samples": samples}}}}
    first = hw.check_database_writes(None, {}, {"temp": 1e12, "wal": 1e11}, NOW)
    assert first["alerts"] == [] and len(first["details"]["samples"]) == 1
    start = [{"ts": NOW, "temp": 1e12, "wal": 1e11}]
    assert ids(hw.check_database_writes(None, after(start), {"temp": 1.02e12, "wal": 1e11}, NOW + 2 * HOUR)) == []
    out = hw.check_database_writes(None, after(start), {"temp": 1.03e12, "wal": 1.01e11}, NOW + 12 * HOUR)
    assert ids(out) == ["database_writes:temp"] and out["details"]["gb_per_day"] == {"temp": 60.0, "wal": 2.0}
    reset = hw.check_database_writes(None, after(start), {"temp": 5e9, "wal": 1.01e11}, NOW + 12 * HOUR)
    assert reset["alerts"] == [] and len(reset["details"]["samples"]) == 1


def test_knowledge_base_slide_stale_run_and_unfixed_defects(tmp_path):
    at = lambda days: dt.datetime.fromtimestamp(NOW - days * 86400, dt.timezone.utc).isoformat()  # noqa: E731
    assert hw.check_knowledge_base(tmp_path, NOW)["details"] == {"present": False}
    (tmp_path / "config.json").write_text("{}")
    runs = tmp_path / "golden-results.jsonl"
    row = lambda days, first: json.dumps({"at": at(days), "cases": 44, "hit_at_1": first}) + "\n"  # noqa: E731
    runs.write_text(row(2, 0.75) + row(1, 0.727))
    assert ids(hw.check_knowledge_base(tmp_path, NOW)) == []
    runs.write_text(row(6, 0.75) + row(5, 0.659))  # what 2026-12-20 looked like: top 3 unchanged, four first places gone
    (tmp_path / "friction-cache.json").write_text(json.dumps({"value": {"tool_defects": [{"id": "n-1", "at": at(9)}, {"id": "n-2", "at": at(1)}]}}))
    (tmp_path / "auto-reflect-state.json").write_text(json.dumps({"last_check_at": at(4)}))
    out = hw.check_knowledge_base(tmp_path, NOW)
    assert ids(out) == ["knowledge_base:golden_fell", "knowledge_base:golden_stale", "knowledge_base:tool_defects", "knowledge_base:review_stopped"]
    assert "n-1" in out["alerts"][2]["message"] and "n-2" not in out["alerts"][2]["message"]


def test_a_step_that_keeps_failing_quietly_is_reported(tmp_path):
    log = tmp_path / "quiet-failures.jsonl"

    def row(hours, where, **more):
        at = dt.datetime.fromtimestamp(NOW - hours * HOUR, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return json.dumps({"at": at, "where": where, "error": "KeyError", "raised_at": "x.py:7", **more}) + "\n"

    assert ids(hw.check_quiet_failures(log, NOW)) == []  # nothing recorded yet
    log.write_text("".join([row(30, "recall.main")] * 9 + [row(5, "recall.main")] * 4 + [row(4, "probe", synthetic="hook_probe")] * 9))
    out = hw.check_quiet_failures(log, NOW)
    assert ids(out) == [] and out["details"]["places"]["recall.main"]["count"] == 4
    with log.open("a") as handle:
        handle.write(row(1, "recall.main"))
    out = hw.check_quiet_failures(log, NOW)
    assert ids(out) == ["quiet_failures:recall.main"] and "KeyError at x.py:7" in out["alerts"][0]["message"]
