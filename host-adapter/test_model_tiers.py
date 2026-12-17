"""J15/J16 模型能力分档：规范化、四层裁决、榜单解析与防抖、被动统计、分档投递参数。全部虚构夹具，不联网。"""
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import model_tiers as mt  # noqa: E402
from lib import recall_delivery as rd  # noqa: E402

NOW = dt.datetime(2026, 12, 17, tzinfo=dt.timezone.utc)

# 结构模仿真实榜单返回：CSV 表格、带嵌套字段的 JSON 接口。内容虚构。
ARENA_CSV = """Rank,Model,Arena Score,Votes
1,Orion-Max-2,1480,9000
2,claude-opus-9-5-20261201,1465,8000
3,Gemini-9-Pro,1450,7000
4,Mini-Fast-3,1380,6000
5,Tiny-Lite-1,1300,5000
"""
AA_JSON = json.dumps({"status": 200, "data": [
    {"slug": "orion-max-2", "evaluations": {"artificial_analysis_intelligence_index": 72.1}},
    {"slug": "mini-fast-3", "evaluations": {"artificial_analysis_intelligence_index": 48.0}},
    {"slug": "claude-opus-9-5", "evaluations": {"artificial_analysis_intelligence_index": 70.3}},
    {"slug": "tiny-lite-1", "evaluations": {"artificial_analysis_intelligence_index": 31.0}},
    {"slug": "gemini-9-pro", "evaluations": {"artificial_analysis_intelligence_index": 66.0}},
]})
SRC_CSV = {"name": "arena", "enabled": True, "parser": "generic_csv", "field_map": {"name": "Model", "score": "Arena Score", "rank": "Rank"}}
SRC_JSON = {"name": "aa", "enabled": True, "parser": "generic_json", "json_path": "data",
            "field_map": {"name": "slug", "score": "evaluations.artificial_analysis_intelligence_index"}}


def cfg(**prior):
    c = mt.load_config()
    c = json.loads(json.dumps(c))
    c["prior"] = {**c["prior"], "enabled": True, "min_models_per_source": 3, "sources": [SRC_CSV, SRC_JSON], **prior}
    return c


# ------------------------------------------------------------ 规范化

@pytest.mark.parametrize("raw,expected", [
    ("claude-opus-4-5-20251101", "claude-opus-4-5"),
    ("claude-opus-4-5[1m]", "claude-opus-4-5"),
    ("Claude-Opus-4.5 [200k]", "claude-opus-4-5"),
    ("anthropic/claude-opus-4.5", "claude-opus-4-5"),
    ("openrouter/anthropic/claude-sonnet-4.5:free", "claude-sonnet-4-5"),
    ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
    ("models/gemini-2.5-pro-latest", "gemini-2-5-pro"),
    ("gpt-5-2026-01-15", "gpt-5"),
    ("opus", "claude-opus"),
])
def test_normalize_variants(raw, expected):
    assert mt.normalize_model_id(raw) == expected


def test_normalize_keeps_unidentified_and_empty():
    assert mt.normalize_model_id("unidentified:recall_hook") == "unidentified:recall_hook"
    assert mt.is_unidentified(mt.normalize_model_id(""))
    assert mt.is_unidentified(mt.normalize_model_id(None))


def test_config_examples_hold():
    for raw, expected in mt.load_config()["normalize"]["examples"].items():
        assert mt.normalize_model_id(raw) == expected


# ------------------------------------------------------------ 四层裁决

def test_default_for_unidentified_and_unseen(tmp_path):
    a = mt.tier_for("unidentified:mcp_tool", root=tmp_path)
    b = mt.tier_for("brand-new-model-1", root=tmp_path)
    assert (a["tier"], a["layer"]) == ("medium", "default")
    assert (b["tier"], b["layer"]) == ("medium", "default")


def test_known_model_layer_has_basis_and_date(tmp_path):
    v = mt.tier_for("claude-opus-4-5[1m]", root=tmp_path)
    assert (v["tier"], v["layer"], v["decided_at"]) == ("strong", "known", "2026-12-17")
    assert v["basis"] and v["provisional"] is True


