"""WP-812 机制三分类、J12 只对拐杖自动休眠、触发日志。全部用虚构数据。"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from lib import flywheel_card as fc  # noqa: E402
from lib import mechanism_class as mc  # noqa: E402
from lib import mechanism_fires as mf  # noqa: E402
from lib import mechanism_registry as mr  # noqa: E402

REG = mr.load_registry()


# ------------------------------------------------------------ 登记表分类

def test_every_registered_mechanism_has_a_valid_class_and_walls_explain_why():
    for m in REG["mechanisms"]:
        assert m.get("class") in mc.CLASSES, m["id"]
        assert m.get("class_basis"), m["id"]
        if m["class"] == "wall":
            assert len(str(m.get("class_why") or "").strip()) >= 10, m["id"]
    assert mr.check(REG, today="2026-12-19")["problems"]["class_invalid"] == []


def test_walls_are_strict_and_model_workarounds_are_crutches():
    walls = {m["id"] for m in REG["mechanisms"] if m["class"] == "wall"}
    assert walls and len(walls) <= 6                                  # 承重墙从严
    assert all(m["kind"] == "safety_invariant" for m in REG["mechanisms"] if m["class"] == "wall")
    assert all(m["class"] == "crutch" for m in REG["mechanisms"] if m["kind"] == "model_workaround")


def test_registry_classes_match_the_deterministic_rules():
    """登记表里的 class 是按 mechanism_class 的确定性规则初判写进去的（manual 指定的除外）。"""
    for m in REG["mechanisms"]:
        if str(m.get("class_basis", "")).startswith("manual"):
            continue
        bare = {k: v for k, v in m.items() if not k.startswith("class")}
        assert mc.classify_mechanism(bare)["class"] == m["class"], m["id"]


def test_classify_rules():
    assert mc.classify_mechanism({"id": "x", "kind": "safety_invariant", "name": "权限拒绝过滤", "compensates": "安全边界"})["class"] == "wall"
    assert mc.classify_mechanism({"id": "x", "kind": "safety_invariant", "name": "来源分区", "compensates": "外部文本"})["class"] == "fuse"
    assert mc.classify_mechanism({"id": "x", "kind": "data_contract", "name": "n", "compensates": "调用失败被记成不通过，候选被误丢"})["class"] == "fuse"
    # 做法里的否定句（“不删除”）不触发承重墙
    assert mc.classify_mechanism({"id": "x", "kind": "safety_invariant", "name": "分区", "does": "不删除", "compensates": "c"})["class"] == "fuse"
    d = mc.classify_mechanism({"id": "x", "kind": "product_feature", "name": "看板", "compensates": "无"})
    assert d == {"class": "crutch", "class_basis": "default"}
    assert mc.classify_mechanism({"id": "x", "kind": "resource_limit", "name": "n", "compensates": "上下文预算"})["class_basis"] == "rule:context_budget"
    assert mc.classify_mechanism({"id": "x", "class": "fuse", "class_basis": "manual"})["class"] == "fuse"


def test_classify_resident_rules_read_only():
    rules = {"g-01": "**严禁写入**：任何密钥、客户隐私原文。", "g-02": "改完重跑黄金题集，命中率不能变差。",
             "g-03": "零结果不等于没有：换个说法再查一次。", "g-04": "用中文整句直接问。"}
    ledger = {"g-03": {"kind": "model_workaround"}, "g-04": {"kind": "domain_invariant", "class": "fuse", "class_why": ""}}
    out = mc.rule_classes(rules, ledger)
    by = {i["id"]: i for i in out["items"]}
    assert by["g-01"]["class"] == "wall" and by["g-01"]["class_why"]
    assert by["g-02"]["class"] == "fuse"
    assert by["g-03"] == {**by["g-03"], "class": "crutch", "class_basis": "rule:model_workaround"}
    assert by["g-04"]["class_basis"] == "ledger"
    assert out["counts"] == {"wall": 1, "fuse": 2, "crutch": 1}
    assert ledger == {"g-03": {"kind": "model_workaround"}, "g-04": {"kind": "domain_invariant", "class": "fuse", "class_why": ""}}


def test_check_flags_missing_class_and_wall_without_reason():
    reg = copy.deepcopy(REG)
    reg["mechanisms"][0].pop("class")
    wall = next(m for m in reg["mechanisms"] if m.get("class") == "wall")
    wall["class_why"] = " "
    res = mr.check(reg, today="2026-12-19")
    assert {p["id"] for p in res["problems"]["class_invalid"]} == {reg["mechanisms"][0]["id"], wall["id"]}
    assert not res["ok"]


def test_cli_classes_and_fires(capsys, tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("mechanism_registry_cli2", HERE / "mechanism-registry.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.main(["classes", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["mechanisms"]
    assert out["total"] == len(REG["mechanisms"]) and sum(out["counts"].values()) == out["total"]
    monkeypatch.setenv(mf.ROOT_ENV, str(tmp_path))
    mf.record("completion_gate", host="claude-code", changed_output=True)
    assert cli.main(["fires", "--json", "--days", "3"]) == 0
    fires = json.loads(capsys.readouterr().out)
    assert fires["by_id"]["completion_gate"]["fires"] == 1 and "completion_gate" not in fires["never_fired"]


# ------------------------------------------------------------ J12 只对拐杖

def _sunset_reg(tmp_path):
    return {"sunset": {"review_days": 90, "auto_dormant": False}, "mechanisms": [
        {"id": c, "kind": "model_workaround", "class": c, "last_verified": "2026-01-01", "default_on_tiers": ["weak"],
         **({"class_why": "硬边界"} if c == "wall" else {})} for c in ("crutch", "fuse", "wall")]}


def test_mechanism_sunset_off_is_unchanged_and_on_applies_only_to_crutch(tmp_path):
    reg = _sunset_reg(tmp_path)
    off = mr.sunset_report(reg, today="2026-06-01", root=tmp_path, write=True)
    assert [i["id"] for i in off["items"]] == ["crutch", "fuse", "wall"] and off["applied"] == []
    assert set(off) == {"day", "auto_dormant", "items", "applied"}                 # 关着时报告形状不变
    assert all(set(i) == {"id", "status", "expires_at", "expired_on", "evidence", "suggested_action", "reason"} for i in off["items"])
    reg["sunset"]["auto_dormant"] = True
    on = mr.sunset_report(reg, today="2026-06-01", root=tmp_path, write=True)
    assert on["applied"] == ["crutch"]
    assert [e["id"] for e in on["exempt"]] == ["fuse", "wall"]
    assert mr.is_dormant("crutch", tmp_path) and not mr.is_dormant("fuse", tmp_path) and not mr.is_dormant("wall", tmp_path)


def test_rule_sunset_off_unchanged_and_on_only_crutch():
    now = dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc)
    ledger = {"w1": {"kind": "model_workaround", "labeled_at": "2026-08-01T00:00:00+00:00"},
              "w2": {"kind": "model_workaround", "labeled_at": "2026-08-01T00:00:00+00:00", "class": "fuse"},
              "w3": {"kind": "model_workaround", "labeled_at": "2026-08-01T00:00:00+00:00"}}
    texts = {"w3": "**严禁写入**任何密钥"}
    off = fc.sunset_report(ledger, ["w1", "w2", "w3"], None, now, rule_texts=texts)
    assert off == fc.sunset_report(ledger, ["w1", "w2", "w3"], None, now)        # 关着时与不传正文逐字一致
    assert "exempt" not in off
    on = fc.sunset_report(ledger, ["w1", "w2", "w3"], {"flywheel": {"auto_dormant_enabled": True}}, now, rule_texts=texts)
    assert on["ledger_updates"] == {"w1": {"status": "dormant"}}
    assert {e["rule"]: e["class"] for e in on["exempt"]} == {"w2": "fuse", "w3": "wall"}


# ------------------------------------------------------------ 触发日志

def test_fire_log_switch_rolling_and_summary(tmp_path, monkeypatch):
    monkeypatch.setenv(mf.ROOT_ENV, str(tmp_path))
    d1 = dt.datetime(2026, 12, 18, 9, tzinfo=dt.timezone.utc).astimezone()
    d2 = d1 + dt.timedelta(days=1)
    assert mf.record("hook_relevance_annotate", host="codex", changed_output=True, detail={"demoted": 2, "x": "y" * 500}, now=d1)
    assert mf.record("hook_relevance_annotate", host="claude-code", changed_output=None, now=d2)
    assert mf.record("completion_gate", changed_output=False, now=d2)
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{d1.date()}.jsonl", f"{d2.date()}.jsonl"]
    row = json.loads((tmp_path / f"{d1.date()}.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["id"] == "hook_relevance_annotate" and row["host"] == "codex" and len(row["detail"]["x"]) <= 120
    s = mf.summarize(7, today=d2.date(), registry_ids=["hook_relevance_annotate", "completion_gate", "never_one"])
    assert s["total"] == 3
    h = s["by_id"]["hook_relevance_annotate"]
    assert (h["fires"], h["changed"], h["unknown"], h["hosts"]) == (2, 1, 1, {"codex": 1, "claude-code": 1})
    assert s["by_id"]["completion_gate"]["unchanged"] == 1 and s["by_id"]["completion_gate"]["hosts"] == {"unknown": 1}
    assert s["never_fired"] == ["never_one"]
    monkeypatch.setenv(mf.SWITCH_ENV, "0")
    assert not mf.record("completion_gate", now=d2)
    assert mf.summarize(7, today=d2.date())["total"] == 3


def test_fire_log_never_raises(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(mf.ROOT_ENV, str(blocker / "sub"))
    assert mf.record("completion_gate") is False
    assert mf.record("") is False


def test_completion_gate_wiring_records_a_fire(tmp_path, monkeypatch):
    """retain.py 里的接入点：完成前检查拦下收尾时记一行；源码层面确认接入点存在且吞异常。"""
    src = (HERE / "retain.py").read_text(encoding="utf-8")
    assert "_fire('completion_gate'" in src
    rsrc = (HERE / "recall.py").read_text(encoding="utf-8")
    assert '_fire("memory_policy_classifier"' in rsrc and '_fire("hook_relevance_annotate"' in rsrc


def test_lifecycle_policy_covers_fire_log(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("ep_trace_lifecycle_fires", HERE.parent / "scripts" / "ep-trace-lifecycle.py")
    lc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lc)
    assert lc.DEFAULT_POLICY["mechanism_fires"]["compress_after_days"] == 90
    d = tmp_path / "audit" / "mechanism-fires"
    d.mkdir(parents=True)
    old = d / "2026-01-01.jsonl"
    old.write_text('{"id": "x"}\n', encoding="utf-8")
    os.utime(old, (0, 0))
    (d / "2026-12-18.jsonl").write_text('{"id": "y"}\n', encoding="utf-8")
    stats = {"mechanism_fires_compressed": 0, "mechanism_fires_bytes": 0, "errors": []}
    now = dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc).timestamp()
    lc.turn_traces(tmp_path, now, False, lc.DEFAULT_POLICY, stats, section="mechanism_fires", subdir="mechanism-fires",
                   stat_prefix="mechanism_fires")
    assert stats["mechanism_fires_compressed"] == 1 and not old.exists()
    assert (d / "archive" / "2026-01-01.jsonl.gz").exists() and (d / "2026-12-18.jsonl").exists()
