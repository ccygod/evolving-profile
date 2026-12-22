"""One bad row, one torn write or one unclear answer must not stop every host's retention."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import retention_worker
from lib.retention_queue import RetentionQueue

OLD = "2020-01-01T00:00:00Z"


class RetentionFaults(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); self.q = RetentionQueue(self.root / "q.json", threshold_tokens=12000)
        self.state = self.root / "retention/worker-state.json"
        self.config = {"autoRetain": True, "evolvingProfileApiUrl": "http://x", "retainQueuePath": str(self.q.path)}
        self.posts, self.status = [], "completed"

    def add(self, sid, text="原话"):
        self.q.capture(sid, 1, "b", "/" + sid, text + sid, {}, OLD)

    def run_worker(self):
        def request(_c, method, path, body=None, timeout=None):
            if method == "POST":
                self.posts.append(body["operation_id"]); return {"success": True, "operation_id": body["operation_id"]}
            return {}
        with patch.object(retention_worker.HindsightClient, "_request", request), \
                patch.object(retention_worker.HindsightClient, "operation_status", lambda *a, **k: {"status": self.status} if self.status else {}):
            return retention_worker.run_once(self.config, self.root)["status"]

    def intent(self):
        batch = self.q._select_batches(self.q._read(), force_tail=True)[0]
        intent = {"batch_id": batch["batch_id"], "bank_id": "b", "operation_id": "op", "item_ids": batch["item_ids"]}
        retention_worker.atomic(self.state, {"intent": intent}); return batch

    def test_intent_whose_rows_are_already_settled_does_not_hold_later_batches(self):
        self.add("s1"); batch = self.intent()
        self.q.mark_submitted(batch["batch_id"], "op", item_ids=batch["item_ids"])  # killed before the state write
        self.add("s2")
        self.assertEqual(self.run_worker(), "submitted")
        self.assertEqual([r["session_id"] for r in self.q._read()["items"]], ["s2"])

    def test_unknown_status_is_not_an_acknowledgement_and_keeps_the_intent(self):
        self.add("s1"); self.intent()
        for status in (None, "archived"):
            self.status = status
            retention_worker.atomic(self.state, {"intent": json.loads(self.state.read_text())["intent"]})
            self.assertEqual(self.run_worker(), "status_unavailable")
            self.assertIn("intent", json.loads(self.state.read_text()))
            self.assertNotIn("operation_id", self.q._read()["items"][0])

    def test_partly_missing_snapshot_is_released(self):
        self.add("s1"); self.intent(); state = json.loads(self.state.read_text())
        state["intent"]["item_ids"].append("gone"); retention_worker.atomic(self.state, state); self.status = "not_found"
        self.assertEqual(self.run_worker(), "intent_released")
        self.assertEqual(self.run_worker(), "submitted")

    def test_bad_rows_are_repaired_or_held_alone(self):
        for sid in ("good", "time", "bank"):
            self.add(sid)
        data = self.q._read(); rows = {r["session_id"]: r for r in data["items"]}
        rows["time"]["captured_at"] = "bad"; rows["time"].pop("project_id"); rows["bank"].pop("bank_id")
        self.q._write(data)
        self.assertEqual(self.run_worker(), "submitted")
        rows = {r["session_id"]: r for r in self.q._read()["items"]}
        self.assertTrue(rows["bank"]["retention_quarantine"]["reason"].startswith("malformed_item"))
        self.assertNotIn("retention_quarantine", rows["time"])

    def test_torn_queue_file_falls_back_to_the_previous_version(self):
        self.add("s1"); self.add("s2"); self.q.path.write_text("")
        self.add("s3")
        self.assertEqual({r["session_id"] for r in self.q._read()["items"]}, {"s1", "s3"})
        self.assertEqual(len(list(self.root.glob("q.json.corrupt-*"))), 1)


if __name__ == "__main__":
    unittest.main()
