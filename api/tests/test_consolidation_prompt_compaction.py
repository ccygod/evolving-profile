"""The consolidation prompt states shared details once and drops nothing else."""
import json

from evolving_profile_api.engine.consolidation.consolidator import _compact_observations_json

CONTEXT = "说话者：用户与智能体在本地客户端中的会话，由事件账本自动捕获，未经人工筛选。"


def _observations():
    return [
        {
            "id": f"o{i}", "text": f"观察 {i}", "proof_count": 1,
            "occurred_start": "2026-11-20T00:00:00.040000+00:00", "occurred_end": "2026-11-20T00:00:00.040000+00:00",
            "source_memories": [{"text": f"事实 {i}", "context": CONTEXT, "mentioned_at": "2026-11-21T01:46:23.040000+00:00"}],
        }
        for i in range(3)
    ]


def test_shared_context_once_and_every_text_kept():
    observations = _observations()
    text = _compact_observations_json(observations)
    assert text.count(CONTEXT) == 1
    body, shared = text.split("\n\nShared `context` values, referenced above by key:\n")
    parsed, contexts = json.loads(body), json.loads(shared)
    assert [o["text"] for o in parsed] == ["观察 0", "观察 1", "观察 2"]
    assert contexts[parsed[1]["source_memories"][0]["context"]] == CONTEXT
    assert parsed[0]["occurred_start"] == "2026-11-20T00:00:00+00:00" and "occurred_end" not in parsed[0]
    assert observations == _observations()  # the caller's data is untouched


def test_unique_context_and_real_ranges_stay_in_place():
    text = _compact_observations_json([
        {"id": "o", "text": "t", "proof_count": 1, "occurred_start": "2026-01-01", "occurred_end": "2026-02-01",
         "source_memories": [{"text": "f", "context": CONTEXT}]}])
    item = json.loads(text)[0]
    assert item["occurred_end"] == "2026-02-01" and item["source_memories"][0]["context"] == CONTEXT
