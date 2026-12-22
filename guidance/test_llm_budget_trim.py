"""Trimming the usage log while other processes append must not lose their calls."""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent


def test_parallel_trims_lose_no_call(tmp_path):
    log = tmp_path / "usage.jsonl"
    old = json.dumps({"at": (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(), "scope": "old", "total_tokens": 1, "pad": "x" * 200})
    log.write_text((old + "\n") * 3000)
    code = (f"import sys; sys.path.insert(0, {str(HERE)!r})\nfrom pathlib import Path\nimport llm_budget_guard as g\n"
            "g._MAX_LOG_BYTES = 60000\n"
            "for i in range(300): g.record_usage(f'{sys.argv[1]}-{i}', 'm', {'total_tokens': 5}, path=Path(sys.argv[2]))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(n), str(log)], env=dict(os.environ)) for n in range(6)]
    assert [p.wait(120) for p in procs] == [0] * 6
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert len({r["scope"] for r in rows if r["scope"] != "old"}) == 1800
    assert len(rows) == 1800
    assert not list(tmp_path.glob("*.tmp"))


def test_failed_trim_still_records_the_call(tmp_path, monkeypatch):
    sys.path.insert(0, str(HERE))
    import llm_budget_guard as guard
    log = tmp_path / "usage.jsonl"
    log.write_text("{}\n" * 50)
    monkeypatch.setattr(guard, "_MAX_LOG_BYTES", 10)
    monkeypatch.setattr(guard, "_trim", lambda path: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    guard.record_usage("s", "m", {"total_tokens": 5}, path=log)
    assert '"scope":"s"' in log.read_text().splitlines()[-1]
