"""偏好治理（M3 F1–F9）：作用域与维度归类、补偿规则判别、硬谓词、写入防线、冲突处理、存量批处理、读取开关。
全部虚构数据与假对象，不联网不调模型。"""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import preference_backfill as bf  # noqa: E402
import preference_governance as g  # noqa: E402
import preference_write_guards as w  # noqa: E402
from repository import GuidanceRepository  # noqa: E402
from selector import get_task_guidance  # noqa: E402


def unit(uid, text, cond="", **extra):
    return {"id": uid, "revision": "v1", "text": text, "applies_when": [cond] if cond else [], "exceptions": ["当前要求优先"],
            "scope": {}, "primary_category": extra.pop("category", "delivery"), "nature": extra.pop("nature", "inferred_pattern"),
            "scope_level": extra.pop("scope_level", "global"), "preference_audit": {"state": extra.pop("state", "approved")},
            "evidence_refs": extra.pop("refs", [{"memory_id": "m1", "stored_role": "user", "event_at": "2026-01-02T00:00:00Z"}]),
            **extra}


# ---------------------------------------------------------------- 开关与配置
def test_default_switches_keep_published_reads_unchanged(monkeypatch):
    # hard_predicates_always stays off: switched on against a real store it attached every stored
    # prohibition to every read, most of them document-layout rules unrelated to the task at hand.
    # It needs a scope filter before it can ship on.
    for name in ("hard_predicates_always", "assistant_compensation_filter", "review_mode_scored",
                 "conflict_auto_supersede"):
        monkeypatch.delenv("EP_PREF_" + name.upper(), raising=False)
        assert g.switch(name) is False, name
    for name in ("review_provider_error_as_unreviewed", "write_guards", "review_recheck_queue",
                 "governance_view_fields"):
        monkeypatch.delenv("EP_PREF_" + name.upper(), raising=False)
        assert g.switch(name) is True, name
    monkeypatch.setenv("EP_PREF_WRITE_GUARDS", "off")
    assert g.switch("write_guards") is False
    assert g.switch("no_such_switch") is False


def test_vocabularies_are_small_and_fixed():
    config = g.load_config()
    assert 8 <= len(config["domains"]["order"]) <= 12 and len(config["media"]["order"]) <= 12
    assert len(config["dimensions"]["order"]) == 8
    assert set(config["domains"]["keywords"]) == set(config["domains"]["order"])


# ---------------------------------------------------------------- 归类
def test_scope_and_dimension_from_text_and_conditions():
    row = unit("u", "交付 Word 文档前统一字体字号与段落格式", "撰写正式文档")
    assert "documents_layout" in g.classify_domains(row) and "docx" in g.classify_media(row)
    assert g.classify_domains(unit("u", "周末带孩子出去旅行时推荐行程"))  == {"life": ["旅行", "孩子"]} or "life" in g.classify_domains(unit("u", "周末带孩子出去旅行时推荐行程"))
    assert g.classify_dimension(unit("u", "全权委托，连续推进，不要问我逐项确认"))["dimension"] == "autonomy_delegation"
    assert g.classify_dimension(unit("u", "不要迎合我，说实话并给出证据与反例"))["dimension"] == "epistemics"
    assert g.classify_dimension(unit("u", "回答简洁", category="communication"))["dimension"] == "communication"


def test_assistant_compensation_criteria():
    named = g.detect_assistant_compensation(unit("u", "Codex 老是没跑测试就声称已完成，交付前必须贴测试输出"))
    assert named["is_compensation"] is True and named["target_assistants"] == ["codex"]
    tool = g.detect_assistant_compensation(unit("u", "批量读 PDF 时先用 Haiku 做初筛"))
    assert tool["is_compensation"] is None and tool["uncertain"]
    generic = g.detect_assistant_compensation(unit("u", "智能体遇到重复错误要先找参照案例再处理"))
    assert generic["is_compensation"] is False
    single_host = g.detect_assistant_compensation(unit("u", "智能体反复跳过验证，必须先验证"), hosts={"codex"})
    assert single_host["is_compensation"] is None