def test_layer_priority_calibration_over_override_over_known_over_leaderboard(tmp_path):
    c = mt.load_config()
    c = json.loads(json.dumps(c))
    assert mt.tier_for("orion-max-2", config=c, root=tmp_path)["layer"] == "default"
    snap = {"models": {"orion-max-2": {"tier": "strong", "percentile": 0.1, "sources": 2, "decided_at": "2026-12-01"}}}
    mt._write_json(mt.state_dir(tmp_path) / "prior-latest.json", snap)
    assert mt.tier_for("Orion-Max-2", config=c, root=tmp_path)["layer"] == "leaderboard"
    # 榜单先验不推翻已知模型
    snap["models"]["claude-opus-4-5"] = {"tier": "weak", "percentile": 0.99, "sources": 2, "decided_at": "2026-12-01"}
    mt._write_json(mt.state_dir(tmp_path) / "prior-latest.json", snap)
    v = mt.tier_for("claude-opus-4-5", config=c, root=tmp_path)
    assert (v["tier"], v["layer"]) == ("strong", "known")
    c["overrides"] = [{"match": "^claude-opus-4-5$", "tier": "medium", "reason": "手工", "decided_at": "2026-12-02"}]
    v = mt.tier_for("claude-opus-4-5", config=c, root=tmp_path)
    assert (v["tier"], v["layer"], v["decided_at"]) == ("medium", "override", "2026-12-02")
    mt._write_json(mt.state_dir(tmp_path) / "calibration.json", {"models": {"claude-opus-4-5": {"tier": "weak", "decided_at": "2026-12-10", "basis": "对照"}}})
    v = mt.tier_for("claude-opus-4-5", config=c, root=tmp_path, now=NOW)
    assert (v["tier"], v["layer"], v["decided_at"], v["stale"]) == ("weak", "calibration", "2026-12-10", False)
    old = mt.tier_for("claude-opus-4-5", config=c, root=tmp_path, now=NOW + dt.timedelta(days=60))
    assert old["stale"] is True


