"""Acceptance is not storage: the bridge follows a submission to its end and never trusts an unclear answer."""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from v6 import ledger_bank_bridge as bridge  # noqa: E402

AT = dt.datetime(2026, 12, 1, 8, 0, tzinfo=dt.timezone.utc)
ROWS = [(3, "user", AT, "请把导出脚本改成按月分表", "/p"), (4, "assistant", AT, "已把脚本改成按月分表。", "/p")]


class Cur:
    stored = None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params

    def fetchall(self):
        if "GROUP BY host, session_id" in self.sql:
            return [("antigravity", "sess-1", 4, AT, 60.0)]
        if "'tool_call'" in self.sql:
            return []
        return [(*r, None) for r in ROWS if r[0] > self.params[2]]

    def fetchone(self):
        return (self.stored if "seq_range" in self.sql else None,)


class Conn:
    def set_session(self, **kw): pass
    def cursor(self): return Cur()
    def close(self): pass


class BridgeFaults(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "s.json"; self.sent = []; self.retried = []
        Cur.stored = None

    def run_bridge(self, answer=None, status=None):
        def post(api, bank, item, op, timeout=45):
            self.sent.append(op)
            return answer if answer else (200, {"success": True, "operation_id": op})
        with mock.patch.object(bridge, "_connect", return_value=Conn()), mock.patch.object(bridge, "_post", side_effect=post), \
                mock.patch.object(bridge, "_get_status", return_value=status), \
                mock.patch.object(bridge, "_retry", side_effect=lambda a, b, op, timeout=10: self.retried.append(op) or True):
            return bridge.run(bank="b", hosts=("antigravity",), state_path=self.state, api_base="http://x", dsn=None, min_idle_min=0)

    def rec(self):
        return json.loads(self.state.read_text())["sessions"]["antigravity:sess-1"]

    def test_unclear_answers_keep_the_watermark(self):
        for answer in ((200, {}), (200, None), (409, {"error": "x"}), (0, {"error": "timeout"}), (500, {})):
            with self.subTest(answer=answer):
                self.state.unlink(missing_ok=True)
                self.run_bridge(answer)
                self.assertEqual(self.rec()["seq"], -1)

    def test_vanished_operation_is_sent_again_with_the_same_id(self):
        self.run_bridge(); self.assertEqual(self.rec()["seq"], 4)
        self.run_bridge(status="not_found")
        self.assertEqual(len(self.sent), 2); self.assertEqual(len(set(self.sent)), 1)

    def test_failed_operation_is_retried_in_place_and_completed_is_forgotten(self):
        self.run_bridge(); self.run_bridge(status="failed")
        self.assertEqual(self.retried, self.sent)
        self.run_bridge(status="completed")
        self.assertNotIn("inflight", self.rec()); self.assertEqual(len(self.sent), 1)

    def test_unknown_status_waits(self):
        self.run_bridge(); self.run_bridge(status=None)
        self.assertEqual(len(self.rec()["inflight"]), 1); self.assertEqual(len(self.sent), 1)

    def test_lost_state_resumes_from_what_is_stored(self):
        Cur.stored = 4
        self.assertEqual(self.run_bridge()["submitted"], 0)

    def test_damaged_state_is_kept_and_reported(self):
        self.state.write_text("")
        with self.assertRaises(ValueError):
            self.run_bridge()
        self.assertEqual(self.state.read_text(), ""); self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
