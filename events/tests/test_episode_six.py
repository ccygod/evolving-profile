"""M4 G1/G2/G6 tests: no model, no network. llm is a stub."""
import json, os, subprocess, sys
from datetime import datetime, timedelta, timezone
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import episode_schema as es  # noqa: E402
import episode_six as e6  # noqa: E402
import handoff as ho  # noqa: E402
import summarize as sm  # noqa: E402
from test_summarize import FakeStore, items3, NOW  # noqa: E402

A1, A2, A3 = "T:codex/019ff45f/1", "T:codex/019ff45f/2", "T:codex/019ff45f/3"
ALLOWED = {A1, A2, A3}


def good_doc():
    return {"project": "演示项目",
            "intent_invariants": [{"kind": "goal", "text": "做出测评平台", "anchors": [A1]},
                                  {"kind": "prohibition", "text": "不要改线上库", "anchors": [A2]}],
            "decisions": [{"text": "用方案B", "reason": "更快", "anchors": [A2]}],
            "evidence_anchors": [{"anchor": A1, "text": "用户提出目标"}],
            "rejected_paths": [{"text": "方案A", "reason": "太慢", "anchors": [A2]}],
            "blockers_next": [{"kind": "next", "text": "写测试", "anchors": [A3]}],
            "timeline": [{"state": "in_progress", "text": "实现中", "when_raw": "下周三", "anchors": [A3]}]}


def seq_llm(*outs):
    calls = []
    it = iter(outs)

    def llm(system, user):
        calls.append((system, user))
        o = next(it)
        return o if isinstance(o, str) else json.dumps(o, ensure_ascii=False)
    llm.calls = calls
    return llm


def test_validate_ok_and_missing_column_and_missing_anchor():
    assert es.validate_doc(good_doc(), ALLOWED)["ok"]
    d = good_doc(); del d["rejected_paths"]
    v = es.validate_doc(d, ALLOWED)
    assert not v["ok"] and v["missing_columns"] == ["rejected_paths"]
    d = good_doc(); d["decisions"][0]["anchors"] = []
    v = es.validate_doc(d, ALLOWED)
    assert not v["ok"] and v["bad_items"][0][0] == "decisions" and len(v["kept"]["decisions"]) == 0
    d = good_doc(); d["decisions"][0]["anchors"] = ["T:x/y/9"]
    assert not es.validate_doc(d, ALLOWED)["ok"]
    assert not es.validate_doc("nope", ALLOWED)["ok"]


def test_empty_columns_allowed_when_key_present():
    d = {c: [] for c in es.COLUMNS}
    assert es.validate_doc(d, ALLOWED)["ok"]


def test_render_has_all_six_headings_and_anchors_pass_old_validator():
    doc = es.normalize(good_doc(), NOW, ref=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))
    text = es.render_text(doc)
    for t in es.COLUMN_TITLES.values():
        assert "## " + t in text
    assert "下周三=2026-12-23" in text  # 绝对时间由代码算
    r = sm.validate(text, ALLOWED)
    assert r["ratio"] == 1.0


def test_embed_roundtrip_and_load_any_legacy():
    doc = es.normalize(good_doc(), NOW)
    body = es.render_text(doc) + es.embed_json(doc)
    assert es.extract_json(body)["decisions"][0]["text"] == "用方案B"
    legacy = "---\nkey: codex:019ff45f-x\n---\n\n## 项目：演示\n## 要点\n- 做了A。[T:codex/019ff45f/1]\n- 做了B [T:codex/019ff45f/2]\n\n## 回合\n- T:1|一句话\n- T:2|二\n"
    d = es.load_any(legacy)
    assert d["legacy"] and d["project"] == "演示" and len(d["legacy_points"]) == 2
    assert [t["anchors"] for t in d["timeline"]] == [["T:codex/019ff45f/1"], ["T:codex/019ff45f/2"]]
    assert es.map_report(d)["lossless"] and not es.map_report(d)["classified"]


# ---- generate_six
def run(tmp_path, llm, store=None, items=None, now=NOW):
    sm.git_init(str(tmp_path))
    return e6.generate_six(key="codex:019ff45f-aaaa", items=items or items3(), llm=llm, store=store or FakeStore(),
                           root=str(tmp_path), rel_path="session/2026-11/c.md", model="m", header={"turns": 3},
                           period=("2026-11-14", "2026-11-14"), project_keys=[], now=now)