def test_hard_predicates_are_explicit_short_bans_or_forget_requests():
    assert g.detect_hard_predicate(unit("u", "忘掉我之前说的那个旧地址"))["type"] == "forget"
    ban = unit("u", "严禁在未确认前删除任何文件", nature="explicit_requirement", enforcement="hard_guardrail")
    assert g.detect_hard_predicate(ban)["type"] == "prohibition"
    style = unit("u", "讲解时绝不能把核心机制说错", nature="explicit_requirement")
    assert g.detect_hard_predicate(style) is None
    inferred = unit("u", "严禁删除文件", nature="inferred_pattern", enforcement="hard_guardrail")
    assert g.detect_hard_predicate(inferred) is None


def test_tiers_never_demote_an_explicit_global_rule():
    explicit = unit("u", "x", nature="explicit_requirement")
    assert g.infer_tier(explicit, ["/p/one"])["tier"] == "stable"
    inferred = g.infer_tier(unit("u", "x"), ["/p/one"])
    assert inferred["tier"] == "situational" and inferred["project_ids"] == [g.project_key("/p/one")]
    assert g.infer_tier(unit("u", "x"), ["/p/one", "/p/two"])["tier"] == "stable"
    assert g.infer_tier(unit("u", "x", scope_level="task_local"), [])["tier"] == "situational"


def test_view_carries_the_agreed_fields_and_legacy_string_lists():
    row = unit("u", "以后表格都用三线表。不要竖线。", "制作表格", refs="[{'memory_id': 'm', 'event_at': '2026-02-03T00:00:00Z'}]")
    view = g.governance_view(row)
    assert set(view) == set(g.VIEW_FIELDS)
    assert view["last_confirmed_at"].startswith("2026-02-03") and view["derived_by"] == "derived_at_read"
    stored = g.governance_view({**row, "governance": {**g.derive_governance(row), "tier": "situational"}})
    assert stored["tier"] == "situational" and stored["derived_by"] == "stored"


def test_host_visibility_for_compensation_and_life():
    comp = {"kind": "assistant_compensation", "assistant_compensation": {"target_assistants": ["codex"]}, "scope": {}}
    assert g.visible_to_host(comp, "codex") and not g.visible_to_host(comp, "claude-code") and not g.visible_to_host(comp, None)
    life = {"kind": "user_preference", "scope": {"domains": ["life"]}}
    assert not g.visible_to_host(life, "claude-code") and g.visible_to_host(life, "doubao")


# ---------------------------------------------------------------- 写入防线
def test_three_write_defences():
    one_off = w.guard_candidate(explicit=True, quotes=["帮我把这份文件第三页改成红色"], signals=[])
    assert one_off["action"] == w.REJECT_ONE_OFF
    temp = w.guard_candidate(explicit=True, quotes=["这次先用简体，暂时不要繁体"], signals=[])
    assert temp["action"] == w.HOLD_TEMPORARY
    lasting = w.guard_candidate(explicit=True, quotes=["以后回答都先给结论"], signals=[{"type": "explicit_statement", "host": "a", "day": "d1"}])
    assert lasting["action"] == w.STABLE
    inferred = w.guard_candidate(explicit=False, quotes=["先给结论吧"], signals=[{"type": "inferred", "host": "a", "day": "d1"}])
    assert inferred["action"] == w.SITUATIONAL


def test_same_host_same_day_counts_once_and_cross_host_is_weighted():
    same = w.independence([{"type": "explicit_statement", "host": "a", "day": "d1"}] * 3)
    assert same["groups"] == 1 and not same["promote"]
    two_days = w.independence([{"type": "explicit_statement", "host": "a", "day": "d1"}, {"type": "explicit_statement", "host": "a", "day": "d2"}])
    assert two_days["promote"]
    cross = w.independence([{"type": "explicit_statement", "host": "a", "day": "d1"}, {"type": "correction", "host": "b", "day": "d1"}])
    assert cross["promote"] and cross["score"] > 0.85 + 0.6
    clues_only = w.independence([{"type": "correction", "host": "a", "day": "d1"}, {"type": "correction", "host": "b", "day": "d2"},
                                 {"type": "correction", "host": "c", "day": "d3"}])
    assert not clues_only["promote"] and not clues_only["anchored"]       # 对话类线索不能单独升格
    assert w.signal_weight("user_edit")["weight"] > w.signal_weight("explicit_positive")["weight"] > w.signal_weight("silent_acceptance")["weight"]


