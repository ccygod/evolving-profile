"""M2 读路径：标注不拒绝（annotate）与 legacy 逐字节不变。夹具全部虚构。"""
import importlib
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "fixtures"))

import recall_delivery_case as case  # noqa: E402
from evidence_workspace import search, read_page  # noqa: E402
from lib import recall_delivery as rd  # noqa: E402
from lib.host_projection import project  # noqa: E402
from lib.recall_relevance import resolve_min_relevance  # noqa: E402

SNAPSHOT = json.loads((HERE / "fixtures" / "recall_delivery_legacy_snapshot.json").read_text(encoding="utf-8"))


def _policy():
    return resolve_min_relevance({"recall_policy": {"default_min_relevance": "weak"}}, "user_memory")


def _run(tmp_path, **kwargs):
    bodies = []
    value = search("bank", kwargs.pop("query", case.QUERY), case.make_api(bodies), tmp_path,
                   page_size=kwargs.pop("page_size", 6), max_tokens=2400, relevance_policy=_policy(), **kwargs)
    return value, bodies


# ---------------------------------------------------------------- legacy 档逐字节不变

@pytest.mark.parametrize("explicit", [False, True])
def test_legacy_output_is_byte_identical_to_pre_m2_snapshot(tmp_path, explicit):
    value, bodies = _run(tmp_path, **({"delivery_mode": "legacy"} if explicit else {}))
    dump = lambda v: json.dumps(v, ensure_ascii=False, indent=1, sort_keys=True)  # noqa: E731
    assert dump(case.stable(value)) == dump(SNAPSHOT["search"])
    assert dump(case.stable(project("user_recall", value))) == dump(SNAPSHOT["projected"])
    # 主动检索请求现在多两个字段（选入查询改写与时间预算），其余与快照逐字节一致
    assert [{k: v for k, v in b.items() if k not in ("allow_query_rewrite", "time_budget_seconds")} for b in bodies] == SNAPSHOT["recall_bodies"]
    assert "include_superseded" not in bodies[0] and "as_of" not in bodies[0]


def test_legacy_page_size_limit_is_unchanged(tmp_path):
    with pytest.raises(ValueError):
        _run(tmp_path, page_size=21)


def test_legacy_mcp_defaults_are_unchanged(monkeypatch):
    mcp = importlib.import_module("evolving_profile_controller_mcp")
    calls = []
    monkeypatch.setenv(rd.ENV_MODE, "legacy")
    monkeypatch.setattr(mcp, "search", lambda *a, **k: calls.append(k) or {"memories": [], "relevance_audit": {"decisions": []}})
    monkeypatch.setattr(mcp, "runtime_disabled", lambda *a: None)
    monkeypatch.setattr(mcp, "guidance_value", lambda *a: {})
    monkeypatch.setattr(mcp, "scenario_followup", lambda *a: {})
    mcp.evidence_recall({"query": "q"})
    assert calls[0]["page_size"] == 6 and calls[0]["max_tokens"] == 2400
    assert calls[0]["delivery_mode"] == "legacy" and calls[0]["include_superseded"] is False and calls[0]["as_of"] is None


# ---------------------------------------------------------------- annotate 档

def test_annotate_keeps_low_candidates_after_confident_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_RECALL_ORDER", "confidence")
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20)
    ids = [row["id"] for row in value["memories"]]
    # 权限硬拒绝的不交付；逐字重复只留一条
    assert case.IDS["denied"] not in ids
    assert case.IDS["duplicate"] not in ids and value["duplicates_hidden"] == [case.IDS["duplicate"]]
    # 闸门原本拒绝的候选照样交付，并且排在后面、带降级原因
    assert case.IDS["unrelated"] in ids and case.IDS["partial"] in ids
    conf = [row["confidence"] for row in value["memories"]]
    assert conf == sorted(conf, key=rd.CONFIDENCE_RANK.get)
    low = [row for row in value["memories"] if row["confidence"] == "low"]
    assert low and all(row.get("downgrade_reason") for row in low if row["id"] in (case.IDS["unrelated"], case.IDS["partial"]))
    assert value["confidence_summary"]["all_low_confidence"] is False
    assert value["delivery_mode"] == "annotate"


