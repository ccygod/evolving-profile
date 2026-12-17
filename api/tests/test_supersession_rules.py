"""EP 7.0 M2 (E1/E2/E6): pure rules — claims, candidate pairs, verdict gate, authority,
lifecycle SQL rendering, exact re-import mask. No database, no model.

All texts are fictional.
"""

from datetime import UTC, datetime, timedelta

import pytest

from evolving_profile_api.engine.memories import lifecycle
from evolving_profile_api.engine.memories.exact_dedup import duplicate_mask, provenance
from evolving_profile_api.engine.memories.lifecycle import LifecycleView, lifecycle_clause
from evolving_profile_api.engine.memories.source_authority import (
    ASSISTANT_UNCONFIRMED,
    EXTERNAL_TEXT,
    SYSTEM_INFERRED,
    UNKNOWN_LEGACY,
    USER_CONFIRMED,
    USER_STATED,
    classify_source_authority,
    may_supersede,
)
from evolving_profile_api.engine.memories.supersession_rules import (
    CONFLICT,
    MemoryRow,
    candidate_pair,
    decide,
    extract_claims,
)

T0 = datetime(2026, 7, 1, tzinfo=UTC)


def _row(i, text, *, days=0, authority=UNKNOWN_LEGACY, fact_type="world"):
    return MemoryRow(id=f"00000000-0000-0000-0000-{i:012d}", text=text, fact_type=fact_type, known_at=T0 + timedelta(days=days), authority=authority)


# ----------------------------------------------------------------------------- claims


@pytest.mark.parametrize(
    "text,attribute,value",
    [
        ("示例项目的总价是45万元", "price", "cny:450000.00"),
        ("示例项目总价调整为50万 | When: 2026-07-01", "price", "cny:500000.00"),
        ("Demo project budget: $1,200", "price", "usd:1200.00"),
        ("行程出发日期改为7月30日", "date", "--07-30"),
        ("出发时间 7/29", "date", "--07-29"),
        ("当前版本是 v6.2.1", "version", "6.2.1"),
        ("常态在线人数约20人", "count", "20"),
    ],
)
def test_extract_single_claim(text, attribute, value):
    claims = {c.attribute: c for c in extract_claims(text)}
    assert claims[attribute].value == value


@pytest.mark.parametrize(
    "text",
    [
        "报价从45万涨到50万",  # the text narrates the change itself: two values
        "上周完成了 A 模块",  # no typed value
        "示例项目还包括三个模块",  # keyword-less detail
        "服务状态（版本 127.0.0.1）",  # an IP address is not a version
        "示例项目在 2026-07-13 完成了很多文档整理工作 | When: 2026-07-13",  # event date, no date keyword
        "45万元",  # value without an attribute keyword
    ],
)
def test_extract_no_claim(text):
    assert extract_claims(text) == []


# ----------------------------------------------------------------------------- pairs


def test_pair_same_subject_attribute_different_value():
    old = _row(1, "示例项目总价为45万元")
    new = _row(2, "示例项目总价调整为50万元", days=3)
    pair = candidate_pair(new, old, ["示例项目"])  # argument order does not matter
    assert pair is not None
    assert (pair.old.id, pair.new.id) == (old.id, new.id)
    assert pair.attribute == "price"
    assert "45万元" in pair.basis() and "50万元" in pair.basis()


def test_pair_requires_shared_subject():
    assert candidate_pair(_row(1, "总价为45万元"), _row(2, "总价为50万元", days=1), []) is None


def test_same_value_is_not_a_pair():
    assert candidate_pair(_row(1, "总价为45万元"), _row(2, "项目总价 450000元", days=1), ["示例项目"]) is None


def test_detail_or_history_is_not_a_pair():
    # added detail without a competing value
    assert candidate_pair(_row(1, "示例项目总价为45万元"), _row(2, "示例项目包含三个模块", days=1), ["示例项目"]) is None
    # two events, each true at its own time
    assert candidate_pair(_row(1, "上周完成了 A 模块"), _row(2, "本周完成了 B 模块", days=7), ["示例项目"]) is None


