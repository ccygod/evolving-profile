"""Provider outages never quarantine a retention batch for good.

Before: a remote operation that failed because the model provider was out of quota spent
the three ordinary retries within minutes and the batch was quarantined permanently, with
nothing that ever retried it. Now outage-shaped failures wait and retry without spending
the ordinary budget, and batches already held after an outage are retried in place.
"""
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from lib.retention_queue import RetentionQueue

QUOTA = "RuntimeError: Fact extraction failed: chunk 0: PermissionDeniedError: Error code: 403 - insufficient_user_quota"
BAD_OUTPUT = "RuntimeError: Fact extraction failed: chunk 0: ValidationError: 2 validation errors"


class OutageRetryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.posts = []
        self.retries = []
        self.status = "completed"
        self.error = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                body = {"status": owner.status}
                if owner.error:
                    body["error_message"] = owner.error
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                if self.path.endswith("/retry"):
                    owner.retries.append(self.path)
                    owner.status = "pending"
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"success":true}')
                    return
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.posts.append(payload)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "operation_id": "op1"}).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.queue = RetentionQueue(self.root / "queue.json", threshold_tokens=12000)
        self.config = {
            "autoRetain": True,
            "retainQueuePath": str(self.queue.path),
            "retainTokenThreshold": 12000,
            "retainTailMinAgeSeconds": 1800,
            "evolvingProfileApiUrl": f"http://127.0.0.1:{self.server.server_port}",
        }
        self.write_config()

    def write_config(self, **extra):
        (self.root / "config.json").write_text(json.dumps({**self.config, **extra}))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def capture(self, project, content="虚构的用户原话"):
        self.queue.capture(session_id=project, message_count=1, bank_id="test-bank", project=project,
                           content=content, metadata={"source": "codex-hook-token-batch"},
                           captured_at="2020-01-01T00:00:00Z")

    def run_worker(self):
        p = subprocess.run([sys.executable, str(Path(__file__).parent / "retention_worker.py"), "--once",
                            "--config", str(self.root / "config.json"), "--state-root", str(self.root)],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def state(self, **values):
        path = self.root / "retention/worker-state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        current = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps({**current, **values}))

    def submit_one(self, project="bad"):
        self.capture(project)
        first = self.queue._select_batches(self.queue._read(), force_tail=True)[0]
        self.assertTrue(self.queue.mark_submitted(first["batch_id"], "op1", item_ids=first["item_ids"]))

    def test_outage_failure_retries_without_spending_the_ordinary_budget(self):
        self.submit_one()
        # The ordinary budget is already spent: before the fix this run quarantined the batch.
        self.state(retry_counts={"op1": 3}, next_retry_at_epoch=0)
        self.status, self.error = "failed", QUOTA
        out = self.run_worker()
        self.assertEqual(out["status"], "retry_requested_provider_outage")
        self.assertEqual(len(self.retries), 1)
        self.assertGreater(out["next_retry_at_epoch"], datetime.now(timezone.utc).timestamp() + 600)
        row = self.queue.snapshot()["items"][0]
        self.assertEqual(row["operation_id"], "op1")
        self.assertNotIn("retention_quarantine", row)
        self.assertEqual(len(self.posts), 0)

    def test_outage_retries_are_bounded(self):
        self.submit_one()
        self.write_config(retainOutageMaxRetries=2)
        self.state(retry_counts={"op1": 3}, outage_retry_counts={"op1": 2}, next_retry_at_epoch=0)
        self.status, self.error = "failed", QUOTA
        self.assertEqual(self.run_worker()["status"], "retry_quarantined")

    def test_input_shaped_failure_keeps_the_existing_ladder(self):
        self.submit_one()
        self.state(retry_counts={"op1": 3}, next_retry_at_epoch=0)
        self.status, self.error = "failed", BAD_OUTPUT
        self.assertEqual(self.run_worker()["status"], "retry_quarantined")

    def test_switch_off_restores_previous_behaviour(self):
        self.submit_one()
        self.write_config(retainOutageAwareRetry=False, retainOutageRequeueEnabled=False)
        self.state(retry_counts={"op1": 3}, next_retry_at_epoch=0)
        self.status, self.error = "failed", QUOTA
        self.assertEqual(self.run_worker()["status"], "retry_quarantined")
        self.state(next_retry_at_epoch=0)
        self.run_worker()
        self.assertIn("retention_quarantine", self.queue.snapshot()["items"][0])
        self.assertEqual(self.retries, [])

    def _quarantine_after_outage(self, held_hours=2):
        self.submit_one()
        self.queue.quarantine_operation("op1", "retention_retry_exhausted:failed")
        state = self.queue._read()
        held = (datetime.now(timezone.utc) - timedelta(hours=held_hours)).isoformat()
        for item in state["items"]:
            item["retention_quarantine"]["at"] = held
        self.queue._write(state)

    def test_batch_held_after_an_outage_is_retried_in_place(self):
        self._quarantine_after_outage()
        self.status, self.error = "failed", QUOTA
        out = self.run_worker()
        self.assertEqual(out["status"], "outage_quarantine_requeued")
        self.assertEqual(len(self.retries), 1)
        self.assertTrue(self.retries[0].endswith("/operations/op1/retry"))
        row = self.queue.snapshot()["items"][0]
        self.assertEqual(row["operation_id"], "op1")
        self.assertNotIn("retention_quarantine", row)
        self.assertNotIn("retention_origin_hold", row)
        self.assertEqual(row["retention_outage_requeue"]["count"], 1)
        self.assertEqual(self.posts, [])  # content is never resent
        # Completion of the retried operation removes the rows as usual.
        self.status, self.error = "completed", None
        self.state(next_retry_at_epoch=0)
        self.run_worker()
        self.assertEqual(self.queue.snapshot()["items"], [])

    def test_requeue_waits_for_the_cooldown_and_skips_input_shaped_failures(self):
        self._quarantine_after_outage(held_hours=0)
        self.status, self.error = "failed", QUOTA
        self.run_worker()
        self.assertEqual(self.retries, [])
        state = self.queue._read()
        for item in state["items"]:
            item["retention_quarantine"]["at"] = "2020-01-01T00:00:00+00:00"
        self.queue._write(state)
        self.error = BAD_OUTPUT
        self.state(next_retry_at_epoch=0)
        self.run_worker()
        self.assertEqual(self.retries, [])
        self.assertIn("retention_quarantine", self.queue.snapshot()["items"][0])

    def test_requeue_is_bounded_per_group(self):
        self._quarantine_after_outage()
        self.status, self.error = "failed", QUOTA
        self.assertEqual(self.run_worker()["status"], "outage_quarantine_requeued")
        # It fails again and runs out of retries: held again, carrying the requeue count.
        self.write_config(retainOutageMaxRetries=0)
        self.state(retry_counts={"op1": 3}, next_retry_at_epoch=0)
        self.status = "failed"
        self.assertEqual(self.run_worker()["status"], "retry_quarantined")
        row = self.queue.snapshot()["items"][0]
        self.assertEqual(row["retention_quarantine"]["outage_requeues"], 1)
        self.write_config(retainOutageMaxRetries=0, retainOutageRequeueMax=1)
        state = self.queue._read()
        for item in state["items"]:
            item["retention_quarantine"]["at"] = "2020-01-01T00:00:00+00:00"
        self.queue._write(state)
        self.state(next_retry_at_epoch=0)
        retries_before = len(self.retries)
        self.run_worker()
        self.assertEqual(len(self.retries), retries_before)


if __name__ == "__main__":
    unittest.main()
