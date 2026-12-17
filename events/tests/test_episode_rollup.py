"""H 纪要分层：确定性汇总、旧格式降级、project 当前状态、可选模型步骤、条目级相对时间、summaries 表路径定位。"""
import os
import subprocess
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import episode_rollup as er  # noqa: E402
import episode_schema as es  # noqa: E402
import handoff as ho  # noqa: E402
import summarize as sm  # noqa: E402
from test_summarize import FakeStore  # noqa: E402

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
A, B, C, D = "T:codex/aaaaaaaa/1", "T:codex/aaaaaaaa/2", "T:codex/bbbbbbbb/1", "T:codex/bbbbbbbb/2"


def doc_a():
    d = es.empty_doc()
    d["project"] = "演示"
    d["intent_invariants"] = [{"id": "I-1", "kind": "prohibition", "text": "不要改线上库", "anchors": [A]}]
    d["decisions"] = [{"id": "D-1", "text": "用方案B", "reason": "更快", "anchors": [A]}]
    d["timeline"] = [{"id": "L-1", "text": "实现导出功能", "state": "in_progress", "anchors": [B]}]
    d["blockers_next"] = [{"id": "B-1", "kind": "next", "text": "写测试", "anchors": [B]}]
    d["evidence_anchors"] = [{"anchor": A, "text": "x"}]
    return d


def doc_b():
    d = es.empty_doc()
    d["project"] = "演示"
    d["decisions"] = [{"id": "D-1", "text": "用方案B。", "reason": "更快", "anchors": [C]}]
    d["timeline"] = [{"id": "L-1", "text": "实现导出功能", "state": "done", "anchors": [D]}]
    d["blockers_next"] = [{"id": "B-1", "kind": "next", "text": "写测试", "status": "closed", "anchors": [D]}, {"id": "B-2", "kind": "blocker", "text": "缺少账号", "anchors": [D]}]
    d["evidence_anchors"] = [{"anchor": A, "text": "x"}, {"anchor": C, "text": "y"}]
    return d


def kids():
    return [{"key": "codex:aaaaaaaa", "period_end": "2026-12-16", "doc": doc_a()}, {"key": "codex:bbbbbbbb", "period_end": "2026-12-17", "doc": doc_b()}]


def test_merge_dedupes_unions_anchors_and_takes_latest_state():
    out = er.merge_children(kids(), level="day", key="2026-12-17", now=NOW)
    assert len(out["decisions"]) == 1 and sorted(out["decisions"][0]["anchors"]) == [A, C] and out["decisions"][0]["seen_in"] == 2
    tl = out["timeline"]
    assert len(tl) == 1 and tl[0]["state"] == "done" and sorted(tl[0]["anchors"]) == [B, D]
    nxt = next(i for i in out["blockers_next"] if i["text"] == "写测试")
    assert nxt["status"] == "closed"
    assert [i["anchor"] for i in out["evidence_anchors"]] == [A, C]
    assert out["decisions"][0]["origins"] == ["codex:aaaaaaaa#D-1", "codex:bbbbbbbb#D-1"]
    allowed = {A, B, C, D}
    assert es.validate_doc(out, allowed)["ok"]  # 汇总结果仍满足六栏校验


def test_project_current_state_lists_open_things_only():
    out = er.build_level(kids(), level="project", key="演示", project="演示", now=NOW)
    kinds = {(i["kind"], i["text"]) for i in out["current_state"]}
    assert ("blocker", "缺少账号") in kinds and ("prohibition", "不要改线上库") in kinds
    assert not any(t == "写测试" or t == "实现导出功能" for _, t in kinds)  # 已关闭/已完成的不进当前状态
    assert "## 当前状态" in er.render_rollup(out)


def test_legacy_children_degrade_honestly():
    legacy = es.parse_legacy("## 项目：演示\n## 要点\n- 修好了登录页 [T:codex/cccccccc/1]\n## 回合\n- T:1|做了登录页\n")
    out = er.merge_children([{"key": "codex:cccccccc", "period_end": "2026-12-15", "doc": legacy}], level="day", key="2026-12-15", now=NOW)
    assert out["degraded_children"] == ["codex:cccccccc"] and out["legacy_points"][0]["text"] == "修好了登录页"
    assert out["decisions"] == [] and [i["anchor"] for i in out["evidence_anchors"]] == ["T:codex/cccccccc/1"]
    assert "旧格式要点" in er.render_rollup(out)


def test_rollup_never_calls_model_by_default_and_optional_merge_is_guarded(monkeypatch):
    calls = []
    llm = lambda s, u: (calls.append(1), '{"groups": [["D-1", "D-2"], ["D-1", "X-9"]]}')[1]
    a, b = doc_a(), doc_b()
    b["decisions"] = [{"id": "D-1", "text": "改用方案乙", "anchors": [C]}]
    ch = [{"key": "k1", "period_end": "2026-12-16", "doc": a}, {"key": "k2", "period_end": "2026-12-17", "doc": b}]
    monkeypatch.delenv("EP_EPISODE_ROLLUP_LLM", raising=False)
    er.build_level(ch, level="day", key="d", llm=llm, now=NOW)
    assert calls == []
    monkeypatch.setenv("EP_EPISODE_ROLLUP_LLM", "1")
    out = er.build_level(ch, level="day", key="d", llm=llm, now=NOW)
    dec = out["decisions"]
    assert len(dec) == 2 and dec[1]["status"] == "superseded" and sorted(dec[0]["anchors"]) == [A, C] and out["stats"]["calls"] >= 1