def test_generate_ok_first_try(tmp_path):
    llm = seq_llm(good_doc())
    store = FakeStore()
    r = run(tmp_path, llm, store)
    assert r["status"] == "ok" and r["calls"] == 1 and not r["retried"]
    text = open(tmp_path / "session/2026-11/c.md", encoding="utf-8").read()
    assert "schema_incomplete" not in text and es.extract_json(sm.split_front_matter(text)[1])
    assert store.calls[0][2]["project_keys"] == ["演示项目"]


def test_retry_once_then_ok(tmp_path):
    bad = good_doc(); bad["decisions"][0]["anchors"] = []
    llm = seq_llm(bad, good_doc())
    r = run(tmp_path, llm)
    assert r["status"] == "ok" and r["calls"] == 2 and r["retried"]
    assert "栏内条目无证据锚点" in llm.calls[1][1]  # 反馈附给了模型


def test_retry_fails_keeps_raw_and_flags(tmp_path):
    bad = good_doc(); bad["decisions"][0]["anchors"] = []; del bad["timeline"]
    llm = seq_llm(bad, bad)
    store = FakeStore()
    r = run(tmp_path, llm, store)
    assert r["status"] == "schema_incomplete" and r["calls"] == 2
    text = open(tmp_path / "session/2026-11/c.md", encoding="utf-8").read()
    assert "schema_incomplete: true" in text and "EP-EPISODE-RAW" in text and "做出测评平台" in text
    assert store.calls[0][2]["status"] == "schema_incomplete"


def test_unparseable_output_is_saved_not_lost(tmp_path):
    r = run(tmp_path, seq_llm("这不是JSON", "还是不是"))
    assert r["status"] == "schema_incomplete"
    assert "还是不是" in open(tmp_path / "session/2026-11/c.md", encoding="utf-8").read()


def test_same_input_is_skipped(tmp_path):
    store = FakeStore()
    run(tmp_path, seq_llm(good_doc()), store)
    r = run(tmp_path, seq_llm(), store)
    assert r["action"] == "skipped"


def test_incremental_only_touches_affected_items(tmp_path):
    store = FakeStore()
    run(tmp_path, seq_llm(good_doc()), store)
    items = items3() + [("T:codex/019ff45f/4", "回合4 完成了实现")]
    ops = {"ops": [{"op": "update", "column": "timeline", "id": "L-1", "set": {"state": "done"}, "anchors": ["T:codex/019ff45f/4"]}]}
    llm = seq_llm(ops)
    later = NOW + timedelta(hours=1)
    r = run(tmp_path, llm, store, items=items, now=later)
    assert r["mode"] == "incremental" and r["calls"] == 1
    # 送给模型的是原始新回合，不是旧纪要的渲染文本
    assert "回合4 完成了实现" in llm.calls[0][1] and "## 意图不变量" not in llm.calls[0][1]
    d = es.extract_json(sm.split_front_matter(open(tmp_path / "session/2026-11/c.md", encoding="utf-8").read())[1])
    tl = d["timeline"][0]
    assert tl["state"] == "done" and tl["updated_at"] == later.isoformat()
    assert d["decisions"][0]["updated_at"] == NOW.isoformat()  # 未受影响的条目不变
    assert d["merges_since_rebuild"] == 1


def test_apply_ops_rejects_without_evidence_and_never_flattens_in_progress():
    doc = es.normalize(good_doc(), NOW)
    ops = [{"op": "update", "column": "timeline", "id": "L-1", "set": {"state": "done"}, "anchors": []},
           {"op": "add", "column": "decisions", "item": {"text": "无锚点"}},
           {"op": "close", "column": "blockers_next", "id": "B-1", "anchors": [A3]}]
    r = es.apply_ops(doc, ops, ALLOWED, NOW)
    assert r["applied"] == 1 and len(r["rejected"]) == 2
    assert r["doc"]["timeline"][0]["state"] == "in_progress"
    assert r["doc"]["blockers_next"][0]["status"] == "closed"
    assert es.open_in_progress(r["doc"])


def test_supersede_keeps_old_item(tmp_path):
    doc = es.normalize(good_doc(), NOW)
    r = es.apply_ops(doc, [{"op": "supersede", "column": "decisions", "id": "D-1",
                            "by": {"text": "改用C", "anchors": [A3]}}], ALLOWED, NOW)
    ds = r["doc"]["decisions"]
    assert len(ds) == 2 and ds[0]["status"] == "superseded" and ds[0]["superseded_by"] == ds[1]["id"]
    assert "用方案B" not in es.render_text(r["doc"])


