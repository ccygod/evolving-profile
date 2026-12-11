import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evidence_workspace import search
from lib.source_role_rank import rerank_by_source_role, source_role

UID = {name: str(uuid.uuid5(uuid.NAMESPACE_DNS, name)) for name in ("assistant", "user", "legacy", "plain", "projection")}


def row(name, final, metadata=None, text="body"):
    return {"id": UID[name], "text": text, "metadata": metadata or {}, "scores": {"final": final}}


def test_role_comes_from_source_role_with_legacy_assistant_markers_only_as_fallback():
    assert source_role(row("user", 1, {"source_role": "user"})) == "user"
    assert source_role(row("projection", 1, {"source_role": "inferred_projection"})) == "inferred_projection"
    assert source_role(row("legacy", 1, {"trust_level": "assistant_unconfirmed"})) == "assistant"
    assert source_role(row("legacy", 1, text="Assistant statement (not user-confirmed): done")) == "assistant"
    # A recorded role wins over text that merely looks like an assistant report.
    assert source_role(row("user", 1, {"source_role": "user"}, text="Assistant statement (not user-confirmed): x")) == "user"
    assert source_role(row("plain", 1)) is None
    assert source_role(row("plain", 1, {"source_role": "tool"})) is None


def test_user_statement_passes_an_equally_relevant_assistant_report_but_not_a_clearly_better_one():
    close = [row("assistant", 1.00, {"source_role": "assistant"}), row("user", 0.97, {"source_role": "user"})]
    assert [r["id"] for r in rerank_by_source_role(close)] == [UID["user"], UID["assistant"]]
    far = [row("assistant", 1.00, {"source_role": "assistant"}), row("user", 0.80, {"source_role": "user"})]
    assert [r["id"] for r in rerank_by_source_role(far)] == [UID["assistant"], UID["user"]]


def test_unattributed_rows_keep_upstream_order_and_missing_scores_fall_back_to_rank():
    rows = [row("plain", 0.9), row("legacy", 0.9), row("projection", 0.9)]
    assert [r["id"] for r in rerank_by_source_role(rows)] == [r["id"] for r in rows]
    unscored = [{"id": UID["plain"], "metadata": {}}, {"id": UID["user"], "metadata": {"source_role": "user"}}]
    assert [r["id"] for r in rerank_by_source_role(unscored)] == [UID["plain"], UID["user"]]


def test_online_search_role_order_is_opt_in(tmp_path, monkeypatch):
    upstream = [row("assistant", 1.00, {"source_role": "assistant"}), row("plain", 0.99), row("user", 0.97, {"source_role": "user"})]

    def api(path, body=None, timeout=8):
        if path.endswith("/memories/recall"):
            return {"results": upstream}
        mid = path.rsplit("/", 1)[-1]
        return {"id": mid, "state": "valid", "text": "body", "metadata": {}}

    monkeypatch.delenv("EVOLVING_PROFILE_SOURCE_ROLE_RANK", raising=False)
    search("bank", "question", api, tmp_path)
    state = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert state["memory_ids"] == [UID["assistant"], UID["plain"], UID["user"]]  # default: upstream order
    assert state["facet_receipts"][0]["source_role_rank"] is False

    monkeypatch.setenv("EVOLVING_PROFILE_SOURCE_ROLE_RANK", "1")
    for path in tmp_path.glob("*.json"):
        path.unlink()
    search("bank", "question", api, tmp_path)
    state = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert state["memory_ids"] == [UID["user"], UID["plain"], UID["assistant"]]
    assert state["facet_receipts"][0]["source_role_rank"] is True
