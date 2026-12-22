"""个人记录索引与会话交接：多个宿主同时写不丢行，文件读不出来时不覆盖。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import handoff, personal_records, state_json  # noqa: E402


def _race(tmp_path, code, workers=6):
    env = {**os.environ, "EVOLVING_PROFILE_STATE_ROOT": str(tmp_path), "HINDSIGHT_HANDOFF_STATE_PATH": str(tmp_path / "handoff.json")}
    env.pop("EVOLVING_PROFILE_PERSONAL_RECORDS_PATH", None)
    procs = [subprocess.Popen([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(HERE)!r})\n" + code, str(n)],
                              env=env, stderr=subprocess.PIPE, text=True) for n in range(workers)]
    return [p.communicate(timeout=120)[1][-300:] for p in procs]


def test_personal_records_from_parallel_hosts_all_survive(tmp_path):
    errors = _race(tmp_path, "from lib.personal_records import record_messages\nn = int(sys.argv[1])\n"
                             "for i in range(25):\n    record_messages([{'role': 'user', 'content': f'user{n}x{i}@example.invalid'}])")
    rows = json.loads((tmp_path / "host-integrations/personal-records.json").read_text())["records"]
    assert (len({r["value"] for r in rows}), errors) == (150, [""] * 6)


def test_handoffs_from_parallel_sessions_all_survive(tmp_path):
    errors = _race(tmp_path, "from lib.handoff import save_handoff\nn = sys.argv[1]\n"
                             "for i in range(5):\n    save_handoff(f's{n}-{i}', 'p', [{'role': 'user', 'content': '继续做'}])")
    rows = json.loads((tmp_path / "handoff.json").read_text())["records"]
    assert (len(rows), errors) == (min(30, handoff.MAX_RECORDS), [""] * 6)


def test_damaged_personal_records_are_not_overwritten(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("EVOLVING_PROFILE_PERSONAL_RECORDS_PATH", raising=False)
    path = tmp_path / "host-integrations/personal-records.json"
    message = [{"role": "user", "content": "a@example.invalid"}]
    assert personal_records.record_messages(message)["created"] == 1
    assert personal_records.record_messages(message)["created"] == 0
    assert path.stat().st_mode & 0o777 == 0o600
    damaged = path.read_text()[:-20]
    path.write_text(damaged)
    with pytest.raises(state_json.StateUnreadable):
        personal_records.record_messages([{"role": "user", "content": "b@example.invalid"}])
    assert path.read_text() == damaged
    personal_records.search("a@example.invalid")  # still answers, from an empty view