def test_many_rejected_ops_trigger_rebuild_from_raw(tmp_path):
    store = FakeStore()
    run(tmp_path, seq_llm(good_doc()), store)
    items = items3() + [("T:codex/019ff45f/4", "回合4")]
    bad_ops = {"ops": [{"op": "close", "column": "timeline", "id": "NOPE", "anchors": ["T:codex/019ff45f/4"]}]}
    llm = seq_llm(bad_ops, bad_ops, good_doc())
    r = run(tmp_path, llm, store, items=items, now=NOW + timedelta(hours=1))
    assert r["mode"] == "rebuild" and r["calls"] == 3
    assert "回合4" in llm.calls[2][1]  # 重修读原始回合


def test_batching_uses_incremental_not_summary_of_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "INPUT_LIMIT", 15)
    items = [("T:codex/019ff45f/%d" % i, "回合%d 内容内容内容内容" % i) for i in (1, 2, 3)]
    first = {c: [] for c in es.COLUMNS}
    first["decisions"] = [{"text": "d1", "anchors": ["T:codex/019ff45f/1"]}]
    ops = {"ops": [{"op": "add", "column": "decisions", "item": {"text": "d2", "anchors": ["T:codex/019ff45f/2"]}}]}
    llm = seq_llm(first, ops, {"ops": []})
    stats = {"calls": 0}
    doc, complete, raw, retried = e6.build_new_doc(items, llm, NOW, NOW, stats)
    assert complete and stats["calls"] == 3
    assert [d["text"] for d in doc["decisions"]] == ["d1", "d2"]
    assert all("## 意图不变量" not in u for _, u in llm.calls)  # 后续批读的是原始回合
    assert "回合2" in llm.calls[1][1] and "回合3" in llm.calls[2][1]


def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("EP_EPISODE_SIX_COLUMN", raising=False)
    assert not e6.enabled()
    monkeypatch.setenv("EP_EPISODE_SIX_COLUMN", "1")
    assert e6.enabled()


# ---- handoff
def card_doc():
    return es.normalize(good_doc(), NOW, ref=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))


def test_card_fields_and_prohibitions_never_truncated():
    doc = card_doc()
    for i in range(30):
        doc["decisions"].append({"text": "决定%d" % i + "很长" * 20, "anchors": [A1], "status": "active", "updated_at": NOW.isoformat()})
    c = ho.build_card(doc, max_chars=300)
    assert c["goal"] == ["做出测评平台"] and c["prohibitions"] == ["不要改线上库"]
    assert c["truncated"] and A2 in c["source_ids"] + [A2]
    assert "不要改线上库" in ho.render_card(c)
    assert any(p.startswith("进行中") for p in c["progress"])
    assert c["next_steps"] == ["写测试"]


def test_card_excludes_superseded_and_closed():
    doc = card_doc()
    doc["decisions"][0]["status"] = "superseded"
    doc["blockers_next"][0]["status"] = "closed"
    c = ho.build_card(doc, 2000)
    assert c["decisions"] == [] and c["next_steps"] == []


def test_card_length_cap_default_and_env(monkeypatch):
    monkeypatch.setenv("EP_HANDOFF_MAX_CHARS", "500")
    assert ho.max_chars_default() == 500


def test_handoff_card_by_session_id_new_and_legacy(tmp_path):
    root = tmp_path / "s"
    (root / "session/2026-11").mkdir(parents=True)
    doc = card_doc()
    fm = sm.render_front_matter({"level": "session", "key": "codex:019ff45f-aaaa"})
    (root / "session/2026-11/a.md").write_text(fm + "\n" + es.render_text(doc) + es.embed_json(doc), encoding="utf-8")
    legacy = sm.render_front_matter({"level": "session", "key": "codex:0aaaaaaa-bbbb"}) + "\n## 要点\n- 旧要点 [T:codex/0aaaaaaa/1]\n\n## 回合\n- T:1|旧回合\n"
    (root / "session/2026-11/b.md").write_text(legacy, encoding="utf-8")
    c = ho.handoff_card("codex:019ff45f-aaaa", str(root))
    assert c["found"] and c["source"] == "episode_v1" and c["prohibitions"]
    c2 = ho.handoff_card("0aaaaaaa", str(root))
    assert c2["found"] and c2["degraded"] and c2["prohibitions"] == []
    assert not ho.handoff_card("nope", str(root))["found"]
    assert ho.main(["--session", "019ff45f", "--root", str(root), "--format", "json"]) == 0


