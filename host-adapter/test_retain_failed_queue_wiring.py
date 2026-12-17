"""写入失败队列接线（A3）：提交失败后队列里有且只有一条，重复失败不重复入队，开关可关，入队本身出错不影响原流程。数据全为虚构。"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from lib.retention_queue import RetentionQueue

HERE = Path(__file__).resolve().parent
QUEUE_MODULE = HERE.parent / "scripts" / "retain_failed_queue.py"


def load_queue_module():
    spec = importlib.util.spec_from_file_location("rfq_under_test", QUEUE_MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeClient:
    """replay 演示模式只需要这个接口；演示不联网。"""

    def operation_status(self, bank, op):
        raise AssertionError("dry-run replay must not call the API")


class WorkerWiring(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"completed"}')

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(503); self.end_headers(); self.wfile.write(b"down")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.queue = RetentionQueue(self.root / "queue.json", threshold_tokens=12000)
        config = {"autoRetain": True, "retainQueuePath": str(self.queue.path), "retainTokenThreshold": 12000,
                  "retainTailMinAgeSeconds": 1800, "evolvingProfileApiUrl": f"http://127.0.0.1:{self.server.server_port}",
                  "retainStrategy": "conversations"}
        (self.root / "config.json").write_text(json.dumps(config))
        self.queue.capture(session_id="old", message_count=1, bank_id="test-bank", project="old",
                           content="虚构的用户原话", metadata={"source": "codex-hook-token-batch"},
                           captured_at="2020-01-01T00:00:00Z")

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.temp.cleanup()

    def run_worker(self, **env):
        e = {**os.environ, **env}
        p = subprocess.run([sys.executable, str(HERE / "retention_worker.py"), "--once", "--config", str(self.root / "config.json"),
                            "--state-root", str(self.root)], capture_output=True, text=True, timeout=20, env=e)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def pending(self):
        return sorted((self.root / "retain-failed" / "pending").glob("*.json"))

    def clear_backoff(self):
        path = self.root / "retention" / "worker-state.json"
        data = json.loads(path.read_text()); data["next_retry_at_epoch"] = 0; data.pop("intent", None); path.write_text(json.dumps(data))

    def test_failed_submit_leaves_exactly_one_entry_and_repeats_do_not_duplicate(self):
        self.assertEqual(self.run_worker()["status"], "retry_pending")
        files = self.pending()
        self.assertEqual(len(files), 1)
        first = json.loads(files[0].read_text())
        self.assertEqual(first["source"], "retention_worker")
        self.assertEqual(first["body"]["operation_id"], first["operation_id"])
        self.assertIn("虚构的用户原话", first["body"]["items"][0]["content"])
        self.clear_backoff()
        self.assertEqual(self.run_worker()["status"], "retry_pending")
        files = self.pending()
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["attempts"], 1)
        self.assertEqual(oct(files[0].stat().st_mode & 0o777), "0o600")

    def test_replay_demo_mode_reads_the_entry(self):
        self.run_worker()
        rfq = load_queue_module()
        rows = rfq.replay(FakeClient(), apply=False, root=self.root / "retain-failed")
        self.assertEqual([r["action"] for r in rows], ["would_replay"])
        self.assertIn("-batch-", rows[0]["document_id"])
        self.assertEqual(len(self.pending()), 1)

    def test_switch_off_writes_nothing(self):
        self.assertEqual(self.run_worker(EVOLVING_PROFILE_RETAIN_FAILED_QUEUE="0")["status"], "retry_pending")
        self.assertEqual(self.pending(), [])

    def test_enqueue_failure_does_not_change_the_worker_flow(self):
        (self.root / "retain-failed").write_text("a file where the directory should be")
        self.assertEqual(self.run_worker()["status"], "retry_pending")

    def test_missing_module_is_skipped(self):
        import retention_worker
        with patch.object(retention_worker.Path, "is_file", return_value=False):
            self.assertIsNone(retention_worker._enqueue_failed_retain("b", {"document_id": "d"}, RuntimeError("x"), state_root=self.root))
        self.assertEqual(self.pending(), [])


class RetainPyWiring(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"EVOLVING_PROFILE_STATE_ROOT": str(self.root)})
        self.env.start()

    def tearDown(self):
        self.env.stop(); self.temp.cleanup()

    def stop(self, retain, config, messages):
        class Failing:
            def __init__(self, *a, **k):
                pass

            def retain(self, **kwargs):
                raise RuntimeError("API unavailable")

        with patch.object(retain, "load_config", return_value=config), patch.object(retain, "read_transcript", return_value=messages), \
                patch.object(retain, "ham_emit"), patch("memory_turn_check.observe_stop"), \
                patch.object(retain, "record_provisional_timeline_events"), patch.object(retain, "record_semantic_lifecycle_events"), \
                patch.object(retain, "snapshot_journal", return_value={"text": ""}), \
                patch.object(retain, "archive_tool_journal", return_value={"durable": True}), patch.object(retain, "clear_checkpoint"), \
                patch.object(retain, "submit_answer_feedback"), patch.object(retain, "get_api_url", return_value="http://127.0.0.1:1"), \
                patch.object(retain, "HindsightClient", Failing), patch.object(retain, "ensure_bank_mission"), \
                patch("sys.stdin", io.StringIO(json.dumps({"session_id": "s-fict", "cwd": "/project", "transcript_path": "fixture"}))):
            retain.main()

    def test_direct_path_failure_enqueues_once_and_a_repeat_does_not_duplicate(self):
        import retain
        config = {"autoRetain": True, "retainQueuePath": str(self.root / "q.json"), "retainTokenThreshold": 1,
                  "scenarioCompletionGateEnabled": False, "assistantSelectiveRetentionShadow": False, "taskHandoffEnabled": False,
                  "retainTags": ["codex"], "retainContext": "codex"}
        messages = [{"role": "user", "content": "虚构的待记录消息，足够触发批次"}]
        self.stop(retain, config, messages)
        files = sorted((self.root / "retain-failed" / "pending").glob("*.json"))
        self.assertEqual(len(files), 1)
        entry = json.loads(files[0].read_text())
        self.assertEqual(entry["source"], "retain.py")
        self.assertTrue(entry["document_id"].startswith("codex-batch-"))
        self.assertIn("source_record", entry["body"]["items"][0]["content"])
        self.stop(retain, config, messages)  # 同一批次再次失败
        self.assertEqual(len(sorted((self.root / "retain-failed" / "pending").glob("*.json"))), 1)

    def test_helper_swallows_errors(self):
        import retain
        with patch("importlib.util.spec_from_file_location", side_effect=OSError("boom")):
            self.assertIsNone(retain._enqueue_failed_retain("b", {"document_id": "d", "content": "x"}, RuntimeError("x")))


if __name__ == "__main__":
    unittest.main()
