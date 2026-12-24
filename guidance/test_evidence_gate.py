"""发布守门：本人原话、引文支持、撤下的不重来、重复的只补证据、模型不可用时待定并自动重试。全部假数据、假模型。"""
import io
import json
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parents[1] / "api"))
from evolving_profile_api.engine.retain.source_attribution import verify_attribution  # noqa: E402
import evidence_gate as gate  # noqa: E402
import publish_observation_guidance as p  # noqa: E402
import publisher  # noqa: E402
from llm_budget_guard import BudgetPaused  # noqa: E402
from observation_publish import build_observation_proposal  # noqa: E402
from recall_first import _near_duplicate, select  # noqa: E402
from repository import GuidanceRepository  # noqa: E402

CFG = {"HINDSIGHT_API_LLM_MODEL": "fake", "HINDSIGHT_API_LLM_BASE_URL": "http://127.0.0.1:1", "HINDSIGHT_API_LLM_API_KEY": "none"}


def _model(*answers):
    """按顺序回答的假模型；answers 里放异常就抛出。记录每次收到的输入。"""
    seen, queue = [], list(answers)

    def call(request, timeout, *, caller, priority):
        assert (caller, priority) == (gate.CALLER, "background")
        item = json.loads(json.loads(request.data)["messages"][0]["content"].split("输入：\n", 1)[1])[0]
        seen.append(item)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        row = {"id": item["id"], "own_words": True, "standing": True, "support": "full", "narrowed": None,
               "same_as_withdrawn": None, "same_as_existing": None, "reason": "", **answer}
        content = json.dumps({"results": [row]}, ensure_ascii=False)
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())
    call.seen = seen
    return call


CANDIDATE = {"id": "c1", "text": "周报先写结论，再列数据。", "applies_when": ["写周报时"], "exceptions": []}
QUOTES = [{"quote": "以后周报都先写结论", "author_flag": "own"}]


# ---- 本人原话 ----
@pytest.mark.parametrize("quote,message", [
    ("永远先读配置文件", "Base directory for this skill: /skills/demo\n\n# 演示\n永远先读配置文件"),
    ("汇报要简短", "[SCHEDULED TASK - AUTOMATED FIRING OF A CONFIGURED PROMPT]\n汇报要简短"),
    ("retest after fixes", "This session is being continued from a previous conversation that ran out of context. retest after fixes"),
    ("已经全部完成了", "[assistant] 已经全部完成了"),
    ("必须先调用工具", "<system-reminder>\n必须先调用工具\n</system-reminder>\n帮我看看天气"),
])
def test_text_written_by_the_host_or_an_agent_is_not_the_users(quote, message):
    assert gate.own_words(quote, message)[0] == gate.NOT_OWN


def test_what_the_user_typed_next_to_host_text_still_counts():
    message = "<system-reminder>\n内部提示\n</system-reminder>\n以后周报都先写结论"
    assert gate.own_words("以后周报都先写结论", message)[0] == gate.OWN


@pytest.mark.parametrize("quote", ["用户偏好：中文回复，简短直接。", "## 3. 写作顺序\n- **先**：写结论"])
def test_doubtful_text_is_left_to_the_model_not_dropped(quote):
    assert gate.own_words(quote, quote)[0] == gate.UNSURE


def test_a_product_requirement_that_mentions_users_in_first_person_stays_own():
    assert gate.own_words("我觉得用户希望一打开就看到结果")[0] == gate.OWN


# ---- 引文支持 ----
def test_supported_text_passes_unchanged():
    result = gate.judge(CANDIDATE, QUOTES, CFG, call=_model({}))
    assert result["status"] == gate.PASS and result["candidate"]["text"] == CANDIDATE["text"]


def test_overstated_text_is_narrowed_and_checked_again():
    model = _model({"support": "partial", "narrowed": {"text": "周报先写结论。", "applies_when": ["写周报时"], "exceptions": []}}, {"standing": False})
    result = gate.judge(CANDIDATE, QUOTES, CFG, call=model)
    assert result["status"] == gate.PASS and result["candidate"]["text"] == "周报先写结论。"
    assert model.seen[1]["claim"]["text"] == "周报先写结论。"


