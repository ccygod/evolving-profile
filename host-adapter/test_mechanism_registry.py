"""J14 机制级登记与 J12 日落：真实登记表与代码对得上；三类问题能在合成仓库里被查出；休眠建议默认不自动关。"""
import copy
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import mechanism_registry as mr  # noqa: E402
from lib import model_tiers as mt  # noqa: E402

REG = mr.load_registry()
REQUIRED = {"lexical_relevance_gate", "admission_contract", "result_count_cap", "per_item_preview_cut", "forced_memory_route",
            "fixed_usage_instruction", "guidance_candidate_selection", "supersession_default_hide", "mental_model_paging",
            "episode_six_column_validation", "proactive_four_tier", "entry_preference_relevance"}


def test_registry_covers_required_mechanisms_and_fields():
    ids = {m["id"] for m in REG["mechanisms"]}
    assert REQUIRED <= ids and len(ids) == len(REG["mechanisms"])
    for m in REG["mechanisms"]:
        for field in ("name", "locations", "does", "compensates", "kind", "switch", "default_on_tiers", "origin", "last_verified"):
            assert m.get(field) not in (None, "", []) or field == "default_on_tiers", (m["id"], field)
        assert m["kind"] in mr.KINDS and m["switch"]["type"] in mr.SWITCH_TYPES
        assert set(m["default_on_tiers"]) <= set(mr.TIERS)


def test_real_registry_matches_real_code():
    result = mr.check(REG, today="2026-12-17")
    assert result["ok"], result["problems"]
    # C 统一接线后，路由措辞与使用说明长短已按档接到 model-tiers.json，不再是"无开关"
    assert not {i["id"] for i in result["info"]["no_switch"]} & {"forced_memory_route", "fixed_usage_instruction"}
    by_id = {m["id"]: m for m in REG["mechanisms"]}
    assert by_id["forced_memory_route"]["switch"]["type"] == by_id["fixed_usage_instruction"]["switch"]["type"] == "config"
    assert result["info"]["schema"] == []


def test_delivery_mechanisms_stay_compatible_with_recall_policy():
    policy = json.loads((mr.REPO_ROOT / "config" / "recall-policy.json").read_text(encoding="utf-8"))["delivery"]["mechanisms"]
    assert mr.export_delivery_mechanisms(REG) == policy
    assert set(policy) == {"lexical_relevance_gate", "result_count_cap", "per_item_preview_cut", "entry_preference_relevance"}


def test_default_tiers_agree_with_tier_delivery_for_route_and_note():
    cfg = mt.load_config()["delivery"]
    by_id = {m["id"]: m for m in REG["mechanisms"]}
    # 强档的路由建议与使用说明走轻量版 -> 对应机制默认不在强档开
    assert cfg["strong"]["injection"]["route_enforcement"] == "advisory" and "strong" not in by_id["forced_memory_route"]["default_on_tiers"]
    assert cfg["strong"]["injection"]["usage_note"] == "brief" and "strong" not in by_id["fixed_usage_instruction"]["default_on_tiers"]
    assert "weak" in by_id["forced_memory_route"]["default_on_tiers"]


# ------------------------------------------------------------ 合成仓库：三类问题

