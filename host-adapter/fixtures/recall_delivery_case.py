"""虚构的召回夹具：legacy 档逐字节快照与 annotate 档单测共用（不含任何真实记忆）。"""
import json

IDS = {
    "direct": "11111111-1111-4111-8111-111111111111",
    "partial": "22222222-2222-4222-8222-222222222222",
    "unrelated": "33333333-3333-4333-8333-333333333333",
    "denied": "44444444-4444-4444-8444-444444444444",
    "duplicate": "55555555-5555-4555-8555-555555555555",
    "long": "66666666-6666-4666-8666-666666666666",
    "superseded_new": "77777777-7777-4777-8777-777777777777",
}

QUERY = "星河小学 智慧教室 报价"

ROWS = [
    {"id": IDS["direct"], "type": "world", "state": "valid", "text": "星河小学智慧教室项目第一版报价为 48 万元。",
     "mentioned_at": "2026-10-01T09:00:00+00:00", "document_id": "doc-a", "chunk_id": "chunk-a",
     "metadata": {"ep_source_authority": "user_stated"}},
    {"id": IDS["partial"], "type": "experience", "state": "valid", "text": "讨论过教室灯光改造的预算拆分。",
     "mentioned_at": "2026-09-01T09:00:00+00:00", "document_id": "doc-b", "chunk_id": "chunk-b",
     "metadata": {"ep_source_authority": "assistant_unconfirmed"}},
    {"id": IDS["unrelated"], "type": "world", "state": "valid", "text": "周末去山里徒步，天气很好。",
     "mentioned_at": "2026-08-01T09:00:00+00:00", "document_id": "doc-c", "chunk_id": "chunk-c",
     "metadata": {"ep_source_authority": "unknown_legacy"}},
    {"id": IDS["denied"], "type": "world", "state": "valid", "text": "星河小学 智慧教室 报价 内部底价。",
     "scope_status": "denied", "document_id": "doc-d", "chunk_id": "chunk-d", "metadata": {}},
    {"id": IDS["duplicate"], "type": "world", "state": "valid", "text": "周末去山里徒步，天气很好。",
     "mentioned_at": "2026-08-02T09:00:00+00:00", "document_id": "doc-e", "chunk_id": "chunk-e",
     "metadata": {"ep_source_authority": "unknown_legacy"}},
    {"id": IDS["long"], "type": "observation", "state": "valid",
     "text": "背景铺垫。" * 300 + "星河小学智慧教室的最终报价调整为 52 万元。" + "收尾说明。" * 50,
     "mentioned_at": "2026-11-01T09:00:00+00:00", "document_id": "doc-f", "chunk_id": "chunk-f",
     "source_memory_ids": [IDS["direct"]], "metadata": {"ep_source_authority": "system_inferred"}},
    {"id": IDS["superseded_new"], "type": "world", "state": "valid", "text": "星河小学智慧教室报价更新为 52 万元。",
     "mentioned_at": "2026-11-02T09:00:00+00:00", "document_id": "doc-g", "chunk_id": "chunk-g",
     "metadata": {"ep_source_authority": "user_stated", "ep_supersedes": IDS["direct"],
                  "ep_supersedes_at": "2026-11-02T09:00:00+00:00",
                  "ep_conflict_with": IDS["partial"]}},
]


def make_api(bodies=None):
    """假的 API：/recall 返回全部行；/memories/<id> 返回单行；记录每次 recall 请求体。"""
    by_id = {row["id"]: row for row in ROWS}

    def api(path, body=None, timeout=None):
        if path.endswith("/memories/recall"):
            if bodies is not None:
                bodies.append(json.loads(json.dumps(body)))
            return {"results": [dict(row) for row in ROWS]}
        if "/chunks/" in path:
            raise KeyError(path)
        mid = path.rsplit("/", 1)[-1]
        if mid in by_id:
            return dict(by_id[mid])
        raise KeyError(path)
    return api


VOLATILE = ("research_id", "source_state_checked_at", "discovery_seconds", "snapshot_at", "seconds")


def stable(value):
    """去掉随机 id 与时间戳，留下可逐字节比较的结构。"""
    if isinstance(value, dict):
        return {k: ("<volatile>" if k in VOLATILE else stable(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value