@pytest.mark.parametrize("answer,reason", [
    ({"own_words": False}, "quote_not_user_words"),
    ({"standing": False}, "quote_is_not_a_standing_request"),
    ({"support": "none"}, "quote_does_not_support_text"),
])
def test_unsupported_candidates_are_held(answer, reason):
    result = gate.judge(CANDIDATE, QUOTES, CFG, call=_model(answer))
    assert (result["status"], result["reason"]) == (gate.HELD, reason)


@pytest.mark.parametrize("answer", [BudgetPaused("downgrade"), OSError("gateway"), {"support": "maybe"}, {"own_words": "yes"}])
def test_no_usable_answer_means_pending_never_pass_or_reject(answer):
    assert gate.judge(CANDIDATE, QUOTES, CFG, call=_model(answer))["status"] == gate.PENDING


# ---- 撤下的不重来 ----
def _unit(identifier, text, quote, **extra):
    return {"id": identifier, "text": text, "evidence_refs": [{"quote": quote, "memory_id": "m-" + identifier}], **extra}


def test_withdrawn_content_needs_new_words_to_come_back():
    gone = _unit("old", "周报先写结论，再列出数据。", "以后周报都先写结论")
    assert gate.matching_withdrawn(CANDIDATE["text"], ["以后周报都先写结论"], [gone])["id"] == "old"
    assert gate.matching_withdrawn(CANDIDATE["text"], ["周报都先写结论"], [gone])["id"] == "old"      # 只是截短了同一句
    assert gate.matching_withdrawn(CANDIDATE["text"], ["我再说一次，周报开头就写结论"], [gone]) is None
    assert gate.matching_withdrawn("会议纪要按时间排列", ["以后周报都先写结论"], [gone]) is None


def test_a_reworded_withdrawn_claim_is_caught_by_the_model():
    gone = _unit("old", "汇报材料开头给出判断，周报也一样。", QUOTES[0]["quote"])
    result = gate.judge(CANDIDATE, QUOTES, CFG, withdrawn=[gone], call=_model({"same_as_withdrawn": "old"}))
    assert result["status"] == gate.HELD and result["reason"].startswith("withdrawn_without_new_evidence")
    fresh = [{"quote": "我再说一次，周报开头就写结论", "author_flag": "own"}]
    assert gate.judge(CANDIDATE, fresh, CFG, withdrawn=[gone], call=_model({"same_as_withdrawn": "old"}))["status"] == gate.PASS


# ---- 待定重试 ----
def test_pending_waits_longer_each_time_and_is_never_dropped(tmp_path):
    path = tmp_path / "pending.json"
    now, waits = 1000.0, []
    for _ in range(30):
        row = gate.save_pending(path, {"c1": "model_unavailable"}, set(), now=now)["c1"]
        waits.append(row["next_at"] - now)
        assert gate.due(path, row["next_at"] - 1) == [] and gate.due(path, row["next_at"]) == ["c1"]
        now = row["next_at"]
    assert waits[:3] == [900, 1800, 3600] and max(waits) == gate.RETRY_CAP_SECONDS
    assert gate.save_pending(path, {}, {"c1"}, now=now) == {}


# ---- 整条发布链路 ----
def _source(index, quote):
    row = {"role": "user", "content": quote, "source_record": {"session_id": f"s{index}", "message_id": f"m{index}", "task_id": f"t{index}"}}
    text = json.dumps([row], ensure_ascii=False)
    metadata = verify_attribution(text, {"source_role": "user", "source_quote": quote, "source_message_index": 0},
                                  {"source_attribution_required": "role_quote_v1"})[2]
    return {"memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, quote)), "document_id": f"d{index}", "chunk_id": None, "memory_revision": "r1",
            "source_text": text, "memory_metadata": metadata, "event_at": f"2026-01-0{index + 1}T00:00:00+00:00"}


