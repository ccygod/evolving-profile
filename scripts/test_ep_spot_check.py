"""人工抽检：默认关；分层抽样可复现；页面不含注入全文；判断只追加。数据全为虚构。"""
import importlib.util
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("ep_spot_check", HERE / "ep-spot-check.py")
sc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sc)
import sys  # noqa: E402

sys.path.insert(0, str(HERE))
import ep_trace_reader as reader  # noqa: E402


def injection(cid, host="codex", injected=1, origin="user_direct"):
    items = [{"id": f"mem-{cid}-{i}", "type": "world", "score": 0.9, "injected": True, "status": "injected"} for i in range(injected)]
    items.append({"id": f"mem-{cid}-x", "type": "world", "score": 0.2, "injected": False, "status": "rejected"})
    return {"kind": "injection", "check_id": cid, "at": datetime.now(timezone.utc).isoformat(), "prompt_origin": origin,
            "retrieval_state": {"host_id": host, "candidates": {"total": len(items), "items": items}}}


@pytest.fixture
def state(tmp_path):
    today = datetime.now(timezone.utc).date().isoformat()
    traces = tmp_path / "audit" / "turn-traces"
    traces.mkdir(parents=True)
    rows = [injection(f"c{i:02d}", host="codex" if i < 12 else "claude-desktop", injected=1 if i % 3 else 0) for i in range(20)]
    rows.append(injection("probe1", origin="test_probe"))
    rows.append({"kind": "tool_call", "check_id": "c01", "tool": "user_recall", "returned_count": 5, "source_read_count": 2, "at": rows[0]["at"]})
    (traces / f"{today}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    (tmp_path / "audit" / "prompt-ingress.jsonl").write_text(
        json.dumps({"hook_invocation_id": "c01", "prompt_preview": "虚构的提问摘要"}, ensure_ascii=False) + "\n", encoding="utf-8")
    db = tmp_path / "eval" / "outcome-signals"
    db.mkdir(parents=True)
    conn = sqlite3.connect(db / "signals.sqlite")
    conn.execute("CREATE TABLE signals (check_id TEXT, type TEXT, category TEXT, confidence REAL, rule TEXT)")
    conn.execute("INSERT INTO signals VALUES ('c01','user_correction','dialog',0.9,'r1')")
    conn.commit()
    conn.close()
    return tmp_path


def test_off_by_default(monkeypatch, state, capsys):
    monkeypatch.delenv("EVOLVING_PROFILE_SPOT_CHECK", raising=False)
    assert sc.main(["sample", "--root", str(state)]) == 3
    assert not (state / "eval" / "spot-check").exists()


def test_sample_is_stratified_reproducible_and_excludes_synthetic(monkeypatch, state):
    monkeypatch.setenv("EVOLVING_PROFILE_SPOT_CHECK", "1")
    turns = sc.collect_turns(state, 14, False)
    assert len(turns) == 20 and all(t["check_id"] != "probe1" for t in turns)
    one = sc.stratified_sample(turns, 10, "s")
    two = sc.stratified_sample(turns, 10, "s")
    assert [t["check_id"] for t in one] == [t["check_id"] for t in two] and len(one) == 10
    strata = {(t["host"], bool(t["injected"])) for t in one}
    assert strata == {("codex", True), ("codex", False), ("claude-desktop", True), ("claude-desktop", False)}
    assert len(sc.stratified_sample(turns, 99, "s")) == 20  # N 大于总数时取全部


def test_page_has_preview_injection_reads_and_signals_but_no_injection_text(monkeypatch, state, capsys):
    monkeypatch.setenv("EVOLVING_PROFILE_SPOT_CHECK", "1")
    assert sc.main(["sample", "--n", "20", "--seed", "x", "--root", str(state)]) == 0
    out = capsys.readouterr().out
    assert "虚构的提问摘要" in out and "user_recall" in out and "user_correction" in out and "mem-c01-0" in out
    assert "完整注入" not in out


def test_record_appends_and_skips_judged_turns_next_time(monkeypatch, state, capsys):
    monkeypatch.setenv("EVOLVING_PROFILE_SPOT_CHECK", "1")
    assert sc.main(["record", "c01", "--verdict", "irrelevant", "--note", "无关", "--root", str(state)]) == 0
    assert sc.main(["record", "c02", "--verdict", "missed", "--missed", "漏了某条偏好", "--root", str(state)]) == 0
    lines = (state / "eval" / "spot-check" / "judgments.jsonl").read_text().splitlines()
    assert [json.loads(l)["verdict"] for l in lines] == ["irrelevant", "missed"]
    assert oct((state / "eval" / "spot-check" / "judgments.jsonl").stat().st_mode & 0o777) == "0o600"
    capsys.readouterr()
    turns = [t for t in sc.collect_turns(state, 14, False) if t["check_id"] not in {j["check_id"] for j in sc.judgments(state)}]
    assert len(turns) == 18
    sc.main(["status", "--root", str(state)])
    assert json.loads(capsys.readouterr().out)["judged"] == 2


def test_invalid_verdicts_rejected(monkeypatch, state):
    with pytest.raises(ValueError):
        sc.record("c1", "great", root=state)
    with pytest.raises(ValueError):
        sc.record("c1", "missed", root=state)  # 没写漏了什么


def test_state_paths_cover_spot_check_dir():
    spec = importlib.util.spec_from_file_location("ep7_state_paths", HERE / "ep7_state_paths.py")
    ep7 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ep7)
    assert ep7.is_backed_up("eval/spot-check/judgments.jsonl") and "eval/spot-check" in ep7.PROTECTED