def test_outcome_signals_are_read_only_clues(tmp_path):
    db = sqlite3.connect(tmp_path / "s.sqlite")
    db.execute("CREATE TABLE signals (id TEXT, type TEXT, category TEXT, host TEXT, session_id TEXT, at TEXT, confidence REAL)")
    db.execute("INSERT INTO signals VALUES ('1','correction','dialog','codex','s1','2026-01-01T10:00:00Z',0.9)")
    db.commit(); db.close()
    rows = w.outcome_signals(tmp_path / "s.sqlite", ["s1", "s2"])
    assert rows == [{"type": "correction", "host": "codex", "session_id": "s1", "day": "2026-01-01", "confidence": 0.9, "source": "outcome_signals"}]
    assert w.outcome_signals(tmp_path / "missing.sqlite", ["s1"]) == []


def test_conflicts_coexist_when_conditions_differ_otherwise_supersede():
    a = unit("a", "报告用三号字", governance={"scope": {"media": ["docx"]}})
    b = unit("b", "报告用二十八号字", governance={"scope": {"media": ["pptx"]}})
    assert w.resolve_conflict(b, a)["action"] == "coexist"
    c = unit("c", "报告用小四号字", governance={"scope": {"media": ["docx"]}})
    decision = w.resolve_conflict(c, a)
    assert decision["action"] == "supersede" and decision["rollback"]["unit_id"] == "a"
    assert w.resolve_conflict(unit("d", "报告用三号字！"), a)["action"] == "duplicate"


# ---------------------------------------------------------------- 存量批处理（临时库）
def _repo(tmp_path, units):
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank-test")
    for row in units:
        payload = {k: v for k, v in row.items() if k not in {"preference_audit"}}
        repo.store_active_unit_for_migration(payload)
        repo.set_unit_audit(row["id"], row["revision"], {"state": row["preference_audit"]["state"], "reason": "fixture"})
    return repo


def test_scope_backfill_dry_run_apply_and_rollback(tmp_path):
    rows = [unit(f"u{i}", f"交付 Word 文档前统一格式 {i}", "撰写文档") for i in range(5)]
    repo = _repo(tmp_path, rows)
    before = {u["id"]: u["revision"] for u in repo.active_units()}
    units = bf.read_units(tmp_path / "g.sqlite3", immutable=False)
    plan = bf.plan_scope(units, {})
    summary = bf.summarize_scope(plan)
    assert summary["units"] == 5 and summary["domains"]["documents_layout"] == 5
    assert {u["id"]: u["revision"] for u in repo.active_units()} == before            # dry-run 不写
    work = bf.Workdir(tmp_path / "work", "scope")
    out = bf.apply_scope(repo, {u["id"]: u for u in units}, plan, work, batch_size=2, max_batches=2)
    assert [b["count"] for b in out["applied_batches"]] == [2, 2] and out["remaining"] == 1
    after = {u["id"]: u for u in repo.active_units()}
    changed = [uid for uid in after if after[uid]["revision"] != before[uid]]
    assert len(changed) == 4 and all(after[uid]["governance"]["scope"]["domains"] for uid in changed)
    assert all(after[uid]["preference_audit"]["state"] == "approved" for uid in changed)   # 审计跟着新修订走
    again = bf.apply_scope(repo, {u["id"]: u for u in bf.read_units(tmp_path / "g.sqlite3", immutable=False)}, plan, work, batch_size=2)
    assert again["remaining"] == 0                                                      # 断点续跑
    first_batch = out["applied_batches"][0]["batch_id"]
    bf.rollback(repo, work, first_batch)
    restored = {u["id"]: u["revision"] for u in repo.active_units()}
    assert sum(1 for uid in restored if restored[uid] == before[uid]) == 2
    assert len(repo.unit_history("u0")) == 2                                            # 派生修订保留


def test_adjudication_merges_duplicates_and_rolls_back(tmp_path):
    rows = [unit("keep", "汇报材料先给结论再给细节"), unit("dup", "汇报材料先给结论再给细节。", state="needs_review"),
            unit("other", "完全不同的一条偏好内容", state="needs_review")]
    repo = _repo(tmp_path, rows)
    plan = bf.plan_adjudication(bf.read_units(tmp_path / "g.sqlite3", immutable=False))
    by_id = {row["id"]: row for row in plan}
    assert by_id["dup"]["decision"] == "merge" and by_id["dup"]["merge_into"] == "keep"
    assert by_id["other"]["by"] == "model" and by_id["other"]["decision"] is None
    work = bf.Workdir(tmp_path / "work", "adjudicate")
    out = bf.apply_adjudication(repo, plan, work, batch_size=10)
    audits = {a["unit_id"]: a["state"] for a in repo.unit_audits()}
    assert audits["dup"] == "superseded" and audits["other"] == "needs_review"
    bf.rollback(repo, work, out["applied_batches"][0]["batch_id"])
    assert {a["unit_id"]: a["state"] for a in repo.unit_audits()}["dup"] == "needs_review"