def make_repo(tmp_path, *, with_unregistered=True, drop_switch=False):
    (tmp_path / "pkg").mkdir()
    body = 'import os\nA = os.environ.get("EP_ALPHA_MODE")\n'
    if not drop_switch:
        body += 'B = os.environ.get("EP_BETA_ENABLED")\n'
    if with_unregistered:
        body += 'C = os.environ.get("EP_GAMMA_GATE")\n'
    body += "def beta_gate():\n    pass\n"
    (tmp_path / "pkg" / "mod.py").write_text(body, encoding="utf-8")
    (tmp_path / "pkg" / "test_mod.py").write_text('X = "EP_TESTONLY_MODE"\n', encoding="utf-8")
    reg = {
        "sunset": {"review_days": 90, "auto_dormant": False},
        "scan": {"roots": ["pkg"], "exclude_globs": ["**/test_*.py"], "key_regex": "[\"']((?:EP)_[A-Z0-9_]+)[\"']",
                 "switch_suffix": "(MODE|ENABLED|GATE)$", "infra_patterns": []},
        "mechanisms": [
            {"id": "alpha", "name": "a", "kind": "model_workaround", "class": "crutch", "locations": [{"file": "pkg/mod.py", "symbol": "beta_gate"}],
             "switch": {"type": "env", "key": "EP_ALPHA_MODE"}, "default_on_tiers": ["weak"], "last_verified": "2026-01-01", "compensates": "x"},
            {"id": "beta", "name": "b", "kind": "resource_limit", "class": "crutch", "locations": [{"file": "pkg/mod.py", "symbol": "gone_function"}],
             "switch": {"type": "env", "key": "EP_BETA_ENABLED"}, "default_on_tiers": ["weak"], "last_verified": "2026-01-01", "compensates": "y"},
            {"id": "delta", "name": "d", "kind": "data_contract", "class": "fuse", "locations": [{"file": "pkg/mod.py", "symbol": "beta_gate"}],
             "switch": {"type": "env", "key": "EP_DELTA_ENABLED"}, "default_on_tiers": [], "last_verified": "2026-01-01", "compensates": "z"},
        ],
    }
    return reg


def test_check_finds_unregistered_switch(tmp_path):
    result = mr.check(make_repo(tmp_path), repo=tmp_path, root=tmp_path, today="2026-01-02")
    assert [p["key"] for p in result["problems"]["unregistered_switch"]] == ["EP_GAMMA_GATE"]      # 测试文件里的不算
    assert not result["ok"]


def test_check_finds_registered_but_missing_switch_and_stale_location(tmp_path):
    result = mr.check(make_repo(tmp_path), repo=tmp_path, root=tmp_path, today="2026-01-02")
    assert [p["id"] for p in result["problems"]["missing_switch"]] == ["delta"]
    assert [p["id"] for p in result["problems"]["location_stale"]] == ["beta"]


def test_check_finds_expired_only_for_workaround_and_renew_clears_it(tmp_path):
    reg = make_repo(tmp_path)
    result = mr.check(reg, repo=tmp_path, root=tmp_path, today="2026-06-01")
    assert [p["id"] for p in result["problems"]["expired"]] == ["alpha"]                      # beta 是 resource_limit，没有到期日
    fresh = mr.check(reg, repo=tmp_path, root=tmp_path, today="2026-03-01")
    assert fresh["problems"]["expired"] == []                                                  # 刚好 59 天
    mr.renew("alpha", basis="对照无退步", today="2026-05-30", root=tmp_path, registry=reg)
    assert mr.check(reg, repo=tmp_path, root=tmp_path, today="2026-06-01")["problems"]["expired"] == []


def test_clean_synthetic_repo_has_no_problems(tmp_path):
    reg = make_repo(tmp_path, with_unregistered=False, drop_switch=True)
    reg["mechanisms"] = [reg["mechanisms"][0]]
    result = mr.check(reg, repo=tmp_path, root=tmp_path, today="2026-01-02")
    assert result["ok"], result["problems"]


# ------------------------------------------------------------ J12 日落

def test_sunset_lists_expired_workarounds_and_does_not_apply_by_default(tmp_path):
    reg = make_repo(tmp_path)
    report = mr.sunset_report(reg, today="2026-06-01", root=tmp_path, write=True)
    assert [i["id"] for i in report["items"]] == ["alpha"] and report["items"][0]["suggested_action"] == "dormant"
    assert report["auto_dormant"] is False and report["applied"] == []
    assert not mr.is_dormant("alpha", tmp_path)                                                 # 默认不自动关


def test_sunset_auto_dormant_only_when_enabled_and_renew_revives(tmp_path):
    reg = make_repo(tmp_path)
    reg["sunset"]["auto_dormant"] = True
    assert mr.sunset_report(reg, today="2026-06-01", root=tmp_path, write=False)["applied"] == []   # 不 write 就不落盘
    report = mr.sunset_report(reg, today="2026-06-01", root=tmp_path, write=True)
    assert report["applied"] == ["alpha"] and mr.is_dormant("alpha", tmp_path)
    mr.renew("alpha", basis="复验", today="2026-06-02", root=tmp_path, registry=reg)
    assert not mr.is_dormant("alpha", tmp_path)