def test_broken_config_falls_back_to_medium(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text("{not json")
    c = mt.load_config(bad)
    assert mt.tier_for("whatever", config=c, root=tmp_path)["tier"] == "medium"


# ------------------------------------------------------------ 榜单解析（夹具）

def test_parse_csv_with_rank_and_dedupe():
    out = mt.parse_source(ARENA_CSV, SRC_CSV)
    assert out["claude-opus-9-5"]["rank"] == 2          # 日期后缀归一
    assert out["orion-max-2"]["rank"] == 1 and len(out) == 5


def test_parse_json_nested_score_ranks_by_score():
    out = mt.parse_source(AA_JSON, SRC_JSON)
    assert [m for m, _ in sorted(out.items(), key=lambda kv: kv[1]["rank"])][:2] == ["orion-max-2", "claude-opus-9-5"]
    assert out["tiny-lite-1"]["rank"] == 5


@pytest.mark.parametrize("text,source", [
    ("", SRC_CSV), ("Rank,Foo\n1,2\n", SRC_CSV), ("<html>not json</html>", SRC_JSON),
    (json.dumps({"data": "oops"}), SRC_JSON), ('{"data": []}', SRC_JSON),
])
def test_parse_failures_raise(text, source):
    with pytest.raises(Exception):
        mt.parse_source(text, source)


def test_unknown_parser_raises():
    with pytest.raises(ValueError):
        mt.parse_source("x", {"parser": "nope", "field_map": {}})


# ------------------------------------------------------------ 抓取与快照、失败隔离

def fixture_fetcher(source):
    return {"arena": ARENA_CSV, "aa": AA_JSON}[source["name"]]


def test_refresh_disabled_by_default_does_nothing(tmp_path):
    report = mt.refresh_prior(config=mt.load_config(), root=tmp_path, fetcher=fixture_fetcher, now=NOW)
    assert report["skipped"] == "prior.enabled=false"
    assert not mt.state_dir(tmp_path).exists()
    assert all(not s["enabled"] for s in mt.load_config()["prior"]["sources"])


def test_refresh_writes_dated_snapshot_and_latest(tmp_path):
    report = mt.refresh_prior(config=cfg(), root=tmp_path, fetcher=fixture_fetcher, now=NOW)
    assert report["sources"]["arena"]["status"] == "ok" and report["updated_latest"]
    snap = json.loads((mt.state_dir(tmp_path) / "prior" / "2026-12-17.json").read_text())
    assert snap["models"]["orion-max-2"]["tier"] == "strong"
    assert snap["models"]["tiny-lite-1"]["tier"] == "weak"
    assert mt.tier_for("orion-max-2", config=cfg(), root=tmp_path)["layer"] == "leaderboard"


def test_one_source_failing_does_not_break_the_rest_or_existing_tiers(tmp_path):
    def flaky(source):
        if source["name"] == "aa":
            raise TimeoutError("boom")
        return ARENA_CSV
    report = mt.refresh_prior(config=cfg(), root=tmp_path, fetcher=flaky, now=NOW)
    assert report["sources"]["aa"]["status"] == "failed" and report["sources"]["arena"]["status"] == "ok"
    before = (mt.state_dir(tmp_path) / "prior-latest.json").read_text()
    later = NOW + dt.timedelta(days=30)

    def all_down(source):
        raise OSError("network down")
    report = mt.refresh_prior(config=cfg(), root=tmp_path, fetcher=all_down, now=later)
    assert report["skipped"] == "no_source_succeeded"
    assert (mt.state_dir(tmp_path) / "prior-latest.json").read_text() == before     # 现有结果原样保留
    assert not (mt.state_dir(tmp_path) / "prior" / "2026-01-16.json").exists()
    garbage = lambda s: "<html>captcha</html>"  # noqa: E731
    assert mt.refresh_prior(config=cfg(), root=tmp_path, fetcher=garbage, now=later)["skipped"] == "no_source_succeeded"
    assert (mt.state_dir(tmp_path) / "prior-latest.json").read_text() == before


def test_alert_needs_two_consecutive_periods(tmp_path):
    c = cfg()
    mt.refresh_prior(config=c, root=tmp_path, fetcher=fixture_fetcher, now=NOW)
    # 第一期：orion-max-2 排第一，但只有一期，不提醒
    assert mt.refresh_prior(config=c, root=tmp_path, fetcher=fixture_fetcher, now=NOW, write=False)["alerts"][0]["model"] == "orion-max-2"
    # 上面的 write=False 不落盘，再看真正的"第一期"：只有一份快照时不提醒
    fresh = tmp_path / "fresh"
    first = mt.refresh_prior(config=c, root=fresh, fetcher=fixture_fetcher, now=NOW)
    assert first["alerts"] == []
    second = mt.refresh_prior(config=c, root=fresh, fetcher=fixture_fetcher, now=NOW + dt.timedelta(days=30))
    names = {a["model"] for a in second["alerts"] if a["type"] == "stronger_model_emerging"}
    assert "orion-max-2" in names
    assert (mt.state_dir(fresh) / "alerts.jsonl").is_file()
    # 本机已经定为强档的模型不重复提醒
    assert "claude-opus-9-5" not in names or mt.tier_for("claude-opus-9-5", config=c, root=fresh)["tier"] != "strong"


def test_single_period_jump_back_does_not_alert(tmp_path):
    c = cfg()
    mt.refresh_prior(config=c, root=tmp_path, fetcher=fixture_fetcher, now=NOW)
    drop = lambda s: ARENA_CSV.replace("1,Orion-Max-2,1480", "9,Orion-Max-2,1100") if s["name"] == "arena" else AA_JSON  # noqa: E731
    report = mt.refresh_prior(config=cfg(sources=[SRC_CSV]), root=tmp_path, fetcher=drop, now=NOW + dt.timedelta(days=30))
    assert not [a for a in report["alerts"] if a["model"] == "orion-max-2" and a["type"] == "stronger_model_emerging"]


def test_default_fetcher_is_not_used_in_tests_and_has_timeout_config():
    p = mt.load_config()["prior"]
    assert p["timeout_seconds"] > 0 and p["max_bytes"] > 0


# ------------------------------------------------------------ 被动统计

def _write_trace(root, rows):
    d = root / "audit" / "turn-traces"
    d.mkdir(parents=True)
    (d / "2026-12-17.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")


def _write_signals(root, rows):
    d = root / "eval" / "outcome-signals"
    d.mkdir(parents=True)
    conn = sqlite3.connect(d / "signals.sqlite")
    conn.execute("create table signals (id text primary key, type text, category text, host text, check_id text)")
    for i, (cid, typ) in enumerate(rows):
        conn.execute("insert into signals values (?,?,?,?,?)", (f"s{i}", typ, "dialog", "claude-code", cid))
    conn.commit()
    conn.close()


def _arm_traces(model, arm, n, prefix):
    return [{"check_id": f"{prefix}{i}", "kind": "injection", "at": "2026-12-17T00:00:00+00:00",
             "retrieval_state": {"model_id": model, "host_id": "claude-code", **({"delivery_tier": arm} if arm else {})}} for i in range(n)]


def test_passive_stats_join_counts_and_samples(tmp_path):
    traces = _arm_traces("claude-opus-4-5[1m]", "strong", 40, "a") + _arm_traces("claude-opus-4-5", "medium", 40, "b") + _arm_traces("unidentified:mcp_tool", None, 3, "u")
    _write_trace(tmp_path, traces)
    sig = [(f"a{i}", "correction") for i in range(2)] + [(f"b{i}", "correction") for i in range(10)] + [("b11", "reask"), ("zz", "correction"), ("a9", "explicit_positive")]
    _write_signals(tmp_path, sig)
    stats = mt.passive_stats(tmp_path)
    arms = stats["models"]["claude-opus-4-5"]["arms"]
    assert arms["strong"]["turns"] == 40 and arms["strong"]["bad"] == 2 and arms["strong"]["good"] == 1
    assert arms["medium"]["bad"] == 11 and arms["medium"]["bad_rate"] == 0.275
    assert stats["signals_without_trace"] == 1
    assert stats["models"]["unidentified:mcp_tool"]["arms"]["baseline"]["turns"] == 3


def test_compare_arms_requires_samples_and_significance():
    cal = mt.load_config()["calibration"]
    few = {"strong": {"turns": 5, "bad": 0, "bad_rate": 0.0}, "medium": {"turns": 5, "bad": 3, "bad_rate": 0.6}}
    assert mt.compare_arms(few, cal)["verdict"] == "insufficient"
    one = {"strong": {"turns": 100, "bad": 1, "bad_rate": 0.01}}
    assert mt.compare_arms(one, cal)["verdict"] == "insufficient"
    big = {"strong": {"turns": 100, "bad": 5, "bad_rate": 0.05}, "medium": {"turns": 100, "bad": 25, "bad_rate": 0.25}}
    out = mt.compare_arms(big, cal)
    assert (out["verdict"], out["best_arm"], out["worse_arms"]) == ("arm_better", "strong", ["medium"])
    close = {"strong": {"turns": 100, "bad": 10, "bad_rate": 0.10}, "medium": {"turns": 100, "bad": 12, "bad_rate": 0.12}}
    assert mt.compare_arms(close, cal)["verdict"] == "no_significant_difference"


def test_review_only_suggests_by_default_and_applies_only_when_enabled(tmp_path):
    traces = _arm_traces("claude-haiku-4-5", "medium", 60, "m") + _arm_traces("claude-haiku-4-5", "weak", 60, "w")
    _write_trace(tmp_path, traces)
    _write_signals(tmp_path, [(f"m{i}", "correction") for i in range(30)] + [(f"w{i}", "correction") for i in range(3)])
    report = mt.review(root=tmp_path, now=NOW)
    rec = report["recommendations"][0]
    assert (rec["model"], rec["current"]["tier"], rec["suggested_tier"]) == ("claude-haiku-4-5", "medium", "weak")
    assert report["auto_apply"] is False and report["applied"] == []
    assert not (mt.state_dir(tmp_path) / "calibration.json").exists()           # 默认不改任何档
    assert (mt.state_dir(tmp_path) / "review" / "2026-12-17.json").is_file()
    c = json.loads(json.dumps(mt.load_config()))
    c["review"]["auto_apply"] = True
    done = mt.review(config=c, root=tmp_path, now=NOW)
    assert done["applied"] == ["claude-haiku-4-5"]
    assert mt.tier_for("claude-haiku-4-5", config=c, root=tmp_path)["layer"] == "calibration"


def test_review_with_no_data_is_empty_not_error(tmp_path):
    report = mt.review(root=tmp_path, now=NOW, write=False)
    assert report["recommendations"] == [] and report["sample_sizes"] == {}


def test_offline_variants_and_comparison_state_scope():
    v = mt.offline_policy_variants()
    assert set(v) == {"strong", "medium", "weak"}
    assert v["strong"]["delivery"]["annotate"]["max_results"] > v["weak"]["delivery"]["annotate"]["max_results"]
    out = mt.compare_offline({"strong": {"hit": 80, "total": 100, "chars": 9000, "items": 80}, "weak": {"hit": 50, "total": 100, "chars": 3000, "items": 30}})
    assert out["best_hit_tier"] == "strong" and "不含宿主模型" in out["scope_note"]


# ------------------------------------------------------------ J15 分档投递

def test_tiers_give_different_delivery_params_for_same_query_context():
    cfg0 = mt.load_config()
    strong, medium, weak = (mt.delivery_for_tier(t, cfg0) for t in mt.TIERS)
    keys = ("max_results", "char_budget", "preview_chars")
    for k in keys:
        assert strong["annotate"][k] > medium["annotate"][k]
    # C 统一接线：dev 上弱档缩检索预算与折叠低置信预览都丢命中，弱档检索侧与中档一致，只在注入侧不同
    assert weak["annotate"] == medium["annotate"] and weak["injection"]["expand_low_confidence"]
    assert strong["injection"]["usage_note"] == "brief" and weak["injection"]["usage_note"] == "stepwise"
    assert strong["injection"]["route_enforcement"] == "advisory" and weak["injection"]["route_enforcement"] == "required"
    assert strong["injection"]["preference_expand_limit"] > weak["injection"]["preference_expand_limit"]


def test_medium_tier_equals_live_annotate_baseline():
    live = json.loads((Path(mt.CONFIG_PATH).parent / "recall-policy.json").read_text())["delivery"]["annotate"]
    assert mt.delivery_for_tier("medium")["annotate"] == live


def test_enum_values_are_valid():
    c = mt.load_config()
    enums = c["delivery"]["enums"]
    for t in mt.TIERS:
        inj = c["delivery"][t]["injection"]
        assert inj["usage_note"] in enums["usage_note"] and inj["preference_pick"] in enums["preference_pick"] and inj["route_enforcement"] in enums["route_enforcement"]
        assert set(c["delivery"][t]["annotate"]) <= set(rd.DEFAULT_ANNOTATE)


def test_section_feeds_recall_delivery_directly(tmp_path):
    section = mt.model_tiers_section(root=tmp_path)
    assert section and all(set(("match", "mode", "tier", "layer", "decided_at")) <= set(r) for r in section)
    config = rd.delivery_config({"delivery": {"mode": "annotate", "model_tiers": section}})
    assert len(config["model_tiers"]) == len(section)            # recall_delivery 不丢行
    assert rd.mode_for_model(mt.normalize_model_id("claude-opus-4-5[1m]"), config) == "annotate"
    # 把弱档改成 legacy 后，同一个模型标识得到不同投递模式
    c = json.loads(json.dumps(mt.load_config()))
    c["delivery"]["weak"]["mode"] = "legacy"
    weak_section = mt.model_tiers_section(c, tmp_path)
    cfg2 = rd.delivery_config({"delivery": {"mode": "annotate", "model_tiers": weak_section}})
    assert rd.mode_for_model("claude-3-5-haiku", cfg2) == "legacy"
    assert rd.mode_for_model("claude-opus-4-5", cfg2) == "annotate"
    assert mt.mode_for_model("claude-3-5-haiku", config=c, root=tmp_path) == "legacy"


def test_section_prefers_calibration_first(tmp_path):
    mt._write_json(mt.state_dir(tmp_path) / "calibration.json", {"models": {"claude-opus-4-5": {"tier": "weak", "decided_at": "2026-12-10"}}})
    section = mt.model_tiers_section(root=tmp_path)
    assert section[0]["layer"] == "calibration" and section[0]["tier"] == "weak"


def test_cli_runs_read_only(tmp_path, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("model_tiers_cli", HERE / "model-tiers.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.main(["--state-root", str(tmp_path), "tier", "claude-opus-4-5[1m]"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"]["tier"] == "strong"
    assert cli.main(["--state-root", str(tmp_path), "passive-stats"]) == 0
    assert cli.main(["--state-root", str(tmp_path), "review", "--no-write"]) == 0
    assert not (tmp_path / "model-tiers").exists()