def test_annotate_labels_authority_time_and_lifecycle(tmp_path):
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20)
    rows = {row["id"]: row for row in value["memories"]}
    assert rows[case.IDS["direct"]]["source_authority"] == "用户本人陈述"
    assert rows[case.IDS["partial"]]["source_authority"] == "助手陈述·用户未确认"
    assert rows[case.IDS["direct"]]["mentioned_at"].startswith("2026-10-01") and "authority" not in rows[case.IDS["direct"]]
    assert value["confidence_summary"]["authority"]
    notes = " ".join(rows[case.IDS["superseded_new"]]["lifecycle"])
    assert "取代了 1 条旧记录" in notes and "2026-11-02" in notes and "两条都保留" in notes
    projected = project("user_recall", value)
    kept = {row["id"]: row for row in projected["memories"]}
    defaults = projected["confidence_summary"].get("row_defaults", {})
    assert kept[case.IDS["superseded_new"]]["lifecycle"]
    assert kept[case.IDS["direct"]].get("confidence", defaults.get("confidence")) == rows[case.IDS["direct"]]["confidence"]
    assert projected["confidence_summary"]["note"]


def test_annotate_projection_lifts_repeated_fields_into_the_header(tmp_path):
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20)
    projected = project("user_recall", value)
    summary, rows = projected["confidence_summary"], projected["memories"]
    defaults = summary["row_defaults"]
    assert summary["row_format"]
    for full, slim in zip(value["memories"], rows):
        assert slim["id"] == full["id"]
        for key in ("confidence", "source_authority", "type"):
            want = full.get(key)
            got = slim[key] if key in slim else defaults.get(key)
            assert got == want, (key, full["id"])  # 写成 null 表示该条没有此字段
        for key in ("mentioned_at", "occurred_start"):
            if slim.get(key):
                assert len(slim[key]) == 10
        assert "document_id" not in slim
    shared = [row for row in rows if row.get("doc")]
    assert all(summary["documents"][row["doc"]] for row in shared)
    for full, slim in zip(value["memories"], rows):
        want = (full.get("metadata") or {}).get("project")
        got = slim.get("project", defaults.get("project"))
        assert summary.get("projects", {}).get(got, got) == want
    # legacy 档不受影响
    legacy, _ = _run(tmp_path / "l", delivery_mode="legacy")
    assert "row_defaults" not in json.dumps(project("user_recall", legacy), ensure_ascii=False)


def test_low_confidence_rows_get_a_short_preview_around_the_hit():
    long_text = "开头一句与问题无关。" * 30 + "星河小学的智慧教室报价是52万元。" + "结尾无关内容。" * 30
    rows = [{"id": "h", "confidence": "high", "_full_text": long_text},
            {"id": "l", "confidence": "low", "_full_text": long_text}]
    rd.fit_budget(rows, "星河小学 智慧教室 报价", char_budget=24000, preview_chars=1200,
                               min_item_chars=240, low_preview_chars=200)
    high, low = rows
    assert len(high["text"]) > 400 and high["text"].startswith("开头一句")
    assert len(low["text"]) <= 202 and "52万元" in low["text"] and low["text_truncated"]
    # 不分层（None）时两条一样
    rows = [{"id": "l", "confidence": "low", "_full_text": long_text}]
    rd.fit_budget(rows, "星河小学", char_budget=24000, preview_chars=1200, min_item_chars=240)
    assert len(rows[0]["text"]) > 400
    # 没有命中词时取开头
    text, cut = rd.key_sentence_excerpt("甲乙丙。" * 100, "火星", 50, lead=False)
    assert cut and text.startswith("甲乙丙") and len(text) <= 51


def test_annotate_long_text_keeps_the_key_sentence(tmp_path):
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20)
    row = next(r for r in value["memories"] if r["id"] == case.IDS["long"])
    assert "52 万元" in row["text"] and len(row["text"]) <= 1201 + 1 and row["text_truncated"] is True


def test_annotate_all_low_header_is_honest(tmp_path):
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20, query="火星基地 氧气 配额")
    assert value["memories"], "发现了候选就不能返回空"
    assert all(row["confidence"] == "low" for row in value["memories"])
    assert value["confidence_summary"]["all_low_confidence"] is True
    assert "均为低置信" in value["confidence_summary"]["note"]


def test_lifecycle_arguments_reach_the_upstream_body(tmp_path):
    _, bodies = _run(tmp_path, delivery_mode="annotate", include_superseded=True, as_of="2026-11-01T00:00:00+08:00")
    assert bodies[0]["include_superseded"] is True and bodies[0]["as_of"] == "2026-11-01T00:00:00+08:00"
    _, bodies = _run(tmp_path, delivery_mode="legacy", include_superseded=True)
    assert bodies[0]["include_superseded"] is True


