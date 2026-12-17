"""K4：读路径给候选加历史效用标注——只标注，条数顺序不变；信用库不存在时原样返回、不建连接。"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib import recall_delivery as rd


class FakeLookup:
    cfg = {"host_family": {"codex": "openai"}}

    def annotation(self, memory_id, family=None):
        if memory_id == "m2":
            return {"label_zh": "多次有益", "n": 4}
        return None


class UtilityAnnotateTests(unittest.TestCase):
    def test_annotate_only(self):
        rows = [{"id": "m1", "text": "a"}, {"id": "m2", "text": "b"}, {"id": "m3"}]
        before = [dict(r) for r in rows]
        out = rd.annotate_utility(rows, host="codex", lookup=FakeLookup())
        self.assertIs(out, rows)
        self.assertEqual([r["id"] for r in out], ["m1", "m2", "m3"])
        self.assertEqual(out[0], before[0])
        self.assertEqual(out[1]["utility_hint"], "多次有益（n=4，仅供参考）")

    def test_no_db_is_noop(self):
        with patch.dict(os.environ, {"EVOLVING_PROFILE_STATE_ROOT": "/nonexistent-ep-state"}):
            rd._UTILITY_LOOKUP.clear()
            self.assertIsNone(rd.utility_lookup())
            rows = [{"id": "m1"}]
            self.assertEqual(rd.annotate_utility(rows), [{"id": "m1"}])
            self.assertEqual(rd._UTILITY_LOOKUP, {})

    def test_switch_off(self):
        self.assertIsNone(rd.utility_lookup({rd.ENV_UTILITY_ANNOTATE: "off"}))


if __name__ == "__main__":
    unittest.main()