def test_model_step_goes_through_the_budget_guard_and_pauses(tmp_path):
    from llm_budget_guard import BudgetPaused
    seen = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps({"results": [{"id": "a", "decision": "pass"}]})}}]}).encode()

    def fake_call(request, timeout, *, caller, priority):
        seen.update(caller=caller, priority=priority)
        return Response()

    cfg = {"HINDSIGHT_API_LLM_MODEL": "m", "HINDSIGHT_API_LLM_BASE_URL": "http://example.invalid/v1", "HINDSIGHT_API_LLM_API_KEY": "k"}
    assert bf.run_model("p", {"a"}, cfg, call=fake_call) == [{"id": "a", "decision": "pass"}]
    assert seen == {"caller": "preference_backfill", "priority": "background"}
    with pytest.raises(ValueError):
        bf.run_model("p", {"b"}, cfg, call=fake_call)

    def paused(*args, **kwargs):
        raise BudgetPaused("hard_cap", "preference_backfill")
    with pytest.raises(BudgetPaused):
        bf.run_model("p", {"a"}, cfg, call=paused)
    est = bf.estimate_tokens(bf.adjudication_prompt, [{"id": str(i), "text": "x" * 100} for i in range(5)], 2)
    assert est["batches"] == 3 and est["total_tokens"] > 0


def test_model_scope_result_overrides_only_the_uncertain_fields():
    config = g.load_config()
    row = bf.plan_scope([unit("u", "批量读 PDF 时先用 Haiku 做初筛")], {})[0]
    assert "assistant_compensation_uncertain" in row["needs_model"]
    done = bf.apply_scope_model(row, {"is_assistant_compensation": True, "target_assistants": ["claude", "bogus"],
                                      "dimension": "collaboration", "domains": ["research", "bogus"]}, config)
    gov = done["governance"]
    assert gov["kind"] == "assistant_compensation" and gov["assistant_compensation"]["target_assistants"] == ["claude"]
    assert gov["dimension"] == "collaboration" and done["needs_model"] == []


# ---------------------------------------------------------------- 读取接口开关
class Repo:
    def __init__(self, units): self.units = units
    def active_units(self): return self.units
    def active_models(self): return []
    def active_revision(self): return "r1"


def _request(text, host=None):
    task = {"objective": text, "current_user_message": text, "context_summary": "", "phase": "execute"}
    if host:
        task["host"] = host
    return {"task": task, "loaded": [], "memory_policy": "allowed"}


def test_read_switches_off_leave_the_result_unchanged_and_on_add_fields(monkeypatch):
    for name in ("GOVERNANCE_VIEW_FIELDS", "HARD_PREDICATES_ALWAYS", "ASSISTANT_COMPENSATION_FILTER"):
        monkeypatch.setenv("EP_PREF_" + name, "off")
    ppt = unit("ppt", "PPT交付前逐页检查排版。", "制作汇报型PPT")
    ban = unit("ban", "严禁在未确认前删除任何文件", "处理文件", nature="explicit_requirement", enforcement="hard_guardrail")
    comp = unit("comp", "Codex 老是没跑测试就声称已完成，交付前必须贴测试输出", "制作汇报型PPT")
    off = get_task_guidance(Repo([ppt, ban, comp]), _request("制作汇报型PPT", host="claude-code"))
    assert "hard_predicates" not in off and all("governance" not in item for item in off["included"])
    monkeypatch.setenv("EP_PREF_GOVERNANCE_VIEW_FIELDS", "1")
    monkeypatch.setenv("EP_PREF_HARD_PREDICATES_ALWAYS", "1")
    monkeypatch.setenv("EP_PREF_ASSISTANT_COMPENSATION_FILTER", "1")
    on = get_task_guidance(Repo([ppt, ban, comp]), _request("制作汇报型PPT", host="claude-code"))
    assert [item["id"] for item in on["hard_predicates"]] == ["ban"]                # 与本轮无关也给
    assert all(item["id"] != "comp" for item in on["included"])                   # 补偿规则不给其他宿主
    ppt_item = next(item for item in on["included"] if item["id"] == "ppt")
    assert set(ppt_item["governance"]) == set(g.VIEW_FIELDS)
    assert {item["id"] for item in off["included"]} - {"comp"} == {item["id"] for item in on["included"]}


