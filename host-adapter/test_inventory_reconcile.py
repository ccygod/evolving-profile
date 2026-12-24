"""盘点对账（lib/inventory_reconcile.py）：全部用假通道与虚构数据，不连数据库、不调模型。"""
import json

from lib import inventory_reconcile as ir

ON = {ir.SWITCH_ENV: "1"}


def reply(rows, **extra):
    value = {"memories": rows, "raw_discovered_reference_count": len(rows), **extra}
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "isError": False}


def sem_row(i, text, **over):
    return {"id": f"sem-{i}", "text": text, "mentioned_at": "2026-11-0%dT08:00:00+08:00" % i, "type": "world",
            "confidence": "high", **over}


def units_page(n, total, start=0):
    items = [{"id": f"u-{start + i}", "fact_type": "world", "effective_at": "2026-10-1%d 09:00:00" % (i % 9),
              "text": f"虚构：第{start + i}所学校的记录" + "补" * 400} for i in range(n)]
    nxt = start + n if start + n < total else None
    return {"total_matched": total, "returned": n, "next_offset": nxt, "items": items}


def run(question, args_extra=None, *, env=None, units=None, entities=None, superseded=frozenset(), semantic_rows=None):
    semantic_rows = semantic_rows if semantic_rows is not None else [sem_row(1, "甲校"), sem_row(2, "乙校")]
    calls = {"semantic": 0}

    def semantic(args):
        calls["semantic"] += 1
        return reply(semantic_rows)
    out = ir.research_with_inventory(
        {"query": question, **(args_extra or {})}, semantic, bank_id="b", env=env if env is not None else ON,
        units_fn=lambda **kw: units if units is not None else units_page(3, 3),
        entity_fn=lambda **kw: entities if entities is not None else {"total": 2, "names": [("甲校", 5), ("丙校", 2)]},
        superseded_fn=lambda ids: {i for i in ids if i in superseded}, count_fn_factory=lambda bank: (lambda term: 10))
    return out, calls


def value_of(out):
    return json.loads(out["content"][0]["text"])


def test_intent_detection_uses_inventory_words_and_extras():
    assert ir.is_inventory_question("我接触过哪些学校")
    assert ir.is_inventory_question("列出全部项目")
    assert ir.is_inventory_question("一共有多少个客户")
    assert not ir.is_inventory_question("小橘的生日是哪天")
    assert not ir.is_inventory_question("")


def test_switch_default_and_values():
    assert ir.enabled({}) is ir.DEFAULT_ENABLED
    assert ir.enabled(ON) and not ir.enabled({ir.SWITCH_ENV: "0"})
    assert ir.enabled({ir.SWITCH_ENV: "on"})


def test_switch_off_returns_semantic_reply_unchanged():
    sentinel = reply([sem_row(1, "甲校")])
    out = ir.research_with_inventory({"query": "我接触过哪些学校"}, lambda a: sentinel, bank_id="b", env={ir.SWITCH_ENV: "0"})
    assert out is sentinel


def test_non_inventory_and_paging_calls_are_untouched():
    for args in ({"query": "小橘的生日是哪天"}, {"research_id": "x", "offset": 8}, {}):
        sentinel = reply([sem_row(1, "甲校")])
        assert ir.research_with_inventory(args, lambda a: sentinel, bank_id="b", env=ON) is sentinel


def test_merge_dedupes_and_reports_coverage_with_next_offset():
    units = units_page(3, 450)
    units["items"][0]["id"] = "sem-1"  # 与语义结果同一条
    out, calls = run("我接触过哪些学校", units=units)
    value = value_of(out)
    ids = [m["id"] for m in value["memories"]]
    assert calls["semantic"] == 1
    assert len(ids) == len(set(ids))
    assert ids[:2] == ["sem-1", "sem-2"] and ids[-1] == "entity-rollup"
    cov = value["coverage"]
    assert cov["total_matched"] == 450 and cov["returned"] == 3 and cov["not_returned"] == 447
    assert cov["next_offset"] == 3 and cov["page_with"]["tool"] == "ep_exhaustive_search" and cov["page_with"]["offset"] == 3
    assert "memory_units" in cov["channels_incomplete"]
    unit_channel = [c for c in cov["channels"] if c["name"] == "memory_units"][0]
    assert unit_channel["already_in_semantic"] == 1 and unit_channel["added_to_result"] == 2
    assert value["inventory_reconcile"] is True
    assert all(len(m["text"]) <= 260 for m in value["memories"][:-1]) and value["memories"][0]["text"].startswith("#1 2026-11-01 ")


