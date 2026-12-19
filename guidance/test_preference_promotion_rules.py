"""WP-806：独立证据折算、同槽位检查、临时性指示词扫描；三个开关关着时行为不变。全部使用虚构数据。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import consolidate_units as cu  # noqa: E402
import preference_governance as gov  # noqa: E402
import preference_promotion as pp  # noqa: E402
import preference_promotion_rules as rules  # noqa: E402
import replay_promotion_rules as replay  # noqa: E402
import preference_write_guards as w  # noqa: E402

SWITCHES = ("promotion_independent_evidence", "promotion_same_slot_check", "one_off_marker_scan")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in SWITCHES:
        monkeypatch.delenv("EP_PREF_" + name.upper(), raising=False)


def on(monkeypatch, *names):
    for name in names:
        monkeypatch.setenv("EP_PREF_" + name.upper(), "1")


def ref(at, session, project="proj-a", task_class=None, role="user", **extra):
    record = {"transcript_path": f"/home/u/.codex/sessions/{session}.jsonl", "recorded_at": at, "session_id": session, "project": project}
    if task_class:
        record["task_class"] = task_class
    return {"memory_id": f"m-{session}-{at}", "stored_role": role, "event_at": at, "source_record": record, **extra}


def unit(uid, refs, **fields):
    base = {"id": uid, "revision": "v-" + uid, "text": "虚构偏好 " + uid, "applies_when": ["写文档"], "exceptions": [],
            "scope": {}, "primary_category": "delivery", "nature": "explicit_requirement", "scope_level": "domain",
            "preference_kind": "visual_presentation", "polarity": "require", "evidence_refs": refs,
            "governance": {"tier": "situational", "tier_basis": "single_source_project", "scope": {"media": ["report"], "domains": ["doc"]}},
            "preference_audit": {"state": "approved"}}
    base.update(fields)
    return base


def plan_of(u):
    return {r["id"]: r for r in pp.plan_promotions([u])}[u["id"]]


# ---- 1. 独立证据 ----

def test_ten_expressions_in_one_session_count_once(monkeypatch):
    on(monkeypatch, "promotion_independent_evidence")
    refs = [ref(f"2026-12-01T10:{m:02d}:00Z", "s1") for m in range(10)]
    row = plan_of(unit("a", refs))
    assert row["promote"] is False and row["rules"]["independent_count"] == 1
    assert row["rules"]["collapsed"]["same_session"] == 9
    assert any(m.startswith("need_two_independent_evidence") for m in row["rules"]["missing"])


def test_gap_under_24h_counts_once_and_over_24h_counts_twice(monkeypatch):
    on(monkeypatch, "promotion_independent_evidence")
    close = unit("c", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-02T09:00:00Z", "s2", "pb")])
    far = unit("f", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-02T10:00:00Z", "s2", "pb")])
    assert plan_of(close)["rules"]["collapsed"]["within_gap"] == 1 and plan_of(close)["promote"] is False
    assert plan_of(far)["promote"] is True and plan_of(far)["rules"]["target_level"] == "cross_project"


def test_two_sessions_in_the_same_project_cannot_promote_to_cross_project(monkeypatch):
    on(monkeypatch, "promotion_independent_evidence")
    row = plan_of(unit("p", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-05T10:00:00Z", "s2", "pa")]))
    assert row["promote"] is False and row["rules"]["independent_count"] == 2 and row["rules"]["projects"] == 1
    assert "need_cross_project:projects_1_of_2" in row["rules"]["missing"] and row["held_back"].startswith("rules:")


def test_missing_project_field_blocks_instead_of_guessing(monkeypatch):
    on(monkeypatch, "promotion_independent_evidence")
    refs = [ref("2026-12-01T10:00:00Z", "s1", None), ref("2026-12-05T10:00:00Z", "s2", None)]
    assert plan_of(unit("n", refs))["promote"] is False


def test_global_needs_cross_project_and_two_task_classes(monkeypatch):
    on(monkeypatch, "promotion_independent_evidence")
    no_class = unit("g1", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-05T10:00:00Z", "s2", "pb")], scope_level="global")
    one_class = unit("g2", [ref("2026-12-01T10:00:00Z", "s1", "pa", "bid"), ref("2026-12-05T10:00:00Z", "s2", "pb", "bid")], scope_level="global")
    two = unit("g3", [ref("2026-12-01T10:00:00Z", "s1", "pa", "bid"), ref("2026-12-05T10:00:00Z", "s2", "pb", "report")], scope_level="global")
    assert plan_of(no_class)["promote"] is False and "need_global_task_classes:classes_0_of_2" in plan_of(no_class)["rules"]["missing"]
    assert plan_of(one_class)["promote"] is False
    assert plan_of(two)["promote"] is True and plan_of(two)["rules"]["target_level"] == "global"


def test_apply_records_the_rules_for_promoted_and_the_missing_for_held(monkeypatch, tmp_path):
    on(monkeypatch, "promotion_independent_evidence")
    import preference_backfill as bf
    from repository import GuidanceRepository
    good = unit("a", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-05T10:00:00Z", "s2", "pb")])
    bad = unit("b", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-01T11:00:00Z", "s1", "pa")])
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank-test")
    for row in (good, bad):
        repo.store_active_unit_for_migration({k: v for k, v in row.items() if k != "preference_audit"})
        repo.set_unit_audit(row["id"], row["revision"], {"state": "approved", "reason": "fixture"})
    units = bf.read_units(tmp_path / "g.sqlite3", immutable=False)
    work = bf.Workdir(tmp_path / "work", "promote")
    pp.apply_promotions(repo, {u["id"]: u for u in units}, pp.plan_promotions(units), work)
    now = {u["id"]: u for u in repo.active_units()}
    assert now["a"]["governance"]["promotion"]["rules"]["independent_count"] == 2
    assert now["b"]["governance"]["tier"] == "situational"
    held = json.loads((tmp_path / "work" / "promotion-held.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert held["items"][0]["id"] == "b" and held["items"][0]["missing"]
    assert "虚构偏好" not in json.dumps(held, ensure_ascii=False)


# ---- 2. 同槽位 ----

def test_opposite_direction_never_corroborates_and_flags_a_potential_conflict(monkeypatch):
    on(monkeypatch, "promotion_same_slot_check")
    refs = [ref("2026-12-01T10:00:00Z", "s1"), ref("2026-12-05T10:00:00Z", "s2", polarity="forbid")]
    row = plan_of(unit("o", refs))
    assert row["promote"] is False and row["potential_conflict"] is True
    assert row["rules"]["slot_dropped"]["opposite"] == 1 and row["groups"] == 1


def test_different_object_does_not_corroborate(monkeypatch):
    on(monkeypatch, "promotion_same_slot_check")
    refs = [ref("2026-12-01T10:00:00Z", "s1"), ref("2026-12-05T10:00:00Z", "s2", slot_object="delivery-method")]
    refs[0]["slot_object"] = "title-format"
    u = unit("d", refs, slot_object="title-format")
    row = plan_of(u)
    assert row["rules"]["slot_dropped"]["different_object"] == 1 and row["promote"] is False


def test_missing_slot_fields_are_uncertain_and_do_not_corroborate(monkeypatch):
    on(monkeypatch, "promotion_same_slot_check")
    u = unit("u", [ref("2026-12-01T10:00:00Z", "s1"), ref("2026-12-05T10:00:00Z", "s2")], polarity=None)
    row = plan_of(u)
    assert row["promote"] is False and row["groups"] == 0
    assert row["rules"]["missing"][0].startswith("slot_uncertain")
    coarse = unit("k", [], governance={"tier": "situational", "scope": {}})
    assert rules.slot_of(coarse)["certain"] is False                      # 只有 preference_kind、没有媒介/领域：不够


def test_slot_relation_is_structured_and_ignores_wording():
    a = unit("a", [], text="标题要加粗", slot_object="title-format")
    b = unit("b", [], text="完全不同的措辞", slot_object="Title Format")
    c = unit("c", [], text="标题要加粗", slot_object="title-format", polarity="forbid")
    assert rules.slot_relation(a, b) == "same" and rules.slot_relation(a, c) == "opposite"
    assert rules.slot_relation(a, unit("z", [], polarity="neutral")) == "uncertain"


def test_consolidation_keeps_similar_but_opposite_or_different_units_apart(monkeypatch):
    base = [unit("a", [], slot_object="title-format"), unit("b", [], slot_object="title-format"),
            unit("c", [], slot_object="title-format", polarity="forbid"), unit("d", [], slot_object="color-theme")]
    vectors = [[1.0, 0.0], [1.0, 0.0], [1.0, 0.0], [1.0, 0.0]] + [[0.0, 1.0]] * 0
    monkeypatch.setattr(cu, "CENTERING_MIN_DOCUMENTS", 1)
    monkeypatch.setattr(cu, "centered_vectors", lambda v: v)
    off = cu.plan(base, vectors, 0.7)
    assert {u["id"] for u in off[0]["duplicates"]} | {off[0]["canonical"]["id"]} == {"a", "b", "c", "d"}   # 关：纯相似度，全并
    on(monkeypatch, "promotion_same_slot_check")
    got = cu.plan(base, vectors, 0.7)
    assert len(got) == 1 and {u["id"] for u in got[0]["duplicates"]} | {got[0]["canonical"]["id"]} == {"a", "b"}
    assert cu.potential_conflicts(base, vectors, 0.7) == [{"left": "a", "right": "c", "basis": "slot_opposite_direction"},
                                                         {"left": "b", "right": "c", "basis": "slot_opposite_direction"}]


# ---- 3. 临时性指示词 ----

def candidate(**fields):
    return {"scope_level": "global", "validity_kind": "stable", **fields}


@pytest.mark.parametrize("text,marker", [("这次先用蓝色", "这次"), ("先这样，之后再改", "先这样"), ("今天标题别加粗", "今天"),
                                         ("赶时间，直接套现成模板", "赶时间"), ("测试挂了，先别写文档", "测试挂"),
                                         ("use blue for now", "for now"), ("tests are failing, skip lint", "tests are failing")])
def test_temporary_markers_downgrade_a_long_term_label(text, marker):
    result = rules.downgrade_if_one_off(candidate(), None, [text])
    assert result and result["action"] == w.HOLD_TEMPORARY and result["scope"] == "session_only"
    assert any(marker in m for m in result["one_off_scan"]["markers"])


@pytest.mark.parametrize("text", ["我一直习惯先写结论", "我习惯先写结论再写过程", "先写结论，后写过程", "每次先给结论再讲细节",
                                  "首先列出目标", "优先使用中文", "I always put the conclusion first", "以后都先给状态总结"])
def test_habits_and_ordinary_words_are_not_downgraded(text):
    assert rules.downgrade_if_one_off(candidate(), None, [text]) is None


def test_no_downgrade_when_not_labelled_long_term_or_when_any_quote_is_not_temporary():
    assert rules.downgrade_if_one_off(candidate(scope_level="project", validity_kind="context_sensitive"), None, ["这次先用蓝色"]) is None
    assert rules.downgrade_if_one_off(candidate(), None, ["这次先用蓝色", "标题统一用蓝色"]) is None
    assert rules.downgrade_if_one_off(candidate(scope_level="project", validity_kind="x"), {"action": w.STABLE}, ["暂时用蓝色"])


def test_the_scan_is_wired_into_publishing_only_through_its_own_switch():
    text = Path(__file__).with_name("publish_observation_guidance.py").read_text(encoding="utf-8")
    assert 'one_off_scan_on = switch("one_off_marker_scan", governance)' in text and "if one_off_scan_on:" in text


# ---- 4. 开关关着时行为不变 ----

def test_all_switches_default_off_and_plan_rows_are_unchanged():
    assert not any(gov.switch(name) for name in SWITCHES)
    u = unit("a", [ref("2026-12-01T10:00:00Z", "s1"), ref("2026-12-01T11:00:00Z", "s1")])
    row = plan_of(u)
    assert set(row) == {"id", "revision", "promote", "score", "groups", "hosts", "anchored", "from_basis", "held_back"}
    legacy = w.independence(w.signals_from_locators(pp.evidence_locators(u), True))
    assert (row["promote"], row["score"], row["groups"]) == (legacy["promote"], legacy["score"], legacy["groups"])
    assert cu._slot_gate() is None and cu.potential_conflicts([u], [[1.0]]) == []


# ---- 5. 回放脚本 ----

def test_replay_reports_only_counts(tmp_path):
    promoted_ok = unit("ok", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-05T10:00:00Z", "s2", "pb")])
    promoted_same = unit("same", [ref("2026-12-01T10:00:00Z", "s1", "pa"), ref("2026-12-01T10:30:00Z", "s1", "pa")])
    for row in (promoted_ok, promoted_same):
        row["governance"]["tier_basis"] = "second_independent_signal"
    out = replay.replay([promoted_ok, promoted_same, unit("other", [])])
    assert out["promoted_units"] == 2 and out["would_not_have_been_promoted"] == 1 and out["would_still_promote"] == 1
    assert "need_two_independent_evidence" in out["reasons"]
    dumped = json.dumps(out, ensure_ascii=False)
    assert "虚构偏好" not in dumped and '"same"' not in dumped and "m-s1" not in dumped


def test_replay_refuses_a_wrong_database(tmp_path):
    wrong = tmp_path / "other.sqlite3"
    wrong.write_text("")
    with pytest.raises(SystemExit):
        replay.assert_target(wrong, "guidance.sqlite3")
    with pytest.raises(SystemExit):
        replay.assert_target(tmp_path / "guidance.sqlite3", "guidance.sqlite3")
