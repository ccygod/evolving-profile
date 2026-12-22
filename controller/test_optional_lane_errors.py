import re

import controller


def test_failed_optional_lane_is_reported_without_failing_the_recall(capsys):
    result = {"results": [1]}
    controller_cls = next(c for c in vars(controller).values() if isinstance(c, type) and hasattr(c, "_note_optional_lane_failure"))
    controller_cls._note_optional_lane_failure(result, "database_lanes", RuntimeError("no connection"))
    assert result["results"] == [1]
    assert result["query_controller"]["optional_lane_errors"] == {"database_lanes": "RuntimeError"}
    assert "database_lanes failed: RuntimeError: no connection" in (line := capsys.readouterr().err)
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} optional recall lane ", line)  # the form scripts/ep-health-watch.py counts
