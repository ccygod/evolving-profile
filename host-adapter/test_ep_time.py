import os
import subprocess
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import ep_time  # noqa: E402

PROBE = r"""
import sys, time, json
sys.path.insert(0, %r)
from datetime import datetime, timezone
from lib import ep_time
at = datetime(2026, 12, 17, 6, 12, tzinfo=timezone.utc)  # 北京 12-17 14:12，洛杉矶 12-16 22:12
s, e = ep_time.day_bounds(ep_time.today(at))
print(json.dumps([str(ep_time.today(at)), s.astimezone(timezone.utc).isoformat(), e.astimezone(timezone.utc).isoformat(), ep_time.now().utcoffset().total_seconds()]))
""" % str(HERE)


class EpTimeTest(unittest.TestCase):
    def run_in_tz(self, tz_name):
        env = {**os.environ, "TZ": tz_name}
        env.pop("EVOLVING_PROFILE_TZ", None)
        out = subprocess.run([sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, check=True).stdout
        return out.strip()

    def test_same_day_and_bounds_under_any_process_tz(self):
        results = {name: self.run_in_tz(name) for name in ("America/Los_Angeles", "UTC", "Asia/Shanghai")}
        self.assertEqual(len(set(results.values())), 1, results)
        value = next(iter(results.values()))
        self.assertIn('"2026-12-17"', value)
        self.assertIn("2026-12-16T16:00:00+00:00", value)
        self.assertIn("2026-12-17T16:00:00+00:00", value)

    def test_day_cut_at_shanghai_midnight(self):
        before = datetime(2026, 12, 16, 15, 59, tzinfo=timezone.utc)
        after = datetime(2026, 12, 16, 16, 0, tzinfo=timezone.utc)
        self.assertEqual(ep_time.today(before), date(2026, 12, 16))
        self.assertEqual(ep_time.today(after), date(2026, 12, 17))

    def test_tz_override(self):
        old = os.environ.get("EVOLVING_PROFILE_TZ")
        os.environ["EVOLVING_PROFILE_TZ"] = "UTC"
        try:
            self.assertEqual(ep_time.now().utcoffset().total_seconds(), 0)
            os.environ["EVOLVING_PROFILE_TZ"] = "Not/AZone"
            self.assertEqual(ep_time.now().utcoffset().total_seconds(), 8 * 3600)
        finally:
            if old is None:
                os.environ.pop("EVOLVING_PROFILE_TZ", None)
            else:
                os.environ["EVOLVING_PROFILE_TZ"] = old

    def test_day_bounds_default_today(self):
        s, e = ep_time.day_bounds()
        self.assertEqual((e - s).total_seconds(), 86400)


if __name__ == "__main__":
    unittest.main()