@pytest.fixture
def chain(tmp_path, monkeypatch):
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank")
    repo.set_owner("o")
    sources = [_source(0, "以后周报都先写结论"), _source(1, "周报怎么又把结论放最后了")]
    candidate = {**CANDIDATE, "disposition": "guidance_candidate", "primary_category": "communication", "nature": "inferred_pattern",
                 "scope_level": "domain", "effect_on_action": "x", "evidence_ids": [s["memory_id"] for s in sources]}
    review = {"id": "c1", "support": "supported", "scope_ok": True, "conditions_preserved": True, "source_role_ok": True,
              "hypothetical_only": False, "conflicts": [], "reason": "",
              "evidence": [{"memory_id": s["memory_id"], "quote": json.loads(s["source_text"])[0]["content"]} for s in sources]}
    monkeypatch.setenv("EP_PREF_REVIEW_MODE_SCORED", "0")
    monkeypatch.setenv("EP_PREF_WRITE_GUARDS", "0")
    monkeypatch.setenv("EP_PREF_CONFLICT_PAIRING", "0")
    monkeypatch.setenv("EP_PREF_SIGNAL_EVIDENCE_MERGE", "0")
    monkeypatch.setattr(p, "load_repository", lambda path: repo)
    monkeypatch.setattr(p, "load_env", lambda: CFG)
    monkeypatch.setattr(p, "call_qwen", lambda cfg, batch: [review])
    monkeypatch.setattr(p, "source_payload", lambda c, m, b, with_memory=False: {"candidate": {"id": c["id"]}, "sources": sources})
    monkeypatch.setattr(p, "revalidate_sources", lambda selected, bank: selected)
    (tmp_path / "config.json").write_text(json.dumps({"owner_token": "o", "bank_id": "bank"}))
    (tmp_path / "d.json").write_text(json.dumps({"results": [candidate]}))
    (tmp_path / "s.json").write_text("{}")
    runs = iter(range(99))
    pending = tmp_path / "pending.json"

    def run(*answers):
        model = _model(*answers)
        monkeypatch.setattr(gate, "run_model", lambda prompt, expected, cfg, *, caller, call=None:
                            original(prompt, expected, cfg, caller=caller, call=model))
        out = tmp_path / f"run{next(runs)}"
        p.main(str(tmp_path / "d.json"), str(tmp_path / "s.json"), str(tmp_path / "config.json"), str(out), evidence_pending=pending)
        return json.loads((out / "publication-report.json").read_text())
    original = gate.run_model
    return {"run": run, "repo": repo, "pending": pending}


def test_model_outage_leaves_it_pending_then_the_retry_publishes(chain):
    report = chain["run"](BudgetPaused("hard_cap"))
    assert report["held"]["c1"]["reason"].startswith("evidence_gate:model_unavailable") and not chain["repo"].active_units()
    assert set(gate.load_pending(chain["pending"])) == {"c1"}
    assert "c1" in chain["run"]({})["published"]
    assert gate.load_pending(chain["pending"]) == {} and len(chain["repo"].active_units()) == 1


def test_a_withdrawn_unit_is_not_published_again_by_the_next_run(chain):
    chain["run"]({})
    (unit,) = chain["repo"].active_units()
    chain["repo"].withdraw_unit(unit["id"], unit["revision"], "不再适用")
    report = chain["run"]()                                                # 规则就挡住了，不花模型
    assert report["held"]["c1"]["reason"].startswith("evidence_gate:withdrawn_without_new_evidence")
    assert chain["repo"].active_units() == []
    chain["repo"].restore_withdrawn(unit["id"], unit["revision"])
    (back,) = chain["repo"].active_units()
    assert {k: back[k] for k in ("id", "revision", "text", "evidence_refs")} == {k: unit[k] for k in ("id", "revision", "text", "evidence_refs")}
    assert back["status"] == "active" and "withdrawal_reason" not in back


def test_other_publishing_routes_cannot_bring_it_back_either(chain, monkeypatch):
    monkeypatch.setattr(p, "prepare_publication", lambda repo, proposal, review, token: kept.append((proposal, review)) or
                        original(repo, proposal, review, token))
    kept, original = [], publisher.prepare_publication
    chain["run"]({})
    (unit,) = chain["repo"].active_units()
    chain["repo"].withdraw_unit(unit["id"], unit["revision"], "不再适用")
    proposal, review = kept[0]
    with pytest.raises(publisher.PublicationError, match="withdrawn_without_new_evidence"):
        original(chain["repo"], proposal, review, "o")


