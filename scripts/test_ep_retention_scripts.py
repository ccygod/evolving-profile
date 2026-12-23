"""The nightly maintenance scripts taken into the repository: what they must never do silently."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_retention_acts_only_on_old_unprotected_entries_and_reports_what_it_could_not_measure(tmp_path, monkeypatch):
    ret = load("ep-retention")
    monkeypatch.setattr(ret, "EP", tmp_path)
    monkeypatch.setattr(ret, "EPR", os.path.realpath(tmp_path))
    monkeypatch.setattr(ret, "open_by_process", lambda paths: set())
    old = time.time() - 40 * 86400
    for name in ("cache/old.json", "cache/new.json", "cache/kept.json"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}")
        if "new" not in name:
            os.utime(path, (old, old))
    entry = {"id": "cache", "path": "cache/*.json", "unit": "file", "action": "delete", "ttl_days": 30}
    cfg = {"protected_prefixes": ["cache/kept.json"]}
    assert ret.run_entry(entry, tmp_path, cfg, True, time.time())["acted"] == 1 and (tmp_path / "cache/old.json").exists()
    assert ret.run_entry(entry, tmp_path, cfg, False, time.time())["acted"] == 1
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == ["kept.json", "new.json"]

    watch = {"id": "w", "path": "cache/**", "action": "alert_only", "max_bytes": 1}
    assert ret.run_entry(watch, tmp_path, cfg, False, time.time())["status"] == "over_budget"

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired("du", 300)

    monkeypatch.setattr(ret.subprocess, "run", slow)
    assert ret.run_entry(watch, tmp_path, cfg, False, time.time())["status"] == "size_unknown"


def test_audit_rotation_keeps_recent_rows_and_archives_all(tmp_path, monkeypatch):
    rot = load("ep-rotate-audit")
    monkeypatch.setattr(rot, "AUDIT", tmp_path)
    monkeypatch.setattr(rot, "DEFAULT_POLICY", (10, None, 35))
    monkeypatch.setattr(rot.time, "sleep", lambda seconds: None)
    stamp = lambda days: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
    rows = [json.dumps({"at": stamp(90), "n": 1}), "not json", "[1]", json.dumps({"at": stamp(1), "n": 2})]
    (tmp_path / "x.jsonl").write_text("\n".join(rows) + "\n")
    report = rot.run()
    assert report["errors"] == [] and (tmp_path / "x.jsonl").read_text() == rows[-1] + "\n"
    archived = rot.gzip.open(report["rotated"][0]["archive"], "rt").read()
    assert archived == "\n".join(rows) + "\n"


def test_events_retention_entry_runs_the_v6_module_from_the_installed_layout(tmp_path):
    shutil.copy2(HERE / "ep-events-retention.py", tmp_path / "x.py")
    (tmp_path / "bin").mkdir()
    entry = shutil.move(tmp_path / "x.py", tmp_path / "bin/ep-events-retention.py")
    run = lambda: subprocess.run([sys.executable, str(entry), "--dry-run"], capture_output=True, text=True)
    missing = run()
    assert missing.returncode and "not installed" in missing.stderr
    package = tmp_path / "runtime/v6"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "events_retention.py").write_text(
        "import sys\nif __name__ == '__main__':\n    print(sys.argv[1:], __file__)\n")
    done = run()
    assert done.returncode == 0 and "['--dry-run']" in done.stdout and "runtime/v6" in done.stdout