def test_rows_are_compact_with_number_date_and_first_sentence():
    long = "第一句。" + "很长的正文" * 100
    out, _ = run("我接触过哪些学校", semantic_rows=[sem_row(1, long)], units=units_page(0, 0))
    first = value_of(out)["memories"][0]["text"]
    assert first.startswith("#1 2026-11-01 第一句。") and len(first) < 260


def test_superseded_units_are_hidden_by_default_and_shown_on_request():
    units = units_page(3, 3)
    out, _ = run("我接触过哪些学校", units=units, superseded={"u-1"})
    value = value_of(out)
    assert "u-1" not in [m["id"] for m in value["memories"]]
    assert [c for c in value["coverage"]["channels"] if c["name"] == "memory_units"][0]["hidden_superseded"] == 1
    out, _ = run("我接触过哪些学校", {"include_superseded": True}, units=units, superseded={"u-1"})
    assert "u-1" in [m["id"] for m in value_of(out)["memories"]]


def test_failed_channel_never_breaks_semantic_result_and_is_reported():
    def boom(**kw):
        raise RuntimeError("db down")
    out = ir.research_with_inventory(
        {"query": "我接触过哪些学校"}, lambda a: reply([sem_row(1, "甲校")]), bank_id="b", env=ON,
        units_fn=boom, entity_fn=boom, superseded_fn=lambda ids: set(), count_fn_factory=lambda bank: (lambda term: 10))
    value = value_of(out)
    assert [m["id"] for m in value["memories"]] == ["sem-1"]
    assert set(value["coverage"]["channels_incomplete"]) == {"memory_units", "entities"}
    assert all("error" in c for c in value["coverage"]["channels"])


def test_question_terms_drop_inventory_phrasing_and_shorten_rare_terms():
    assert ir.question_terms("我接触过哪些天津的高校") == ["天津", "高校"]
    counts = {"办公协作工具": 0, "办公": 40, "协作": 12, "工具": 99}
    assert ir.question_terms("我用过哪些办公协作工具", lambda t: counts.get(t, 0)) == ["办公", "协作", "工具"]


def test_entity_categories_are_only_a_narrowing_hint():
    assert ir.entity_categories("项目涉及过哪些城市") == ["location"]
    assert ir.entity_categories("某些完全无关的话") == []


def test_compact_text_cuts_at_sentence_end_when_possible():
    assert ir.compact_text("甲。" + "乙" * 300, 100).endswith("…")
    assert ir.compact_text("短句", 100) == "短句"


def test_units_backend_dispatch(monkeypatch):
    seen = {}
    monkeypatch.setattr(ir, "sql_units_page", lambda bank, terms, **kw: seen.setdefault("fast", (bank, terms, kw)) and {"total_matched": 1})
    assert ir.exhaustive_units("b", ["甲"], env={}) == {"total_matched": 1}
    assert seen["fast"][0] == "b" and seen["fast"][2]["offset"] == 0

    def fake_exhaustive(**kw):
        seen["slow"] = kw
        return {"memory_units": {"total_matched": 9, "items": []}}
    out = ir.exhaustive_units("b", ["甲"], offset=7, search_fn=fake_exhaustive)
    assert out["total_matched"] == 9
    assert seen["slow"]["sections"] == ["memory_units"] and seen["slow"]["offset"] == 7 and seen["slow"]["include_summaries"] is False