def test_active_search_opts_in_to_query_rewrite_and_env_turns_it_off(tmp_path, monkeypatch):
    monkeypatch.delenv("EP_RECALL_ALLOW_QUERY_REWRITE", raising=False)
    _, bodies = _run(tmp_path, delivery_mode="annotate")
    assert bodies[0]["allow_query_rewrite"] is True and 0 < bodies[0]["time_budget_seconds"] <= 40
    monkeypatch.setenv("EP_RECALL_ALLOW_QUERY_REWRITE", "0")
    _, bodies = _run(tmp_path, delivery_mode="annotate")
    assert "allow_query_rewrite" not in bodies[0] and "time_budget_seconds" not in bodies[0]


def test_caller_written_facets_are_not_rewritten_again(tmp_path, monkeypatch):
    monkeypatch.delenv("EP_RECALL_ALLOW_QUERY_REWRITE", raising=False)
    monkeypatch.delenv("EP_RECALL_FACET_QUERY_REWRITE", raising=False)
    _, bodies = _run(tmp_path, delivery_mode="annotate", facets=["氧气配额", "火星基地"])
    assert len(bodies) >= 2 and not any("allow_query_rewrite" in body for body in bodies)
    monkeypatch.setenv("EP_RECALL_FACET_QUERY_REWRITE", "1")
    _, bodies = _run(tmp_path, delivery_mode="annotate", facets=["氧气配额", "火星基地"])
    assert sum(body.get("allow_query_rewrite") is True for body in bodies) == 2


def test_hook_client_recall_body_never_carries_rewrite_fields():
    import inspect

    from lib import client

    assert "allow_query_rewrite" not in inspect.getsource(client)


def test_annotate_pages_continue_with_read_page(tmp_path):
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=2)
    assert value["next_offset"] == 2
    page = read_page("bank", value["research_id"], 2, case.make_api(), tmp_path, page_size=2)
    assert page["memories"] and all("confidence" in row for row in page["memories"])


def test_mcp_annotate_uses_policy_defaults_and_validates_as_of(monkeypatch):
    mcp = importlib.import_module("evolving_profile_controller_mcp")
    calls = []
    monkeypatch.setenv(rd.ENV_MODE, "annotate")
    monkeypatch.setattr(mcp, "search", lambda *a, **k: calls.append(k) or {"memories": [], "relevance_audit": {"decisions": []}})
    monkeypatch.setattr(mcp, "runtime_disabled", lambda *a: None)
    monkeypatch.setattr(mcp, "guidance_value", lambda *a: {})
    monkeypatch.setattr(mcp, "scenario_followup", lambda *a: {})
    mcp.evidence_recall({"query": "q", "as_of": "2026-11-01", "include_superseded": True})
    settings = rd.annotate_settings()
    assert calls[0]["page_size"] == settings["max_results"] and calls[0]["max_tokens"] == settings["api_max_tokens"]
    assert calls[0]["as_of"] == "2026-11-01T23:59:59+08:00" and calls[0]["include_superseded"] is True
    with pytest.raises(ValueError):
        mcp.evidence_recall({"query": "q", "as_of": "上个月"})
    mcp.research({"query": "q", "include_superseded": True})
    assert calls[-1]["delivery_mode"] == "annotate" and calls[-1]["include_superseded"] is True


# ---------------------------------------------------------------- 配置与档位

def test_missing_delivery_section_means_legacy():
    assert rd.delivery_config({})["mode"] == "legacy"
    assert rd.resolve_delivery_mode("any-model", env={}, config=rd.delivery_config({})) == "legacy"


def test_repository_default_is_annotate():
    assert rd.delivery_config()["mode"] == "annotate"
    assert set(rd.delivery_config()["annotate"]) == set(rd.DEFAULT_ANNOTATE)


def test_model_tier_override_and_env_precedence():
    config = rd.delivery_config({"delivery": {"mode": "annotate", "model_tiers": [{"match": "tiny-model", "mode": "legacy"}]}})
    assert rd.mode_for_model("vendor/tiny-model-1", config) == "legacy"
    assert rd.mode_for_model("strong-model", config) == "annotate"
    assert rd.resolve_delivery_mode("vendor/tiny-model-1", env={rd.ENV_MODE: "annotate"}, config=config) == "annotate"
    assert rd.resolve_delivery_mode("strong-model", env={rd.ENV_MODE: "bogus"}, config=config) == "annotate"


