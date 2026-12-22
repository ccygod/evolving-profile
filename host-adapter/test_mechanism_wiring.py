"""登记表写着“有触发记录点”的机制，代码里必须真的有；窄开关只关“挑选”这一步。"""
import json
from pathlib import Path

import guidance_entry as G

REPO = Path(__file__).resolve().parents[1]
REGISTRY = json.loads((REPO / "config" / "mechanism-registry.json").read_text(encoding="utf-8"))["mechanisms"]


def test_every_crutch_declares_a_fire_point_that_exists():
    bad = []
    for m in REGISTRY:
        if m["class"] != "crutch":
            continue
        point = m.get("fire_point") or {}
        if point.get("wired"):
            text = (REPO / point["file"]).read_text(encoding="utf-8")
            if f'"{m["id"]}"' not in text and f"'{m['id']}'" not in text:
                bad.append(m["id"])
        elif not point.get("why"):
            bad.append(m["id"])
    assert bad == []


def test_only_crutches_carry_ablation_and_auto_retire_is_workaround_only():
    for m in REGISTRY:
        ab = m.get("ablation")
        if ab:
            assert m["class"] == "crutch" and ab["on"].keys() == ab["off"].keys() and ab["on"] != ab["off"]
            assert not ab.get("auto_retire") or m["kind"] == "model_workaround"


def test_entry_relevance_switch_expands_everything(monkeypatch):
    rows = [{"id": f"u{i}", "revision": "1", "text": t} for i, t in enumerate(["写周报先列结论", "数据库连接前先断言库名"])]
    result = {"included": rows, "stable_profile": [], "deferred": [], "coverage": "complete"}
    monkeypatch.setenv("EP_ENTRY_PREF_RELEVANCE", "0")
    assert G.entry_relevance_enabled() is False
    monkeypatch.delenv("EP_ENTRY_PREF_RELEVANCE")
    assert G.entry_relevance_enabled() is True
    text, _ = G.render_entry(result, "今天天气", relevance=False)
    assert all(r["text"] in text for r in rows)
