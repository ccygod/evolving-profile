"""One name in several spellings resolves to one entity; names that only look alike stay apart."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from evolving_profile_api.engine.entity_name_key import entity_name_key
from evolving_profile_api.engine.entity_resolver import EntityResolver

NOW = datetime(2026, 12, 1, tzinfo=UTC)

SAME = [
    ("CodexBridge", "codex_bridge"),
    ("Codex bridge", "codexbridge"),
    ("ppt-master", "PPT Master"),
    ("Wi\u2011Fi 7", "WiFi 7"),
    ("示例 平台", "示例平台"),
    ("3D 模型", "3D模型"),
    ("ＡＢＣＤ 平台", "abcd平台"),
    ("GPT-6 mini", "gpt6 mini"),
]
DIFFERENT = [
    ("V14", "V1.4"),
    ("C:", "C++"),
    ("1X", "1+X"),
    ("09", "0.9"),
    ("v11", "v1-1"),
    ("version 11", "version 1-1"),
    (".docx", "docx"),
    ("--json", "JSON"),
    ("/health", "health"),
    ("OpenClaw", ".openclaw"),
    ("人工智能", "人工智能＋"),
    ("run()", "run"),
    ("a b", "ab"),  # too short to be evidence
]


@pytest.mark.parametrize("a,b", SAME)
def test_spellings_of_one_name_share_a_key(a, b):
    assert entity_name_key(a) is not None
    assert entity_name_key(a) == entity_name_key(b)


@pytest.mark.parametrize("a,b", DIFFERENT)
def test_names_that_only_look_alike_do_not_share_a_key(a, b):
    ka, kb = entity_name_key(a), entity_name_key(b)
    assert ka is None or kb is None or ka != kb


def _resolver(**kwargs) -> EntityResolver:
    async def insert(conn, table, bank_id, names, dates, kinds):
        return {n.lower(): f"new:{n}" for n in names}

    ops = SimpleNamespace(bulk_insert_entities=insert, fetch_missing_entity_ids=AsyncMock(return_value=[]))
    return EntityResolver(pool=SimpleNamespace(ops=ops), entity_lookup="trigram", **kwargs)


def _row(name, mentions=1):
    return (f"id:{name}", name, {}, None, mentions)


async def _resolve(names, rows, *, labels=None, **mention):
    resolver = _resolver()
    taxonomy = resolver._build_labels_lookup(labels)
    from evolving_profile_api.engine.retain.entity_labels import parse_entity_labels

    resolved = await resolver._resolve_from_candidates(
        conn=AsyncMock(),
        bank_id="bank-1",
        entities_data=[{"text": n, "event_date": NOW, **mention} for n in names],
        unit_event_date=NOW,
        all_candidates={n: list(rows) for n in names},
        cooccurrence_map={},
        taxonomy_lookup=taxonomy,
        labels_cfg=parse_entity_labels(labels),
    )
    return [r.canonical_name for r in resolved]


@pytest.mark.asyncio
@pytest.mark.parametrize("a,b", SAME)
async def test_a_new_spelling_reuses_the_existing_entity(a, b):
    assert await _resolve([a], [_row("无关条目"), _row(b)]) == [b]


@pytest.mark.asyncio
@pytest.mark.parametrize("a,b", DIFFERENT)
@pytest.mark.parametrize("flip", [False, True])
async def test_each_lookalike_keeps_its_own_entity(a, b, flip):
    rows = [_row(a, 1), _row(b, 500)]
    assert await _resolve([a, b], rows[::-1] if flip else rows) == [a, b]


@pytest.mark.asyncio
async def test_most_mentioned_spelling_wins_whatever_the_row_order():
    rows = [_row("codex_bridge", 3), _row("CodexBridge", 19), _row("codex-bridge", 2)]
    assert await _resolve(["Codex bridge"], rows) == ["CodexBridge"]
    assert await _resolve(["Codex bridge"], rows[::-1]) == ["CodexBridge"]


@pytest.mark.asyncio
async def test_literal_names_are_not_folded():
    assert await _resolve(["Codex bridge"], [_row("CodexBridge", 19)], resolve=False) == ["Codex bridge"]


@pytest.mark.asyncio
async def test_labels_are_neither_folded_nor_a_target():
    labels = [{"key": "topic", "type": "value", "values": [{"value": "deep-work"}, {"value": "deep work"}]}]
    rows = [_row("topic:deep-work", 50), _row("topic:deep work", 1)]
    assert await _resolve(["topic:deep work"], rows, labels=labels) == ["topic:deep work"]
    # a plain name whose spelling equals a label's must not land on the label row
    assert await _resolve(["Topic:Deep_Work"], [_row("topic:deep-work", 50)], labels=labels) == ["Topic:Deep_Work"]


@pytest.mark.asyncio
async def test_spellings_first_seen_in_one_batch_become_one_entity():
    names = ["CodexBridge", "codex_bridge", "Codex bridge", "无关条目"]
    resolved = await _resolve(names, [])
    assert len(set(resolved[:3])) == 1 and resolved[3] == "无关条目"
    assert await _resolve(["CodexBridge", "codex_bridge"], [], resolve=False) == ["CodexBridge", "codex_bridge"]


def _tool():
    path = Path(__file__).resolve().parents[1] / "tools" / "entity_duplicates.py"
    spec = importlib.util.spec_from_file_location("entity_duplicates_tool", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_duplicate_listing_groups_per_bank_and_names_the_row_to_keep():
    def row(id_, name, mentions, bank="b1", units=1):
        return {"id": id_, "bank_id": bank, "canonical_name": name, "mention_count": mentions,
                "unit_count": units, "first_seen": "2026-01-01"}

    groups = _tool().group_duplicates([
        row("1", "codex_bridge", 3), row("2", "CodexBridge", 19), row("3", "Codex bridge", 9, bank="b2"),
        row("4", ".docx", 5), row("5", "docx", 5), row("6", "V14", 1), row("7", "V1.4", 1),
    ])
    assert [(g["keep"]["id"], [d["id"] for d in g["duplicates"]]) for g in groups] == [("2", ["1"])]
