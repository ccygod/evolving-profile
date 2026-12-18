"""D8 盘点对账接进 MCP：user_research（非翻页）走 inventory_reconcile.research_with_inventory；
ep_find 的事实查全通道是同一实现，coverage 与翻页游标原样带出；体积受 max_output_chars 约束。"""
import json
import uuid

import pytest

from lib import inventory_reconcile as ir
from lib import tool_facade


def _value(n=3):
    return {"memories": [{"id": str(uuid.UUID(int=i + 1)), "text": f"虚构项目{i} 的周报", "type": "world",
                          "mentioned_at": "2026-11-01T08:00:00+08:00"} for i in range(n)],
            "research_id": "r1", "next_offset": None}


def _units(total=300, limit=40, offset=0):
    items = [{"id": str(uuid.UUID(int=1000 + i)), "text": f"虚构枚举行 {i} 某工具的配置说明" * 2,
              "mentioned_at": "2026-10-0%dT00:00:00Z" % (1 + i % 9), "fact_type": "world"} for i in range(offset, offset + limit)]
    nxt = offset + limit
    return {"items": items, "total_matched": total, "offset": offset, "returned": len(items),
            "next_offset": nxt if nxt < total else None}


def _reconcile(value, budget=None, units=None, ents=None):
    return ir.reconcile_value("列出全部用过的虚构工具有哪些", value, bank_id="b",
                              units_fn=lambda **kw: units if units is not None else _units(),
                              entity_fn=lambda **kw: ents if ents is not None else {"names": [(f"工具{i}", 300 - i) for i in range(300)], "total": 300},
                              superseded_fn=lambda ids: set(), terms_fn=lambda _q: ["虚构工具"], max_output_chars=budget)


def test_budget_truncates_units_and_points_next_offset_at_first_dropped_row():
    value = _reconcile(_value(), budget=2000)
    cov = value["coverage"]
    units = [m for m in value["memories"] if m["id"] not in {str(uuid.UUID(int=i + 1)) for i in range(3)} and m["id"] != "entity-rollup"]
    assert len(units) < 40
    assert cov["next_offset"] == len(units)
    assert cov["page_with"]["offset"] == len(units) and cov["page_with"]["limit"] == ir.PAGE_WITH_LIMIT
    added = sum(len(m["text"]) for m in value["memories"] if m["id"] not in {str(uuid.UUID(int=i + 1)) for i in range(3)})
    assert added <= 2000 + 200


def test_compact_unit_rows_carry_date_in_text_only():
    value = _reconcile(_value())
    row = next(m for m in value["memories"] if m["id"] == str(uuid.UUID(int=1000)))
    assert set(row) == {"id", "text"} and row["text"].startswith("#")


def test_wrapped_research_is_not_wrapped_twice():
    calls = []

    def research(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": json.dumps(_value())}]}
    research._inventory_wrapped = True
    ir.research_with_inventory({"query": "列出全部用过的虚构工具有哪些"}, research, bank_id="b", env={ir.SWITCH_ENV: "1"})
    assert len(calls) == 1


def test_ep_find_by_source_and_cursor_follow_inventory_coverage():
    value = _reconcile(_value())
    runs = [{"tool": "user_research", "kind": "fact", "args": {"query": "q"}, "value": value, "error": None}]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None)
    src = out["coverage"]["by_source"][0]
    assert src["inventory"]["total_matched"] == 300 and src["inventory"]["next_offset"] == 40
    assert out["coverage"]["truncated"] is True
    pages = tool_facade._decode_cursor(out["next"][0]["cursor"]) if hasattr(tool_facade, "_decode_cursor") else None
    if pages is not None:
        assert any(p["tool"] == "ep_exhaustive_search" and p["args"]["offset"] == 40 for p in pages)
    rollup = next(i for i in out["items"] if i["id"] == "entity-rollup")
    assert rollup["role"] == "navigation_only" and "工具0×300" in rollup["preview"]


def test_non_inventory_research_has_no_inventory_keys():
    runs = [{"tool": "user_research", "kind": "fact", "args": {"query": "q"}, "value": _value(), "error": None}]
    out = tool_facade._assemble("ep_find", runs, preview_chars=200, check_id=None)
    assert "inventory" not in out["coverage"]["by_source"][0]
