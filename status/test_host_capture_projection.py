"""The hourly host-capture check must be visible in the overview, without ids or paths."""
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep7_projection as ep7  # noqa: E402


def _report(tmp_path, hosts, age_hours=0.0):
    at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = tmp_path / "state" / "host-capture-check.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"status": "attention" if hosts else "ok", "checked_at": at, "hosts": hosts}), encoding="utf-8")


def test_attention_host_is_summarised_without_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(ep7, "state_root", lambda: tmp_path)
    _report(tmp_path, [{"host": "examplehost", "status": "attention", "findings": {
        "untrusted_hooks": ["stop", "session_start"], "mcp_missing": True,
        "uncaptured_sessions": {"count": 3, "oldest": {"session_id": "secret-session-id"}}}},
        {"host": "other", "status": "ok", "findings": {}}])
    out = ep7.host_capture_projection()
    assert out["available"] and out["status"] == "attention" and len(out["hosts"]) == 1
    assert "2 个钩子未被信任" in out["headline"] and "3 个会话没入库" in out["headline"] and "EP 工具注册丢失" in out["headline"]
    assert "secret-session-id" not in json.dumps(out, ensure_ascii=False)


def test_ok_report_and_stale_report(tmp_path, monkeypatch):
    monkeypatch.setattr(ep7, "state_root", lambda: tmp_path)
    _report(tmp_path, [])
    assert ep7.host_capture_projection()["status"] == "ok"
    (tmp_path / "state" / "host-capture-check.json").unlink(); (tmp_path / "state").rmdir()
    _report(tmp_path, [], age_hours=5)
    out = ep7.host_capture_projection()
    assert out["status"] == "unknown" and out["stale"] and out["headline"]


def test_missing_report_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(ep7, "state_root", lambda: tmp_path)
    assert ep7.host_capture_projection()["available"] is False


def _eval_file(root, name, at, questions, anchor_cases, failed):
    groups = {"anchor": {"cases": anchor_cases, "pass": anchor_cases - len(failed), "rate": 0.9, "ci95": [0.8, 1.0]}} if anchor_cases else {
        "dev": {"cases": questions, "pass": questions, "rate": 1.0, "ci95": [0.9, 1.0]}}
    body = {"schema": "ep.memory-eval.result.v1", "kind": "run", "at": at, "label": name, "meta": {},
            "questions": [{"id": f"q-{i}"} for i in range(questions)],
            "summary": {"conclusion": "ok", "anchors_failed": failed,
                        "matrix": {"hit_rate": {"overall": {"cases": questions, "pass": questions, "rate": 1.0, "ci95": [0.9, 1.0]},
                                                "by_group": groups}, "errors": 0}}}
    path = root / "eval" / "memory-golden" / "results" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


def test_anchor_failures_come_from_the_newest_run_that_ran_anchors(tmp_path, monkeypatch):
    ep7._EVAL_FILE_CACHE.clear()
    _eval_file(tmp_path, "20260101T000000", "2026-01-01T00:00:00+00:00", 40, 40, ["a-1", "a-2"])
    _eval_file(tmp_path, "20260102T000000", "2026-01-02T00:00:00+00:00", 150, 0, [])
    _eval_file(tmp_path, "20260103T000000", "2026-01-03T00:00:00+00:00", 2, 2, [])
    out = ep7.eval_projection(tmp_path)
    assert out["anchors_failed"] == ["a-1", "a-2"] and out["anchors_run"]["cases"] == 40


def test_no_anchor_run_reads_as_not_run_rather_than_zero(tmp_path, monkeypatch):
    ep7._EVAL_FILE_CACHE.clear()
    _eval_file(tmp_path, "20260102T000000", "2026-01-02T00:00:00+00:00", 150, 0, [])
    out = ep7.eval_projection(tmp_path)
    assert out["anchors_failed"] == [] and out["anchors_run"] is None
