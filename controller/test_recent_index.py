import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recent_index as R


def row(at, **extra):
    return {"at": at, **extra}


class RecentIndexTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "recall-trace-index.json"

    def ids(self):
        return [key for key, _ in R.iterate(self.path)]

    def test_old_json_is_imported_once_and_left_alone(self):
        self.path.write_text(json.dumps({"entries": {"old": row("2026-01-01", text="旧\ud83d")}}))
        before = self.path.read_bytes()
        self.assertEqual(self.ids(), ["old"])                       # readable before any write
        R.upsert(self.path, "new", lambda _: row("2026-01-02"), keep=5)
        self.assertEqual(self.ids(), ["new", "old"])
        self.path.write_text(json.dumps({"entries": {"late": row("2026-01-03")}}))
        self.assertEqual(self.ids(), ["new", "old"])
        self.path.write_bytes(before)
        self.assertEqual(R.get(self.path, "old")["text"], "旧\ud83d")

    def test_lanes_are_bounded_separately(self):
        for i in range(6):
            R.upsert(self.path, f"real{i}", lambda _, i=i: row(f"2026-01-0{i + 1}"), keep=2)
            R.upsert(self.path, f"probe{i}", lambda _, i=i: [row(f"2026-02-0{i + 1}", prompt_origin="test_probe")], keep=2)
        self.assertEqual(self.ids(), ["probe5", "probe4", "real5", "real4"])

    def test_lookup_by_hook_and_missing(self):
        R.upsert(self.path, "a", lambda _: row("1", hook_invocation_id="hook-a"), keep=5)
        self.assertEqual(dict(R.iterate(self.path, ["hook-a"])), {})
        self.assertEqual(list(dict(R.iterate(self.path, ["hook-a"], hooks=True))), ["a"])
        self.assertIsNone(R.get(self.path, "nope"))
        self.assertEqual(list(R.iterate(self.path, [])), [])

    def test_concurrent_writers_lose_nothing(self):
        def work(n):
            for i in range(10):
                R.upsert(self.path, "shared", lambda now: [*(now or []), row(f"{n}-{i}")], keep=5)
        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(len(R.get(self.path, "shared")), 40)

    def test_failed_update_keeps_the_old_entry(self):
        R.upsert(self.path, "a", lambda _: row("1"), keep=5)
        with self.assertRaises(KeyError):
            R.upsert(self.path, "a", lambda now: now["missing"], keep=5)
        self.assertEqual(R.get(self.path, "a"), row("1"))

    def test_damaged_database_is_replaced_on_the_next_write(self):
        R.upsert(self.path, "a", lambda _: row("1"), keep=5)
        target = R.database_path(self.path)
        for damage in (b"garbage" * 2000, b"SQLite format 3\x00" + b"\xff" * 9000):
            for suffix in ("-wal", "-shm"):
                target.with_name(target.name + suffix).unlink(missing_ok=True)
            target.write_bytes(damage)
            R.upsert(self.path, "b", lambda _: row("2"), keep=5)
            self.assertEqual(self.ids(), ["b"])
            self.assertEqual(target.with_name(target.name + ".damaged").read_bytes(), damage)

    def test_a_locked_database_is_not_treated_as_damaged(self):
        R.upsert(self.path, "a", lambda _: row("1"), keep=5)
        with patch.object(R, "_upsert", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                R.upsert(self.path, "b", lambda _: row("2"), keep=5)
        self.assertEqual(self.ids(), ["a"])


class BookkeepingFailureTest(unittest.TestCase):
    """A full disk or a damaged status view must not turn a finished recall into an error."""

    def test_recall_audit_failure_is_reported_not_raised(self):
        import controller
        with tempfile.TemporaryDirectory() as name:
            app = object.__new__(controller.MemoryQueryController)
            app.audit_path = Path(name) / "audit.jsonl"
            app.status = controller.ControllerState(Path(name) / "status.json")
            event = {"event": "recall", "execution_id": "e1", "query_id": "q1", "at": "2026-01-01T00:00:00+00:00"}
            full = OSError(28, "No space left on device")
            with patch.object(controller, "append_jsonl", side_effect=full), patch.object(controller, "atomic_json", side_effect=full):
                app._append_audit_event(event)
                self.assertEqual(app.status.snapshot()["audit_write_errors"], 1)
                self.assertIn("status_write_error", app.status.snapshot())
                store = controller.ProjectStateStore(Path(name) / "projects.json")
                self.assertTrue(store.touch({"project_key": "p"}, "q")["available"])
            app._append_audit_event(event)
            self.assertEqual(len(app.audit_path.read_text().splitlines()), 1)
            app.status.update(x=1)
            self.assertNotIn("status_write_error", app.status.snapshot())


if __name__ == "__main__":
    unittest.main()
