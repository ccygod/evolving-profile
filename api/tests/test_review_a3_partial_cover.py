"""A3: a supersede that would hide other still-valid content becomes a conflict.

Review / acceptance fixes, 2026-12-17. Fictional data; test pg0 instance.
"""

from datetime import timedelta


from evolving_profile_api.engine.memories.source_authority import UNKNOWN_LEGACY
from evolving_profile_api.engine.memories.supersession_rules import (
    CandidatePair,
    MemoryRow,
    decide,
)

from .test_supersession_db import T0


# --------------------------------------------------------------------------- A3


def _pair(old_text, new_text, attribute="price"):
    old = MemoryRow("o", old_text, "world", T0, UNKNOWN_LEGACY)
    new = MemoryRow("n", new_text, "world", T0 + timedelta(days=2), UNKNOWN_LEGACY)
    return CandidatePair(old=old, new=new, attribute=attribute, old_value="45", new_value="50", shared_subjects=["示例"])


def test_a3_supersede_downgraded_when_old_row_carries_more(monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_API_SUPERSESSION_PARTIAL_COVER_CONFLICT", raising=False)
    multi = _pair("示例合同总价45万元，交付日期3月1日", "示例合同总价改为50万元")
    d = decide(multi, "supersede", "m")
    assert d.action == "conflict" and "date" in d.reason
    longer = _pair("示例合同总价45万元，含三年运维、两次现场培训以及全部备品备件的供货安排", "示例合同总价改为50万元")
    assert decide(longer, "supersede").action == "conflict"
    plain = _pair("示例合同总价45万元", "示例合同总价改为50万元")
    assert decide(plain, "supersede").action == "supersede"
    monkeypatch.setenv("EVOLVING_PROFILE_API_SUPERSESSION_PARTIAL_COVER_CONFLICT", "0")
    assert decide(multi, "supersede").action == "supersede"


def test_a3_prompt_mentions_uncovered_information():
    from evolving_profile_api.engine.memories.supersession_pass import ADJUDICATION_PROMPT

    assert "does not cover" in ADJUDICATION_PROMPT and "coexist" in ADJUDICATION_PROMPT
