import json

from lib import feature_outcomes


def test_outcome_line_has_no_reason_on_success(tmp_path):
    path = tmp_path / "x" / "o.jsonl"
    feature_outcomes.note("f", True, "ignored", path=str(path))
    feature_outcomes.note("f", False, "not_configured", path=str(path))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["ok"] for r in rows] == [True, False]
    assert "reason" not in rows[0] and rows[1]["reason"] == "not_configured"


def test_never_raises(tmp_path):
    (tmp_path / "file").write_text("")
    feature_outcomes.note("f", False, "r", path=str(tmp_path / "file" / "o.jsonl"))


def test_every_step_with_an_ok_flag_in_a_receipt_is_noted(tmp_path):
    path = tmp_path / "o.jsonl"
    feature_outcomes.note_receipt("recall", {
        "index": {"ok": True}, "resolver": {"ok": False, "reason": "not_configured", "ok_count": 1},
        "counts": {"ok": 3}, "rows": [{"ok": False}]}, path=str(path))
    rows = {r["feature"]: r["ok"] for r in map(json.loads, path.read_text().splitlines())}
    assert rows == {"recall.index": True, "recall.resolver": False}