def test_failed_supersede_check_is_not_reported_as_checked():
    """复审 B2：取代检查失败时，枚举行照给但逐行标未核对，coverage 不再写已隐藏取代、不算完成。"""
    def boom(ids):
        raise RuntimeError("db down")
    out = ir.research_with_inventory(
        {"query": "我接触过哪些学校"}, lambda a: reply([sem_row(1, "甲校")]), bank_id="b", env=ON,
        units_fn=lambda **kw: units_page(3, 3), entity_fn=lambda **kw: {"total": 0, "names": []},
        superseded_fn=boom, count_fn_factory=lambda bank: (lambda term: 10))
    value = value_of(out)
    cov = value["coverage"]
    unit = [c for c in cov["channels"] if c["name"] == "memory_units"][0]
    assert cov["superseded_hidden"] is False and cov["superseded_status"] == "unknown"
    assert unit["complete"] is False and unit["error"].startswith("supersede_check_failed")
    assert "memory_units" in cov["channels_incomplete"] and "取代检查失败" in cov["note"]
    enumerated = [m for m in value["memories"] if str(m["id"]).startswith("u-")]
    assert len(enumerated) == 3 and all(m["lifecycle"] == [ir.SUPERSEDE_UNKNOWN_NOTE] for m in enumerated)
    # 检查成功时照旧
    out, _ = run("我接触过哪些学校", units=units_page(3, 3))
    cov = value_of(out)["coverage"]
    assert cov["superseded_hidden"] is True and "superseded_status" not in cov


def test_semantic_compaction_is_declared_in_coverage():
    """复审 B10：语义行被压成首句时 coverage 如实说明，并提示用 read_source 回读。"""
    long = "第一句。" + "很长的正文" * 100
    out, _ = run("我接触过哪些学校", semantic_rows=[sem_row(1, long), sem_row(2, "乙校")], units=units_page(0, 0))
    cov = value_of(out)["coverage"]
    assert cov["semantic_compacted"] == 1 and "read_source" in cov["note"] and "首句" in cov["note"]
    out, _ = run("我接触过哪些学校", units=units_page(0, 0))
    cov = value_of(out)["coverage"]
    assert cov["semantic_compacted"] == 0


def test_names_in_the_question_are_taken_whole():
    import lib.inventory_reconcile as ir
    names = ["星河城建大学", "城建大学", "大学", "项目", "时间", "ep", "林小满", "小满"]
    assert ir.pick_names("星河城建大学这个项目的来龙去脉，按时间梳理", names) == ["星河城建大学"]
    assert ir.pick_names("林小满和星河城建大学联系过几次", names) == ["星河城建大学", "林小满"]
    assert ir.pick_names("keep this project", names) == [] and ir.pick_names("ep 有哪些功能", names) == ["ep"]


def test_time_window_reaches_both_channels_and_unsorted_entities_are_not_called_complete():
    import json
    import lib.inventory_reconcile as ir
    seen = {}

    def units(**kw):
        seen["units"] = kw
        return {"total_matched": 1, "returned": 1, "offset": 0, "next_offset": None,
                "items": [{"id": "u1", "effective_at": "2026-12-03", "text": "做了一版大纲"}]}

    def entities(**kw):
        seen["entities"] = kw
        return {"total": 1, "names": [("甲学院", 3)], "unclassified": 5}

    reply = ir.research_with_inventory({"query": "2026-12-01到2026-12-10都做了哪些事"},
                                       lambda a: {"content": [{"type": "text", "text": json.dumps({"memories": []})}]}, bank_id="b", env={},
                                       units_fn=units, entity_fn=entities, superseded_fn=lambda ids: set(),
                                       count_fn_factory=lambda b: (lambda t: 0), names_fn=lambda b, q: [])
    coverage = json.loads(reply["content"][0]["text"])["coverage"]
    assert seen["units"]["window"]["start"] == "2026-12-01" and seen["entities"]["window"]["end"] == "2026-12-10"
    channel = [c for c in coverage["channels"] if c["name"] == "entities"][0]
    assert channel["complete"] is False and channel["unclassified"] == 5 and "entities" in coverage["channels_incomplete"]


def test_group_pages_say_what_is_missing():
    from lib.exhaustive_query import _group_page
    page = _group_page(5, 0, [{"last_at": "2026-12-09 10:00"}, {"last_at": "2026-12-08 09:00"}])
    assert page["next_group_offset"] == 2 and page["groups_truncated"] and "2026-12-08" in page["groups_note"]
    assert _group_page(2, 0, [{}, {}])["next_group_offset"] is None
