"""随机抽审：确定性、约 5%、只记编号与置信依据、重复执行不重复入队、默认关、不改轨迹。数据全为虚构。"""
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SPEC = importlib.util.spec_from_file_location("ep_random_audit", HERE / "ep-random-audit.py")
ra = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ra)


def make_state(tmp_path, n=2000):
    traces = tmp_path / "audit" / "turn-traces"
    traces.mkdir(parents=True)
    rows = []
    for i in range(n):
        items = [{"id": f"m{i}", "type": "world", "score": 0.95, "injected": True, "status": "injected"},
                 {"id": f"low{i}", "type": "world", "score": 0.3, "injected": True},
                 {"id": f"rej{i}", "type": "world", "score": 0.99, "injected": False, "status": "rejected", "filter_reason": "无关"}]
        rows.append({"kind": "injection", "check_id": f"c{i}", "at": "2026-12-17T00:00:00+00:00",
                     "retrieval_state": {"host_id": "codex", "policy": {"v": 1}, "candidates": {"items": items}}})
    rows.append({"kind": "tool_call", "tool": "user_recall", "check_id": "t1", "at": "x",
                 "retrieval_state": {"host_id": "codex", "candidates": {"items": [{"id": "r1", "returned": True, "score": 0.9, "type": "world"}]}}})
    today = datetime.now(timezone.utc).date().isoformat()
    path = traces / f"{today}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_only_injected_or_returned_high_confidence_candidates_are_eligible(tmp_path):
    make_state(tmp_path, n=50)
    result = ra.plan(tmp_path, 14, 1.0, 0.8, "s")
    ids = {e["candidate_id"] for e in result["new"]}
    assert result["eligible"] == 51 and "r1" in ids and not any(i.startswith(("low", "rej")) for i in ids)


def test_rate_is_about_five_percent_and_deterministic(tmp_path):
    make_state(tmp_path)
    one, two = ra.plan(tmp_path, 14, 0.05, 0.8, "s"), ra.plan(tmp_path, 14, 0.05, 0.8, "s")
    assert [e["candidate_id"] for e in one["new"]] == [e["candidate_id"] for e in two["new"]]
    assert 0.03 <= one["observed_rate"] <= 0.07
    other = ra.plan(tmp_path, 14, 0.05, 0.8, "another-seed")
    assert [e["candidate_id"] for e in other["new"]] != [e["candidate_id"] for e in one["new"]]


def test_dry_run_writes_nothing_and_apply_needs_the_switch(tmp_path, monkeypatch, capsys):
    trace = make_state(tmp_path, n=300)
    before = trace.read_bytes()
    monkeypatch.delenv("EVOLVING_PROFILE_RANDOM_AUDIT", raising=False)
    assert ra.main(["plan", "--root", str(tmp_path)]) == 0
    assert not ra.queue_path(tmp_path).exists()
    assert ra.main(["plan", "--apply", "--root", str(tmp_path)]) == 3 and not ra.queue_path(tmp_path).exists()
    assert trace.read_bytes() == before


def test_apply_appends_ids_and_basis_only_and_is_idempotent(tmp_path, monkeypatch, capsys):
    trace = make_state(tmp_path, n=1000)
    before = trace.read_bytes()
    monkeypatch.setenv("EVOLVING_PROFILE_RANDOM_AUDIT", "1")
    assert ra.main(["plan", "--apply", "--root", str(tmp_path)]) == 0
    first = [json.loads(l) for l in ra.queue_path(tmp_path).read_text().splitlines()]
    assert first and all(set(e["basis"]) <= {"score", "type", "source", "status", "filter_reason"} for e in first)
    assert all("content" not in e and "text" not in e for e in first)
    assert oct(ra.queue_path(tmp_path).stat().st_mode & 0o777) == "0o600"
    assert ra.main(["plan", "--apply", "--root", str(tmp_path)]) == 0
    assert len(ra.queue_path(tmp_path).read_text().splitlines()) == len(first)  # 第二次不重复入队
    assert trace.read_bytes() == before
    capsys.readouterr()
    ra.main(["status", "--root", str(tmp_path)])
    assert json.loads(capsys.readouterr().out)["queued"] == len(first)
