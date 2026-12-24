"""The day of a memory is the day of the person, whatever zone the sender wrote the time in. Dates are invented."""
from datetime import datetime

import pytest

from evolving_profile_api.engine.retain import fact_extraction as fe

SAME_MOMENT = ["2030-05-01T18:00:00-07:00", "2030-05-02T01:00:00+00:00", "2030-05-02T09:00:00+08:00"]


@pytest.mark.parametrize("sent", SAME_MOMENT)
def test_prompt_and_fallback_use_the_same_day(sent, monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_TZ", raising=False)
    at = datetime.fromisoformat(sent)
    assert fe._infer_temporal_date("it happens today", at) == "2030-05-02T00:00:00+00:00"
    assert fe._infer_temporal_date("it was yesterday", at) == "2030-05-01T00:00:00+00:00"
    assert "Thursday, May 02, 2030" in fe._build_user_message("text", 0, 1, at, "") 