def test_key_sentence_excerpt_and_budget_keep_every_item():
    text = "开头一句。" + "无关填充。" * 200 + "关键：星河小学报价 52 万。" + "结尾。" * 20
    excerpt, cut = rd.key_sentence_excerpt(text, "星河小学报价", 120)
    assert cut and "52 万" in excerpt and excerpt.startswith("开头一句") and len(excerpt) <= 121
    rows = [{"id": str(i), "_full_text": text} for i in range(30)]
    rd.fit_budget(rows, "星河小学报价", char_budget=3000, preview_chars=1200, min_item_chars=80)
    assert len(rows) == 30 and all("52 万" in row["text"] for row in rows)


def test_lifecycle_notes_cover_superseded_conflict_and_review():
    notes = rd.lifecycle_notes({"ep_superseded_by": "new-id", "ep_superseded_at": "2026-11-03T00:00:00Z",
                                "ep_conflict_with": "x,y", "ep_needs_review": "true"})
    text = " ".join(notes)
    assert "已被取代的旧值" in text and "2026-11-03" in text and "两条都保留" in text and "待复核" in text
    assert rd.lifecycle_notes({}) == []


def test_downgrade_note_maps_known_and_unknown_reasons():
    assert rd.downgrade_note(["specific_subject_not_established_by_parent_or_partial_overlap"]) == "与问题主体不完全匹配"
    assert rd.downgrade_note("partial_content_relation:a,b") == rd.DOWNGRADE_NOTES["relevance_below_policy"]


def test_compact_rows_switch_off_keeps_previous_projection(tmp_path, monkeypatch):
    off = {**rd.DEFAULT_ANNOTATE, "compact_rows": False}
    monkeypatch.setattr(rd, "annotate_settings", lambda config=None: dict(off))
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20)
    projected = project("user_recall", value)
    assert "row_defaults" not in projected["confidence_summary"] and "delivery_compact_rows" not in projected
    assert all("confidence" in row for row in projected["memories"])


def test_host_generated_source_note():
    from lib.recall_delivery import lifecycle_notes
    note = "来源是宿主压缩摘要（模型写的回顾），不是用户原话"
    assert note in lifecycle_notes({"ep_host_generated_source": "true"})
    assert note in lifecycle_notes({"ep_host_generated_source": True})
    assert note not in lifecycle_notes({"ep_host_generated_source": "false"})
    assert lifecycle_notes({}) == []


def test_low_confidence_top_rank_gets_normal_preview_and_is_off_by_default(monkeypatch):
    from lib import recall_delivery as rd
    text = "无关开头。" * 5 + "关键内容在这里，命中词苹果出现。" + "后面的话。" * 200

    def rows():
        return [{"id": f"r{i}", "confidence": "low", "_rank": i, "text": text, "_full_text": text} for i in range(4)]
    base = rd.fit_budget(rows(), "苹果", char_budget=100000, preview_chars=1200, min_item_chars=240, low_preview_chars=120)
    assert all(len(r["text"]) <= 130 for r in base)  # 默认：低置信全部短预览
    split = rd.fit_budget(rows(), "苹果", char_budget=100000, preview_chars=1200, min_item_chars=240, low_preview_chars=120, low_top_rank=2)
    assert [len(r["text"]) > 400 for r in split] == [True, True, False, False]
    monkeypatch.delenv(rd.ENV_LOW_TOP_RANK, raising=False)
    assert rd.low_conf_top_rank({}) == 0 and rd.low_conf_top_rank({"low_confidence_top_rank": 20}) == 20
    monkeypatch.setenv(rd.ENV_LOW_TOP_RANK, "7")
    assert rd.low_conf_top_rank({}) == 7


def test_annotate_page_follows_the_retrieval_order(tmp_path):
    """The word-overlap label must not push the retriever's best hit off the page."""
    value, _ = _run(tmp_path, delivery_mode="annotate", page_size=20)
    ids = [row["id"] for row in value["memories"]]
    found = [mid for mid in json.loads((tmp_path / f"{value['research_id']}.json").read_text())["raw_memory_ids"] if mid in ids]
    assert ids == found
    assert "low" in [row["confidence"] for row in value["memories"]][:-1]
