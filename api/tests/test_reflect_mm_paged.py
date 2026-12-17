"""reflect's search_mental_models: table of contents -> page, behind EVOLVING_PROFILE_API_REFLECT_MM_PAGED."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from evolving_profile_api.engine.reflect import tools_schema
from evolving_profile_api.engine.reflect.agent import _execute_tool
from evolving_profile_api.engine.reflect.mm_pages import ENV_REFLECT_PAGED, PAGE_MAX_CHARS
from evolving_profile_api.engine.reflect.tools import tool_search_mental_models


def _big_content(sections=30):
    out = []
    for s in range(sections):
        out.append(f"## Topic {s}\n")
        for i in range(6):
            out.append(f"- Fictional note {s}.{i}: the sample project discusses widget {s} and gadget {i} at length.\n")
    return "\n".join(out)


def _row(content, mid="m1"):
    return {
        "id": mid, "name": "Sample", "content": content, "tags": [], "created_at": None,
        "last_refreshed_at": datetime(2026, 1, 1, tzinfo=timezone.utc), "last_memory_seen_at": None,
        "trigger": {}, "relevance": 0.9,
    }


def _engine():
    eng = AsyncMock()
    eng.compute_mental_models_are_stale = AsyncMock(return_value={"m1": False, "m2": False})
    return eng


def _conn(content, visible=True):
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[_row(content), _row("short note", "m2")])
    conn.fetchval = AsyncMock(return_value=1 if visible else None)
    conn.fetchrow = AsyncMock(return_value={"name": "Sample", "content": content, "structured_content": None})
    return conn


async def _search(conn, **kw):
    return await tool_search_mental_models(
        _engine(), conn, "b", "widget 7", [0.1, 0.2], **kw
    )


@pytest.mark.asyncio
async def test_off_returns_whole_content(monkeypatch):
    monkeypatch.delenv(ENV_REFLECT_PAGED, raising=False)
    content = _big_content()
    assert len(content) > PAGE_MAX_CHARS
    out = await _search(_conn(content))
    assert out["mental_models"][0]["content"] == content
    assert "toc" not in out["mental_models"][0]


@pytest.mark.asyncio
async def test_on_returns_toc_for_long_and_content_for_short(monkeypatch):
    monkeypatch.setenv(ENV_REFLECT_PAGED, "1")
    content = _big_content()
    out = await _search(_conn(content))
    long, short = out["mental_models"]
    assert long["paged"] is True and long["content"] == "" and long["total_pages"] >= 2
    assert len(long["toc"]) == long["total_pages"] and all(t["summary"] or t["headings"] for t in long["toc"])
    assert long["hit_pages"] and all(1 <= n <= long["total_pages"] for n in long["hit_pages"])
    assert short["content"] == "short note" and "toc" not in short


@pytest.mark.asyncio
async def test_page_read_and_full_read(monkeypatch):
    monkeypatch.setenv(ENV_REFLECT_PAGED, "1")
    content = _big_content()
    conn = _conn(content)
    page2 = await _search(conn, mental_model_id="m1", page=2)
    mm = page2["mental_models"][0]
    assert mm["page"] == 2 and 0 < len(mm["content"]) <= PAGE_MAX_CHARS and mm["content"] in content
    full = await _search(conn, mental_model_id="m1", full=True)
    assert full["mental_models"][0]["content"] == content
    bad = await _search(conn, mental_model_id="m1", page=999)
    assert "out of range" in bad["error"]


@pytest.mark.asyncio
async def test_page_read_respects_scope(monkeypatch):
    monkeypatch.setenv(ENV_REFLECT_PAGED, "1")
    out = await _search(_conn(_big_content(), visible=False), mental_model_id="m1", page=1)
    assert out["count"] == 0 and "not found" in out["error"]


@pytest.mark.asyncio
async def test_agent_dispatch(monkeypatch):
    captured = {}

    async def fn(q, n, **kw):
        captured.update(q=q, n=n, kw=kw)
        return {"mental_models": []}

    async def other(*a, **k):
        raise AssertionError

    monkeypatch.setenv(ENV_REFLECT_PAGED, "1")
    await _execute_tool("search_mental_models", {"mental_model_id": "m1", "page": 3}, fn, other, other, other)
    assert captured["kw"] == {"mental_model_id": "m1", "page": 3, "full": False}
    monkeypatch.delenv(ENV_REFLECT_PAGED)
    captured.clear()

    async def legacy(q, n):
        captured.update(q=q, n=n)
        return {"mental_models": []}

    await _execute_tool("search_mental_models", {"query": "x", "mental_model_id": "m1"}, legacy, other, other, other)
    assert captured == {"q": "x", "n": 5}


def test_tool_schema_switch(monkeypatch):
    monkeypatch.delenv(ENV_REFLECT_PAGED, raising=False)
    base = tools_schema.get_reflect_tools()[0]
    assert base is tools_schema.TOOL_SEARCH_MENTAL_MODELS and "page" not in base["function"]["parameters"]["properties"]
    monkeypatch.setenv(ENV_REFLECT_PAGED, "1")
    paged = tools_schema.get_reflect_tools()[0]
    assert {"mental_model_id", "page", "full"} <= set(paged["function"]["parameters"]["properties"])
    assert tools_schema.TOOL_SEARCH_MENTAL_MODELS["function"]["parameters"]["required"] == ["reason", "query"]