def test_repair_hook_only_for_incomplete_children():
    fixed = []
    def repair(child):
        fixed.append(child["key"]); return doc_b()
    ch = [{"key": "ok", "period_end": "2026-12-16", "doc": doc_a(), "status": "ok"}, {"key": "bad", "period_end": "2026-12-17", "doc": es.empty_doc(), "status": "schema_incomplete"}]
    out = er.build_level(ch, level="day", key="d", repair=repair, now=NOW)
    assert fixed == ["bad"] and out["stats"]["repaired"] == 1 and len(out["decisions"]) == 1


def test_relative_time_uses_each_items_own_turn():
    t1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)   # 周二
    t9 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)  # 会话最后一回合
    ref = es.turn_ref({A: t1, B: t9}, t9)
    d = es.empty_doc()
    d["timeline"] = [{"text": "下周三交付", "when_raw": "下周三", "anchors": [A], "state": "in_progress"},
                     {"text": "下周三复查", "when_raw": "下周三", "anchors": [B], "state": "in_progress"}]
    out = es.normalize(d, NOW, ref)
    first, last = out["timeline"]
    assert first["when_abs"].startswith("2026-12-09") and last["when_abs"].startswith("2026-12-23")
    # 不传可调用时保持原行为（所有条目同一个参照）
    same = es.normalize(d, NOW, t9)
    assert same["timeline"][0]["when_abs"] == same["timeline"][1]["when_abs"]


def test_find_summary_file_uses_table_path_without_scanning(tmp_path, monkeypatch):
    root = tmp_path / "sum"
    (root / "session/2026-12").mkdir(parents=True)
    target = root / "session/2026-12/x.md"
    target.write_text("---\nkey: codex:abcd1234\n---\nbody", encoding="utf-8")
    monkeypatch.setattr(os, "walk", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该扫目录")))
    assert ho.find_summary_file("codex:abcd1234", str(root), path_lookup=lambda sid: "session/2026-12/x.md") == str(target)
    monkeypatch.undo()
    # 表里没有 -> 退回扫描
    assert ho.find_summary_file("codex:abcd1234", str(root), path_lookup=lambda sid: None) == str(target)


def test_write_level_is_idempotent_and_uses_store(tmp_path):
    root = str(tmp_path / "sum")
    sm.git_init(root)
    store = FakeStore()
    args = dict(level="day", key="2026-12-17", children=kids(), store=store, root=root, rel_path="day/2026-12-17.md", period=("2026-12-17", "2026-12-17"), project_keys=["演示"], now=NOW)
    first = er.write_level(**args)
    again = er.write_level(**args)
    assert first["action"] == "written" and again["action"] == "skipped"
    text = open(os.path.join(root, "day/2026-12-17.md"), encoding="utf-8").read()
    assert es.load_any(text)["rollup"]["level"] == "day" and sm.validate(text.split("---\n", 2)[2].split("<!--EP-EPISODE-JSON")[0], {A, B, C, D})["ok"] is not None


def test_switch_off_keeps_old_behaviour(monkeypatch):
    monkeypatch.delenv("EP_EPISODE_ROLLUP", raising=False)
    assert er.enabled() is False


def test_write_level_keeps_user_edited_lines_when_it_overwrites(tmp_path):
    """C7：汇总层覆盖写时保留用户手改的行与"用户确认"段（沿用旧 generate 路径的做法）。"""
    root = str(tmp_path / "sum")
    sm.git_init(root)
    store = FakeStore()
    args = dict(level="day", key="2026-12-17", children=kids()[:1], store=store, root=root, rel_path="day/2026-12-17.md",
                period=("2026-12-17", "2026-12-17"), project_keys=["演示"], now=NOW)
    assert er.write_level(**args)["action"] == "written"
    path = os.path.join(root, "day/2026-12-17.md")
    text = open(path, encoding="utf-8").read()
    with open(path, "w", encoding="utf-8") as fh:               # 用户在文件里手写两行：一行加在正文，一行放"用户确认"段
        fh.write(text.rstrip("\n") + "\n手改的备注：这天的方案以我的批注为准\n\n" + sm.USER_SECTION + "\n用户确认：不要自动合并\n")
    args["children"] = kids()                                   # 下层变了 -> 会覆盖写
    out = er.write_level(**args)
    new_text = open(path, encoding="utf-8").read()
    assert out["action"] == "written" and out["user_lines_kept"] == 2
    assert "手改的备注：这天的方案以我的批注为准" in new_text and "用户确认：不要自动合并" in new_text
    assert new_text.count("手改的备注") == 1 and new_text.count(sm.USER_SECTION) == 1
    assert es.load_any(new_text)["rollup"]["level"] == "day"    # 内嵌结构仍可解析
    third = er.write_level(**dict(args, children=kids()[:1]))   # 再次覆盖：仍保留，且不重复
    assert open(path, encoding="utf-8").read().count("用户确认：不要自动合并") == 1 and third["user_lines_kept"] >= 2


def test_write_level_without_user_edits_is_unchanged(tmp_path):
    root = str(tmp_path / "sum")
    sm.git_init(root)
    args = dict(level="day", key="2026-12-17", children=kids(), store=FakeStore(), root=root, rel_path="day/2026-12-17.md",
                period=("2026-12-17", "2026-12-17"), project_keys=["演示"], now=NOW)
    out = er.write_level(**args)
    assert out["user_lines_kept"] == 0
    assert sm.USER_SECTION not in open(os.path.join(root, "day/2026-12-17.md"), encoding="utf-8").read()