def test_rejected_ops_are_asked_again_once_and_only_they(tmp_path):
    store = FakeStore()
    run(tmp_path, seq_llm(good_doc()), store)
    a4 = "T:codex/019ff45f/4"
    items = items3() + [(a4, "回合4 改用方案C，实现完成")]
    first = {"ops": [{"op": "update", "column": "timeline", "id": "L-1", "set": {"state": "done"}, "anchors": [a4]},
                     {"op": "add", "column": "decisions", "item": {"text": "用方案C"}}]}
    fixed = {"ops": [{"op": "add", "column": "decisions", "item": {"text": "用方案C", "anchors": [a4]}}]}
    llm = seq_llm(first, fixed)
    r = run(tmp_path, llm, store, items=items, now=NOW + timedelta(hours=1))
    assert r["mode"] == "incremental" and r["status"] == "ok" and r["calls"] == 2
    assert "栏内条目无证据锚点" in llm.calls[1][1] and '"L-1"' not in llm.calls[1][1].split("被拒收")[1]
    d = es.extract_json(open(tmp_path / "session/2026-11/c.md", encoding="utf-8").read())
    assert d["timeline"][0]["state"] == "done" and [x["text"] for x in d["decisions"]] == ["用方案B", "用方案C"]


def test_ops_still_rejected_leave_their_reason_in_the_file(tmp_path):
    store = FakeStore()
    run(tmp_path, seq_llm(good_doc()), store)
    a4 = "T:codex/019ff45f/4"
    good = {"op": "update", "column": "timeline", "id": "L-1", "set": {"state": "done"}, "anchors": [a4]}
    bad = {"op": "add", "column": "decisions", "item": {"text": "没有依据的决定"}}
    r = run(tmp_path, seq_llm({"ops": [good, bad]}, {"ops": [bad]}), store, items=items3() + [(a4, "回合4")], now=NOW + timedelta(hours=1))
    text = open(tmp_path / "session/2026-11/c.md", encoding="utf-8").read()
    assert r["status"] == "schema_incomplete" and "没有依据的决定" in text.split("EP-EPISODE-RAW")[1]


def test_a_finished_goal_leaves_the_card():
    doc = good_doc()
    doc["intent_invariants"].append({"kind": "goal", "text": "早已做完的目标", "status": "closed", "anchors": [A1]})
    assert es.validate_doc(doc, ALLOWED)["ok"]
    assert ho.build_card(es.normalize(doc, NOW))["goal"] == ["做出测评平台"]
    for name in ("session_six", "session_six_delta"):
        assert "目标" in e6.read_prompt(name) and "close" in e6.read_prompt(name)


def test_card_says_which_goals_and_steps_are_old():
    doc = es.normalize(good_doc(), NOW)
    doc["covered"] = ["T:codex/019ff45f/%d" % n for n in range(1, 41)]
    doc["intent_invariants"].append({"id": "I-9", "kind": "goal", "text": "新目标", "status": "active", "anchors": ["T:codex/019ff45f/38"]})
    card = ho.build_card(doc)
    assert card["goal"][0] == "新目标" and card["goal"][1].startswith("（第1轮提出，之后未更新") and card["goal"][1].endswith("做出测评平台")
    assert card["next_steps"][0].startswith("（第3轮提出") and card["prohibitions"] == ["不要改线上库"]


def test_card_keeps_the_last_request_when_the_summary_has_caught_up(tmp_path):
    run(tmp_path, seq_llm(good_doc()), FakeStore())
    asked = []

    def tail(key, after_turn, after_time):
        asked.append(after_turn)
        return {"turns": [{"turn_seq": 3, "request": "继续修复", "answer": "修好了", "status": "done"}], "total": 1, "covered_to": 2} if after_turn == 2 else None
    card = ho.handoff_card("codex:019ff45f", str(tmp_path), path_lookup=lambda s: "session/2026-11/c.md", tail_fetch=tail)
    assert asked == [3, 2] and card["recent"] == ["第3轮 用户：继续修复 ｜答复：修好了"] and card["recent_note"] == ""