def test_evaluate_renewal_uses_tier_comparison():
    mech = {"id": "x", "default_on_tiers": ["weak"]}
    # 关着该机制的 strong/medium 档并不更差 -> no_gain
    even = {"weak": {"turns": 100, "bad": 10}, "medium": {"turns": 100, "bad": 9}, "strong": {"turns": 100, "bad": 8}}
    assert mr.evaluate_renewal(mech, even)["result"] == "no_gain"
    worse = {"weak": {"turns": 100, "bad": 5}, "medium": {"turns": 100, "bad": 30}}
    assert mr.evaluate_renewal(mech, worse)["result"] == "gain"
    assert mr.evaluate_renewal(mech, {"weak": {"turns": 3, "bad": 0}, "medium": {"turns": 3, "bad": 3}})["result"] == "insufficient"
    assert mr.evaluate_renewal({"id": "y", "default_on_tiers": ["strong", "medium", "weak"]}, even)["result"] == "insufficient"


def test_sunset_with_evidence_renews_when_gain(tmp_path):
    reg = make_repo(tmp_path)
    passive = {"models": {"m": {"arms": {"weak": {"turns": 100, "bad": 5}, "medium": {"turns": 100, "bad": 30}}}}}
    report = mr.sunset_report(reg, today="2026-06-01", root=tmp_path, passive=passive)
    assert report["items"][0]["suggested_action"] == "renew"
    assert mr.tier_cells_from_stats({"models": {"m": {"arms": {"baseline": {"turns": 2, "bad": 1}}}}}) == {"medium": {"turns": 2, "bad": 1}}


