"""An agent_recall answer that only holds earlier corrections is not an empty one. Values are invented."""
import evolving_profile_controller_mcp as mcp


def test_corrections_count_as_returned():
    fixes = [{"id": "a"}, {"id": "b"}]
    assert mcp._returned_count({"returned_count": 0, "records": [], "error_fixes": fixes}, "agent_recall") == 2
    assert mcp._returned_count({"returned_count": 3, "error_fixes": fixes}, "agent_recall") == 5
    assert mcp._returned_count({"returned_count": 0, "records": []}, "agent_recall") == 0
