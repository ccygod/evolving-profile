"""F9 情境层升级路径与“不阻塞”：第二个独立信号才升级、同宿主同日只算一次、可回退、没有任何需要提问的动作。虚构数据。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import preference_backfill as bf  # noqa: E402
import preference_promotion as pp  # noqa: E402
import preference_write_guards as w  # noqa: E402
from repository import GuidanceRepository  # noqa: E402


def ref(day, host_path="/home/u/.codex/sessions/x.jsonl", role="user"):
    return {"memory_id": "m" + day, "stored_role": role, "event_at": day + "T10:00:00Z",
            "source_record": {"transcript_path": host_path, "recorded_at": day + "T10:00:00Z"}}


def unit(uid, refs, nature="explicit_requirement", basis="single_source_project", tier="situational"):
    return {"id": uid, "revision": "v-" + uid, "text": "示例偏好 " + uid, "applies_when": ["写文档"], "exceptions": [], "scope": {},
            "primary_category": "delivery", "nature": nature, "scope_level": "global", "evidence_refs": refs,
            "governance": {"tier": tier, "tier_basis": basis, "scope": {}}, "preference_audit": {"state": "approved"}}


def test_second_independent_day_promotes_but_the_same_day_does_not():
    two_days = unit("a", [ref("2026-12-01"), ref("2026-12-03")])
    same_day = unit("b", [ref("2026-12-01"), ref("2026-12-01")])
    one = unit("c", [ref("2026-12-01")])
    plan = {r["id"]: r for r in pp.plan_promotions([two_days, same_day, one])}
    assert plan["a"]["promote"] is True and plan["a"]["groups"] == 2
    assert plan["b"]["promote"] is False and plan["b"]["groups"] == 1                    # 同宿主同日只算一次
    assert plan["c"]["promote"] is False


def test_assistant_quotes_and_task_local_never_promote_and_stable_is_skipped():
    assistant = unit("d", [ref("2026-12-01", role="assistant"), ref("2026-12-03", role="assistant")])
    local = unit("e", [ref("2026-12-01"), ref("2026-12-03")], nature="task_local")
    stable = unit("f", [ref("2026-12-01"), ref("2026-12-03")], tier="stable")
    plan = {r["id"]: r for r in pp.plan_promotions([assistant, local, stable])}
    assert plan["d"]["promote"] is False and "e" not in plan and "f" not in plan


def test_hosts_are_read_from_the_transcript_path_and_cross_host_adds_weight():
    cross = unit("g", [ref("2026-12-01", "/u/.codex/a.jsonl"), ref("2026-12-01", "/u/.claude/b.jsonl")])
    row = pp.plan_promotions([cross])[0]
    assert row["hosts"] == ["claude-code", "codex"] and row["promote"] is True


def test_apply_writes_a_reversible_derived_revision_and_keeps_the_history(tmp_path):
    rows = [unit("a", [ref("2026-12-01"), ref("2026-12-03")]), unit("c", [ref("2026-12-01")])]
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank-test")
    for row in rows:
        repo.store_active_unit_for_migration({k: v for k, v in row.items() if k != "preference_audit"})
        repo.set_unit_audit(row["id"], row["revision"], {"state": "approved", "reason": "fixture"})
    before = {u["id"]: u["revision"] for u in repo.active_units()}
    units = bf.read_units(tmp_path / "g.sqlite3", immutable=False)
    plan = pp.plan_promotions(units)
    assert {u["id"]: u["revision"] for u in repo.active_units()} == before               # 只计划不写
    work = bf.Workdir(tmp_path / "work", "promote")
    out = pp.apply_promotions(repo, {u["id"]: u for u in units}, plan, work)
    now = {u["id"]: u for u in repo.active_units()}
    assert now["a"]["governance"]["tier"] == "stable" and now["a"]["governance"]["tier_history"][0]["tier"] == "situational"
    assert now["c"]["revision"] == before["c"] and now["a"]["preference_audit"]["state"] == "approved"
    bf.rollback(repo, work, out["applied_batches"][0]["batch_id"])
    assert {u["id"]: u["revision"] for u in repo.active_units()}["a"] == before["a"]


def test_outcome_signals_count_only_when_the_switch_is_on(monkeypatch):
    units = [unit("a", [ref("2026-12-01")])]
    monkeypatch.delenv("EP_PREF_SIGNAL_AFFECTS_PROMOTION", raising=False)
    assert pp.outcome_extra_signals(units) == {}


def test_no_write_decision_asks_the_user():
    # F9 验收“无阻塞式询问”：写入裁决只有四种落点，没有“需要确认/提问”这一类
    decisions = {w.guard_candidate(explicit=e, quotes=q, signals=s)["action"]
                 for e in (True, False) for q in (["以后都这样"], ["这次先这样"], ["把这个改成红色"], [])
                 for s in ([], [{"type": "explicit_statement", "host": "codex", "day": "2026-12-01"}])}
    assert decisions <= {w.STABLE, w.SITUATIONAL, w.REJECT_ONE_OFF, w.HOLD_TEMPORARY}


def test_a_preference_still_tied_to_named_projects_is_held_back():
    free = unit("free", [ref("2026-12-01"), ref("2026-12-03")])
    bound = unit("bound", [ref("2026-12-01"), ref("2026-12-03")])
    bound["governance"]["scope"] = {"project_ids": ["p1", "p2"]}
    plan = {r["id"]: r for r in pp.plan_promotions([free, bound])}
    assert plan["free"]["promote"] is True and plan["free"]["held_back"] is None
    assert plan["bound"]["promote"] is False and plan["bound"]["held_back"] == "project_bound"
    assert plan["bound"]["groups"] == 2                                                   # 信号数照实报，只是不升
