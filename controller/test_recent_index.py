import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
