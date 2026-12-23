import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "controller"), str(ROOT / "host-adapter")]
import controller as C  # noqa: E402
from lib import speech_act as sa  # noqa: E402

NO_LANES = type("Lanes", (), {"result": staticmethod(lambda: ([], [], None))})


def test_answer_stays_ahead_of_the_request_after_the_trust_pass():
    asked = {"id": "ask", "type": "world", "text": "检查一下备份系统", "metadata": {"_ccy_admission": {sa.META_KEY: sa.ONE_SHOT}}}
    answer = {"id": "answer", "type": "experience", "text": "Assistant statement (not user-confirmed): 已修复",
              "metadata": {"_ccy_admission": {"decision": sa.OUTCOME_DECISION}}}
    report = {"id": "report", "type": "experience", "text": "Assistant statement (not user-confirmed): 其他", "metadata": {}}
    fact = {"id": "fact", "type": "world", "text": "备份放在外接硬盘上", "metadata": {}}
    result = {"results": [asked, report, answer, fact]}
    C.MemoryQueryController._apply_v6_trust_and_state(object.__new__(C.MemoryQueryController), result, {"query": "x"}, NO_LANES)
    assert [row["id"] for row in result["results"]] == ["answer", "fact", "report", "ask"]
