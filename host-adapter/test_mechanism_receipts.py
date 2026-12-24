"""Mechanisms whose work is already written in a receipt are counted from there."""
import json
from datetime import datetime, timezone

from lib import mechanism_fires as mf


def test_counts_come_from_the_receipts(tmp_path):
    at = "2026-12-20T00:00:00+00:00"
    rows = [{"at": at, "relevance_judge": {"status": "judged", "dropped": 2}, "one_pass": False, "prompt_scope": None},
            {"at": at, "relevance_judge": {"status": "short_prompt"}},
            {"at": at, "relevance_judge": {"status": "judged", "dropped": 2}, "prompt_origin": "test_probe"},
            {"at": "2026-10-01T00:00:00+00:00", "relevance_judge": {"status": "judged"}}]
    (tmp_path / "query-controller.jsonl").write_text("\n".join(map(json.dumps, rows)))
    (tmp_path / "recall-semantic.jsonl").write_text(json.dumps({"at": at, "bare_command": None, "hook_relevance": {"no_value_ids": []}}))
    got = mf.receipt_rows(30, audit=tmp_path, now=datetime(2026, 12, 24, tzinfo=timezone.utc))
    assert {(r["id"], r["changed_output"], r["n"]) for r in got} == {
        ("hook_relevance_judge", True, 1), ("recall_one_pass", False, 1), ("recall_prompt_scope", False, 1), ("delivery_value", False, 1)}
    out = mf.summarize(30, root=tmp_path / "none", registry_ids=["hook_relevance_judge", "x"], extra_rows=got)
    assert out["by_id"]["hook_relevance_judge"]["changed"] == 1 and out["never_fired"] == ["x"]