def test_cli_list_and_check(capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("mechanism_registry_cli", HERE / "mechanism-registry.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.main(["list", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == len(REG["mechanisms"])
    assert cli.main(["check", "--json", "--today", "2026-12-17"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli.main(["export-delivery"]) == 0


# ------------------------------------------------------------ 并入治理层后的补登

def test_utility_mechanisms_match_utility_json():
    util = json.loads((mr.REPO_ROOT / "config" / "utility.json").read_text(encoding="utf-8"))["mechanisms"]
    assert mr.export_utility_mechanisms(REG) == util


def test_preference_governance_switches_all_registered():
    gov = json.loads((mr.REPO_ROOT / "guidance" / "preference_governance.json").read_text(encoding="utf-8"))["switches"]
    ids = {m["id"] for m in REG["mechanisms"]}
    assert {"pref_" + k for k in gov} <= ids


def test_kb_governance_switches_all_registered():
    import re
    text = (mr.REPO_ROOT / "host-adapter" / "lib" / "kb_governance.py").read_text(encoding="utf-8")
    keys = re.findall(r'^\s+"(\w+_enabled)":', text.split("GOV_DEFAULTS")[1].split("}")[0], re.M)
    assert keys and {"kb_" + k[:-8] for k in keys} <= {m["id"] for m in REG["mechanisms"]}


def test_family_prefix_registers_whole_family_and_ignore_list(tmp_path):
    reg = make_repo(tmp_path, with_unregistered=False, drop_switch=True)
    (tmp_path / "pkg" / "fam.py").write_text('A = "EP_PREF_FOO_MODE"\nB = "EP_PREF_BAR_ENABLED"\nC = "EP_PREF_"\nD = "EP_PREF_CFG_MODE"\n', encoding="utf-8")
    reg["mechanisms"] = [reg["mechanisms"][0]]
    assert len(mr.check(reg, repo=tmp_path, root=tmp_path, today="2026-01-02")["problems"]["unregistered_switch"]) == 3
    reg["mechanisms"][0]["switch"]["family_prefix"] = "EP_PREF_"
    reg["scan"]["config_key_ignore"] = [{"pattern": "^EP_PREF_$", "reason": "前缀字面量"}]
    assert mr.check(reg, repo=tmp_path, root=tmp_path, today="2026-01-02")["ok"]


def test_status_and_field_aliases(tmp_path):
    reg = make_repo(tmp_path)
    rows = {r["id"]: r for r in mr.list_rows(reg, root=tmp_path, today="2026-06-01")}
    assert rows["alpha"]["status"] == "dormant_suggested" and rows["alpha"]["expires_at"] == "2026-04-01"
    assert rows["alpha"]["last_verified_at"] == "2026-01-01" and rows["beta"]["status"] == "active"
    reg["mechanisms"][0].pop("last_verified")
    reg["mechanisms"][0]["last_verified_at"] = "2026-05-01"
    assert mr.effective_verification(reg["mechanisms"][0])["last_verified"] == "2026-05-01"
    reg["sunset"]["auto_dormant"] = True
    mr.sunset_report(reg, today="2026-09-01", root=tmp_path, write=True)
    assert mr.list_rows(reg, root=tmp_path, today="2026-09-01")[0]["status"] == "dormant"


def test_unwired_switches_are_labelled_with_a_reason():
    """没有读取方的开关要在登记表里写明"未接线、翻了无效"，并说明启动时在哪里提示。"""
    unwired = {m["id"]: m for m in REG["mechanisms"] if (m.get("wiring") or {}).get("status") == "unwired"}
    noticed = {"kb_cadence", "utility_k5", "utility_k7", "utility_k8", "flywheel_j11_switches", "process_staged_writes"}
    assert noticed <= set(unwired)
    by_id = {m["id"]: m for m in REG["mechanisms"]}
    # MCP 适配器统一接线后 MCP 侧已消费 signals，钩子侧（recall.py）仍未接：partial
    assert {by_id[k]["wiring"]["status"] for k in ("api_recall_sufficiency_signal", "api_recall_cross_layer_check")} == {"partial"}
    for mid, m in unwired.items():
        assert m["wiring"].get("effect_of_flipping") and m["wiring"].get("note"), mid
        if mid in noticed:
            assert m["wiring"]["effect_of_flipping"] == "无" and "提示" in m["wiring"]["note"], mid


def test_wiring_status_values_and_the_partly_wired_switches_say_what_is_missing():
    by_id = {m["id"]: m for m in REG["mechanisms"]}
    for m in REG["mechanisms"]:
        if "wiring" in m:
            assert m["wiring"]["status"] in {"unwired", "partial", "wired"}, m["id"]
            assert m["wiring"].get("note"), m["id"]
    assert by_id["process_conflict_order"]["wiring"]["status"] == "wired"  # MCP 适配器统一接线后
    assert by_id["process_trust_routing"]["wiring"]["status"] == "wired"
    assert by_id["forward_intents"]["wiring"]["status"] == "wired" and by_id["proactive_four_tier"]["wiring"]["status"] == "wired"
    group = by_id["api_recall_retrieval_switches"]["switch"]["related"]
    assert not any(a.endswith(("SUFFICIENCY_SIGNAL", "CROSS_LAYER_CHECK")) for a in group)


def test_aliases_are_synonyms_and_related_keys_are_listed_separately():
    """复审 A2：aliases 只放同一开关的同义名；相关但独立的键放 related，两者都算已登记。"""
    by_id = {m["id"]: m for m in REG["mechanisms"]}
    group = by_id["api_recall_retrieval_switches"]["switch"]
    assert not group.get("aliases")
    assert "EVOLVING_PROFILE_API_RECALL_EMBEDDING_GUARD" in group["related"]
    assert by_id["lexical_relevance_gate"]["switch"]["aliases"] == ["EVOLVING_PROFILE_RECALL_DELIVERY_MODE"]
    keys = mr.registered_keys(REG)
    assert "EVOLVING_PROFILE_API_RECALL_EMBEDDING_GUARD" in keys
    for m in REG["mechanisms"]:
        sw = m.get("switch") or {}
        assert not set(sw.get("aliases") or []) & set(sw.get("related") or []), m["id"]
    # 同义名必须是同一开关的另一个名字：EP_PREF_<名> 系列与配置键的环境变量覆盖才是；别家的开关不得混进来
    for m in REG["mechanisms"]:
        for a in (m.get("switch") or {}).get("aliases") or []:
            assert a.startswith(("EP_PREF_", "EVOLVING_PROFILE_RECALL_DELIVERY_MODE", "EVOLVING_PROFILE_INJECTION_MODE")), (m["id"], a)