def test_observations_and_exact_duplicates_are_not_pairs():
    assert candidate_pair(_row(1, "总价为45万元", fact_type="observation"), _row(2, "总价为50万元", days=1), ["x"]) is None
    assert candidate_pair(_row(1, "总价为45万元"), _row(2, "总价为45万元", days=1), ["x"]) is None


def test_year_less_date_compares_month_day():
    pair = candidate_pair(_row(1, "出发日期为 2026-07-29"), _row(2, "出发日期改为7月30日", days=1), ["示例行程"])
    assert pair is not None
    assert candidate_pair(_row(1, "出发日期为 2026-07-30"), _row(2, "出发日期是7月30日", days=1), ["示例行程"]) is None


# ----------------------------------------------------------------------------- verdict gate


def _pair(old_auth=UNKNOWN_LEGACY, new_auth=UNKNOWN_LEGACY, new_days=2):
    return candidate_pair(
        _row(1, "示例项目总价为45万元", authority=old_auth),
        _row(2, "示例项目总价调整为50万元", days=new_days, authority=new_auth),
        ["示例项目"],
    )


def test_decide_supersede():
    assert decide(_pair(), "supersede", "revised total").action == "supersede"


def test_assistant_cannot_supersede_user_statement():
    d = decide(_pair(old_auth=USER_STATED, new_auth=ASSISTANT_UNCONFIRMED), "supersede")
    assert d.action == CONFLICT
    assert "authority" in d.reason


def test_external_text_cannot_supersede_user_confirmed():
    assert decide(_pair(old_auth=USER_CONFIRMED, new_auth=EXTERNAL_TEXT), "supersede").action == CONFLICT


def test_user_may_supersede_assistant():
    assert decide(_pair(old_auth=ASSISTANT_UNCONFIRMED, new_auth=USER_STATED), "supersede").action == "supersede"


def test_coexist_and_unsure():
    assert decide(_pair(), "coexist").action == "none"
    assert decide(_pair(), None).action == CONFLICT
    assert decide(_pair(), "maybe").action == CONFLICT
    assert decide(_pair(), "conflict").action == CONFLICT


def test_not_newer_is_conflict():
    pair = _pair()
    pair.new.known_at = pair.old.known_at
    assert decide(pair, "supersede").action == CONFLICT


# ----------------------------------------------------------------------------- authority (E2)


@pytest.mark.parametrize(
    "text,meta,fact_type,level",
    [
        ("Assistant statement (not user-confirmed): tests pass", {}, "experience", ASSISTANT_UNCONFIRMED),
        ("【助手·未确认】已部署", {}, "experience", ASSISTANT_UNCONFIRMED),
        ("Source repetition (not new user testimony): quoted text", {}, "world", EXTERNAL_TEXT),
        ("whatever", {"source_role": "assistant", "statement_kind": "assistant_statement"}, "experience", ASSISTANT_UNCONFIRMED),
        ("whatever", {"trust_level": "assistant_unconfirmed"}, "experience", ASSISTANT_UNCONFIRMED),
        ("whatever", {"source_role": "user", "statement_kind": "user_statement", "independent_user_evidence": "true"}, "world", USER_STATED),
        ("whatever", {"source_role": "user", "statement_kind": "source_repetition"}, "world", EXTERNAL_TEXT),
        # metadata wins over a legacy prefix (same precedence as host-adapter source_role_rank)
        ("Assistant statement (not user-confirmed): x", {"source_role": "user", "independent_user_evidence": True}, "world", USER_STATED),
        ("plain legacy text", {}, "world", UNKNOWN_LEGACY),
        ("an observation", {}, "observation", SYSTEM_INFERRED),
    ],
)
def test_classify_source_authority(text, meta, fact_type, level):
    assert classify_source_authority(text, meta, fact_type)[0] == level


