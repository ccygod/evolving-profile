import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from v6 import ledger_bank_bridge as bridge


def row(seq, text, role="user"):
    return (seq, role, dt.datetime(2026, 11, 20, tzinfo=dt.timezone.utc), text, "/p")


class LedgerBankBridgeTest(unittest.TestCase):
    def test_batches_respect_char_budget_and_keep_order(self):
        rows = [row(i, "x" * 5000) for i in range(5)]
        batches = bridge._batches(rows)
        self.assertGreater(len(batches), 1)
        self.assertEqual([r[0] for b in batches for r in b], list(range(5)))
        for b in batches:
            self.assertLessEqual(sum(len(r[3]) + 16 for r in b), bridge.MAX_BATCH_CHARS + 5016)

    def test_truncate_marks_cut(self):
        self.assertTrue(bridge._truncate("a" * 10, 4).startswith("aaaa…[truncated 6"))
        self.assertEqual(bridge._truncate("abc", 4), "abc")

    def test_bootstrap_skips_manually_retained_range(self):
        class Cur:
            def __init__(self):
                self.calls = []
                self.results = [(dt.datetime(2026, 11, 18, tzinfo=dt.timezone.utc),), (41,)]
            def execute(self, sql, params):
                self.calls.append(params)
            def fetchone(self):
                return self.results.pop(0)
        cur = Cur()
        self.assertEqual(bridge._bootstrap_seq(cur, "bank", "antigravity", "023f74ba-87b7"), 41)
        self.assertEqual(cur.calls[0][1], "antigravity-023f74ba-%")

    def test_bootstrap_without_manual_docs(self):
        class Cur:
            def execute(self, sql, params):
                pass
            def fetchone(self):
                return (None,)
        self.assertEqual(bridge._bootstrap_seq(Cur(), "bank", "antigravity", "abc"), -1)


API = Path(__file__).resolve().parents[2] / "api"
sys.path.insert(0, str(API))
try:
    from evolving_profile_api.engine.memories.source_authority import classify_source_authority
    from evolving_profile_api.engine.retain import source_attribution as attribution
except Exception:  # noqa: BLE001  (API dependencies missing in this environment)
    attribution = None

BATCH = [
    (3, "user", dt.datetime(2026, 12, 1, 8, 0, tzinfo=dt.timezone.utc), "请把导出脚本改成按月分表", "/p"),
    (4, "assistant", dt.datetime(2026, 12, 1, 8, 1, tzinfo=dt.timezone.utc), "助手已把脚本改成按月分表并发布。", "/p"),
]
SRC = {"session_id": "s1", "host": "antigravity", "seq_range": [3, 4]}


class RoleAttributionTest(unittest.TestCase):
    def test_content_carries_one_role_header_per_message(self):
        content = bridge.build_content(SRC, BATCH)
        self.assertIn("[role: user; seq: 3; at: 2026-12-01T08:00:00+00:00]", content)
        self.assertIn("[role: assistant; seq: 4;", content)
        self.assertTrue(content.startswith("[source_record: "))
        legacy = bridge.build_content(SRC, BATCH, per_message_record=False)
        self.assertIn("[role: assistant]\n助手已把脚本", legacy)
        self.assertNotIn("seq:", legacy.split("\n\n", 1)[1])

    @unittest.skipIf(attribution is None, "api package not importable")
    def test_api_attributes_each_fact_to_the_message_role(self):
        meta = {"source": "antigravity-ledger-bridge", "source_attribution_required": bridge.ATTRIBUTION_REQUIRED}
        content = bridge.build_content(SRC, BATCH)
        messages = attribution.source_messages(content)
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[0]["source_record"].get("seq"), "3")
        self.assertEqual(messages[0]["source_record"].get("host"), "antigravity")     # batch record rides on the first message
        witnesses = attribution.verbatim_witnesses(content, meta)
        levels = [classify_source_authority(text, wm, ft)[0] for text, ft, wm in witnesses]
        self.assertEqual(levels, ["user_stated", "assistant_unconfirmed"])

    @unittest.skipIf(attribution is None, "api package not importable")
    def test_without_the_flag_no_role_metadata_never_ranks_as_user_stated(self):
        """Old submissions carry no role metadata; the API's text-signal fallback keeps them below user statements."""
        meta = {"source": "antigravity-ledger-bridge"}
        self.assertFalse(attribution.requires_attribution(meta))
        self.assertIn(classify_source_authority("助手报告已发布", meta)[0], ("assistant_unconfirmed", "unknown_legacy"))

    def test_switch_off_restores_the_old_submission(self):
        with mock.patch.dict(os.environ, {"EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION": "0"}):
            self.assertFalse(bridge.role_attribution_enabled())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION", None)
            self.assertTrue(bridge.role_attribution_enabled())


class _FakeCur:
    def __init__(self, owner):
        self.owner, self.sql = owner, ""

    def execute(self, sql, params=None):
        self.sql = sql
        self.owner.queries.append(sql)

    def fetchall(self):
        if "GROUP BY host, session_id" in self.sql:
            return [("antigravity", "sess-1", 4, BATCH[-1][2], 60.0)]
        return [(s, r, t, b, p) for s, r, t, b, p in BATCH]

    def fetchone(self):
        return (None,)


class _FakeConn:
    def __init__(self):
        self.queries = []

    def set_session(self, **kw):
        pass

    def cursor(self):
        return _FakeCur(self)

    def close(self):
        pass


class SubmissionTest(unittest.TestCase):
    def run_bridge(self, env=None):
        conn, sent = _FakeConn(), []

        def post(api, bank, item, op, timeout=45):
            sent.append(item)
            return 202, {"success": True, "operation_id": op}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bridge, "_connect", return_value=conn), \
                mock.patch.object(bridge, "_post", side_effect=post), mock.patch.dict(os.environ, env or {}):
            os.environ.pop("EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION", None) if not env else None
            result = bridge.run(bank="b", hosts=("antigravity",), state_path=Path(tmp) / "s.json",
                                api_base="http://x", dsn=None, min_idle_min=0)
        return result, conn, sent

    def test_submission_requires_role_attribution_and_skips_automated_events(self):
        result, conn, sent = self.run_bridge()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["metadata"]["source_attribution_required"], "role_quote_v1")
        self.assertEqual(sent[0]["metadata"]["source"], "antigravity-ledger-bridge")
        self.assertIn("[role: assistant; seq: 4;", sent[0]["content"])
        self.assertTrue(any("NOT coalesce(is_automated, false)" in q for q in conn.queries))

    def test_switch_off_submits_the_legacy_shape(self):
        _result, _conn, sent = self.run_bridge({"EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION": "0"})
        self.assertNotIn("source_attribution_required", sent[0]["metadata"])
        self.assertIn("[role: assistant]\n", sent[0]["content"])


if __name__ == "__main__":
    unittest.main()
