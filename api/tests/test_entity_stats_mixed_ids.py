"""Entity ids reach the post-commit stats flush as str or UUID; both forms are the same entity."""

import asyncio
import uuid
from contextlib import asynccontextmanager

from evolving_profile_api.engine import entity_resolver as er

A, B = sorted(uuid.uuid4() for _ in range(2))


def test_pairs_accept_mixed_id_types_and_skip_the_same_entity():
    assert list(er._canonical_cooccurrence_pairs([B, str(A), str(B)])) == [(str(A), str(B))] * 2


def test_flush_sorts_and_merges_mixed_id_types(monkeypatch):
    calls = []

    class Conn:
        async def executemany(self, _sql, rows):
            calls.append(rows)

    @asynccontextmanager
    async def acquire(_pool):
        yield Conn()

    monkeypatch.setattr(er, "acquire_with_retry", acquire)
    resolver = er.EntityResolver.__new__(er.EntityResolver)
    resolver.pool = object()

    async def run():
        key = resolver._task_key()
        resolver._pending_stats = {key: [er._EntityStat(i, None) for i in (B, str(A), str(B))]}
        resolver._pending_cooccurrences = {key: [er._CooccurrencePair(str(A), B, None), er._CooccurrencePair(A, str(B), None)]}
        await resolver.flush_pending_stats()

    asyncio.run(run())
    assert calls[0] == [(str(A), 1, None), (str(B), 2, None)]
    assert [row[:3] for row in calls[1]] == [(str(A), str(B), 2)]