def test_observation_inherits_weakest_source():
    meta = {
        "source_role": "inferred_projection",
        "supporting_source_authority": '{"sources": [{"source_role": "user", "independent_user_evidence": "true"},'
        ' {"source_role": "assistant", "statement_kind": "assistant_statement"}]}',
    }
    level, basis = classify_source_authority("obs", meta, "observation")
    assert level == ASSISTANT_UNCONFIRMED
    assert basis == "derived:weakest_source"


def test_stored_level_wins_and_rank_order():
    assert classify_source_authority("Assistant statement (not user-confirmed): x", {"ep_source_authority": USER_CONFIRMED}, "world")[0] == USER_CONFIRMED
    assert may_supersede(USER_STATED, ASSISTANT_UNCONFIRMED)
    assert not may_supersede(ASSISTANT_UNCONFIRMED, UNKNOWN_LEGACY)
    assert may_supersede(UNKNOWN_LEGACY, UNKNOWN_LEGACY)


# ----------------------------------------------------------------------------- lifecycle SQL


def test_clause_empty_when_flag_off(monkeypatch):
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: False)
    assert lifecycle_clause("") == ""
    assert lifecycle_clause("mu") == ""
    token = lifecycle.set_lifecycle_view(LifecycleView(include_superseded=True))
    try:
        assert lifecycle_clause("mu") == ""
    finally:
        lifecycle.reset_lifecycle_view(token)


def test_clause_filters_when_flag_on(monkeypatch):
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: True)
    assert lifecycle_clause("") == " AND superseded_by_id IS NULL"
    assert lifecycle_clause("mu_target") == " AND mu_target.superseded_by_id IS NULL"
    token = lifecycle.set_lifecycle_view(LifecycleView(include_superseded=True))
    try:
        assert lifecycle_clause("mu") == ""
    finally:
        lifecycle.reset_lifecycle_view(token)


@pytest.mark.parametrize("flag", [True, False])
def test_as_of_clause_is_honoured_regardless_of_flag(monkeypatch, flag):
    monkeypatch.setattr(lifecycle, "supersession_enabled", lambda: flag)
    token = lifecycle.set_lifecycle_view(LifecycleView(as_of=datetime(2026, 7, 2, tzinfo=UTC)))
    try:
        sql = lifecycle_clause("mu")
    finally:
        lifecycle.reset_lifecycle_view(token)
    assert "COALESCE(mu.mentioned_at, mu.created_at) <= '2026-07-02T00:00:00+00:00'::timestamptz" in sql
    assert "ep_valid_to" in sql and "pg_input_is_valid" in sql
    assert "superseded_by_id IS NULL" not in sql  # a later-superseded value must stay visible


def test_annotations_carry_authority_and_superseded_by():
    out = lifecycle.lifecycle_annotations(
        text="Assistant statement (not user-confirmed): x",
        fact_type="experience",
        metadata={"ep_conflict_with": "abc", "source": "other"},
        superseded_by_id="new-id",
    )
    assert out["ep_source_authority"] == ASSISTANT_UNCONFIRMED
    assert out["ep_superseded_by"] == "new-id"
    assert out["ep_conflict_with"] == "abc"
    assert "source" not in out  # only ep_* keys are added


# ----------------------------------------------------------------------------- exact re-import (E6)


def test_duplicate_mask_same_session_only():
    existing = [("示例事实", "world", provenance({"session_ids": "s1"}))]
    items = [
        ("示例事实", "world", provenance({"session_ids": "s1"})),  # re-import of the same session
        ("示例事实", "world", provenance({"session_ids": "s2"})),  # independent mention
        ("示例事实", "experience", provenance({"session_ids": "s1"})),  # other fact type
        ("另一个事实", "world", provenance({"session_ids": "s1"})),
        ("另一个事实", "world", provenance({"session_ids": "s1"})),  # duplicate within the batch
        (" 示例事实 ", "world", provenance({"source_content_sha256": "h"})),  # no shared provenance
    ]
    assert duplicate_mask(items, existing) == [True, False, False, False, True, False]


def test_provenance_without_signals_never_matches():
    assert duplicate_mask([("x", "world", provenance({}))], [("x", "world", provenance({}))]) == [False]
