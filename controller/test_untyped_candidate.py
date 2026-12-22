import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "controller"), str(ROOT / "host-adapter")]
import controller as C  # noqa: E402

CONTEXT = {field: "x" for field in C.CONTEXT_FIELDS}


def test_listing_row_without_type_does_not_fail_the_recall():
    row = {"id": "m1", "text": "原话", "fact_type": "world"}
    result = C.finalize_admission(CONTEXT, [row, {"id": "m2", "text": "没有类型"}], admitted=[row], rejected=[], deferred=[])
    assert [item["type"] for item in result["items"]] == ["world", "unknown"]
    assert [d["record_id"] for d in result["decisions"]] == ["m1", "m2"]
