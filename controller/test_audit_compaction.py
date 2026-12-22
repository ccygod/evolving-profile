import json

import controller as c


def event(rejected, other=None):
    return {"event": "recall", "execution_id": "e1",
            "relevance_admission": {"rejected_items": rejected, "deferred_items": [], "rejected_count": len(rejected)},
            "pipeline_stages": {"controller_admission": {"rejected_items": other if other is not None else list(rejected),
                                                         "deferred_items": []}}}


def test_shared_lists_are_stored_once_and_read_back_unchanged(tmp_path):
    original = event([{"id": "a", "text": "长" * 200}])
    path = tmp_path / "audit.jsonl"
    c.append_jsonl(path, c.compact_audit_event(original))
    stored = json.loads(path.read_text())
    assert "rejected_items" not in stored["relevance_admission"]
    assert c.recent_jsonl(path) == [original]
    assert "rejected_items" in original["relevance_admission"]     # the live event is not changed


def test_different_lists_and_old_rows_are_kept_as_they_are():
    different = event([{"id": "a"}], [{"id": "b"}])
    assert c.compact_audit_event(different) == different
    old = event([{"id": "a"}])
    assert c.expand_audit_event(old) == old