def test_a_repeated_requirement_adds_its_quotes_to_the_existing_unit(chain):
    chain["repo"].store_active_unit_for_migration(
        {"id": "kept", "revision": "r0", "text": "周报先给结论。", "scope": {}, "applies_when": [], "exceptions": [], "effect_on_action": "",
         "nature": "explicit_requirement", "evidence_refs": [{"memory_id": "old", "quote": "周报先说结论"}], "source_family_ids": ["f"]})
    chain["repo"].set_unit_audit("kept", "r0", {"state": "approved"})
    report = chain["run"]({"same_as_existing": "kept"})
    assert report["held"]["c1"]["reason"] == "duplicate_of:kept"
    (unit,) = chain["repo"].active_units()
    assert unit["text"] == "周报先给结论。" and len(unit["evidence_refs"]) == 3 and unit["preference_audit"]["state"] == "approved"


def test_switch_off_restores_the_old_path(chain, monkeypatch):
    monkeypatch.setenv("EP_PREF_EVIDENCE_GATE", "0")
    assert "c1" in chain["run"]()["published"]


def test_a_config_without_the_key_keeps_the_gate_on():
    assert gate.enabled({"switches": {}}) and not gate.enabled({"switches": {"evidence_gate": False}})


def test_host_written_message_cannot_be_evidence_at_the_shared_entry():
    bad = _source(0, "Base directory for this skill: /x 以后都先写结论")
    good = _source(1, "以后周报都先写结论")
    quote = "以后都先写结论"
    bad["memory_metadata"] = {**bad["memory_metadata"]}
    with pytest.raises(ValueError, match="quote_is_host_text"):
        build_observation_proposal({**CANDIDATE, "disposition": "guidance_candidate", "primary_category": "communication"},
                                   [{**bad, "quote": quote}, {**good, "quote": "以后周报都先写结论"}], "bank")


# ---- 选择侧 ----
def _stored(identifier, nature, quote, enforcement="hard_guardrail"):
    return {"id": identifier, "revision": "r", "text": f"禁止在汇报里省略结论{identifier}", "nature": nature, "enforcement": enforcement,
            "primary_category": "communication", "scope": {}, "applies_when": ["汇报时"], "exceptions": [], "effect_on_action": "",
            "evidence_refs": [{"quote": quote, "memory_id": identifier}]}


def test_only_the_users_own_demand_becomes_a_hard_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_PREF_HARD_PREDICATES_ALWAYS", "1")
    monkeypatch.setenv("EP_PREF_PROHIBITION_TIERS", "0")
    repo = GuidanceRepository(tmp_path / "g.sqlite3", "bank")
    for unit in (_stored("said", "explicit_requirement", "汇报不许省略结论"), _stored("guessed", "inferred_pattern", "结论呢"),
                 _stored("program", "explicit_requirement", "[assistant] 汇报不许省略结论")):
        unit["governance"] = {"kind": "hard_predicate", "hard_predicate": {"type": "prohibition"}}
        repo.store_active_unit_for_migration(unit)
        repo.set_unit_audit(unit["id"], "r", {"state": "approved"})
    result = select(repo, {"task": {"objective": "写汇报", "current_user_message": "写汇报"}})
    assert [row["id"] for row in result["hard_predicates"]] == ["said"]


def test_the_same_rule_in_nearly_the_same_words_takes_one_slot():
    a, b = _unit("a", "周报先写结论，再列数据。", "x"), _unit("b", "周报先写结论，再列出数据。", "y")
    assert _near_duplicate(a, b) and not _near_duplicate(a, _unit("c", "周报的数据要注明来源。", "z"))
    assert not _near_duplicate(_unit("d", "表格行距固定 20 磅", "p"), _unit("e", "表格行距固定 28 磅", "q"))
    assert not _near_duplicate(a, {**b, "scope": {"session_ids": ["s1"]}})
