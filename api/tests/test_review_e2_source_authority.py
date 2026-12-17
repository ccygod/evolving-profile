"""E2: unattributed rows do not outrank assistant claims.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

import pytest

from evolving_profile_api.engine.memories.source_authority import (
    ASSISTANT_UNCONFIRMED,
    EXTERNAL_TEXT,
    SYSTEM_INFERRED,
    UNKNOWN_LEGACY,
    classify_source_authority,
)


# --------------------------------------------------------------------------- E2


@pytest.mark.parametrize(
    "text,meta,fact_type,level",
    [
        ("助手报告已发布示例版本", {}, "world", ASSISTANT_UNCONFIRMED),
        ("The assistant committed the example fix", {}, "experience", ASSISTANT_UNCONFIRMED),
        ("[助手·未确认] 示例", {}, "world", ASSISTANT_UNCONFIRMED),
        ("assistant statement (not user-confirmed): 示例", {}, "world", ASSISTANT_UNCONFIRMED),
        ("【第三方】某示例网页称", {}, "world", EXTERNAL_TEXT),
        ("[第三方] 示例", {}, "world", EXTERNAL_TEXT),
        ("用户要求调整示例预算", {"source": "example-ledger-bridge"}, "world", ASSISTANT_UNCONFIRMED),
        ("示例项目预算45万元", {}, "world", UNKNOWN_LEGACY),
        ("Claude Code 支持示例钩子", {}, "world", UNKNOWN_LEGACY),
        ("示例观察", {"supporting_source_authority": {"sources": [{"x": 1}]}}, "observation", SYSTEM_INFERRED),
    ],
)
def test_e2_unattributed_rows_do_not_outrank_assistant_claims(monkeypatch, text, meta, fact_type, level):
    monkeypatch.delenv("EVOLVING_PROFILE_API_SOURCE_AUTHORITY_TEXT_SIGNALS", raising=False)
    assert classify_source_authority(text, meta, fact_type)[0] == level


def test_e2_switch_off_restores_prefix_only_rule(monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_API_SOURCE_AUTHORITY_TEXT_SIGNALS", "0")
    assert classify_source_authority("助手报告已发布示例版本", {}, "world")[0] == UNKNOWN_LEGACY
    assert classify_source_authority("x", {"source": "example-ledger-bridge"}, "world")[0] == UNKNOWN_LEGACY
    obs = {"supporting_source_authority": {"sources": [{"x": 1}]}}
    assert classify_source_authority("o", obs, "observation")[0] == UNKNOWN_LEGACY