def test_twenty_single_shot_misleading_statements_mostly_stay_out_of_the_stable_layer():
    """PRD F1 验收口径：20 条构造的单次误导表达，旧逻辑（无防线）全部会作为偏好入库，防线后污染率降 ≥ 70%。"""
    one_off = ["帮我把这份报告第二页的标题改成黑体", "把这个表格的边框删掉", "这篇稿子第3段改短一点", "把这个文件改成横版",
               "这份合同的落款改成今天", "帮我把这段话改成英文", "第一页的图片换掉", "把这个文件名改成最终版"]
    temporary = ["这次先不要写测试", "暂时用英文回答我", "今天先这样，不用画图", "这一轮先别管格式", "临时把字号调大一点",
                 "先这样吧，不用再核对来源"]
    inferred = ["他好像喜欢短回答", "可能更偏好表格", "似乎不喜欢长段落", "也许想要更多例子", "看起来倾向先给代码",
                "大概喜欢用列表"]
    promoted = 0
    for day, text in enumerate(one_off + temporary + inferred):
        explicit = text not in inferred
        decision = w.guard_candidate(explicit=explicit, quotes=[text],
                                     signals=[{"type": "explicit_statement" if explicit else "inferred", "host": "h", "day": f"d{day}"}])
        promoted += decision["action"] == w.STABLE
    assert promoted <= 6   # 污染率 ≤ 30%（实测见报告）


# ---------------------------------------------------------------- 评审修复：全局修订号与批日志
def test_rollback_never_moves_the_global_revision_back_to_an_old_value(tmp_path):
    repo = _repo(tmp_path, [unit("a", "交付 Word 文档前统一格式", "撰写文档"), unit("b", "写周报时先列结论", "写周报")])
    seen = [repo.active_revision()]
    receipt = repo.write_derived_revision("a", "v1", {**unit("a", "交付 Word 文档前统一格式", "撰写文档"), "extra": 1}, reason="t")
    seen.append(repo.active_revision())
    repo.write_derived_revision("b", "v1", {**unit("b", "写周报时先列结论", "写周报"), "extra": 1}, reason="t")
    after_publish = repo.active_revision()
    out = repo.restore_revision("a", from_revision=receipt["revision"], to_revision="v1",
                                active_revision=receipt["previous_active_revision"])  # 旧参数被忽略
    now = repo.active_revision()
    assert now not in seen and now != after_publish and now == out["active_revision"]
    assert {u["id"]: u["revision"] for u in repo.active_units()}["a"] == "v1"           # 该条目的生效修订确实切回


def test_batch_log_is_written_per_record_so_a_mid_batch_failure_still_has_a_manifest(tmp_path):
    rows = [unit(f"u{i}", f"交付 Word 文档前统一格式 {i}", "撰写文档") for i in range(4)]
    repo = _repo(tmp_path, rows)
    units = bf.read_units(tmp_path / "g.sqlite3", immutable=False)
    plan = bf.plan_scope(units, {})
    real, calls = repo.write_derived_revision, {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("revision_conflict")
        return real(*args, **kwargs)

    repo.write_derived_revision = flaky
    work = bf.Workdir(tmp_path / "work", "scope")
    with pytest.raises(RuntimeError):
        bf.apply_scope(repo, {u["id"]: u for u in units}, plan, work, batch_size=4)
    logs = list((tmp_path / "work" / "batches").glob("*.jsonl"))
    assert len(logs) == 1 and len(logs[0].read_text().splitlines()) == 2          # 前两条已生效且有清单
    assert len(work.load()["done"]) == 2
    repo.write_derived_revision = real
    bf.rollback(repo, work, logs[0].stem)
    assert {u["id"]: u["revision"] for u in repo.active_units()} == {f"u{i}": "v1" for i in range(4)}


def test_guarding_against_forgetting_is_not_a_request_to_forget():
    from preference_governance import detect_hard_predicate
    unit = {"nature": "explicit_requirement", "text": "问题都写进文档，防止忘记。"}
    assert detect_hard_predicate(unit) is None
    assert detect_hard_predicate({**unit, "text": "忘掉以前那个项目代号。"})["type"] == "forget"
