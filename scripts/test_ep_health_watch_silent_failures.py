"""Failures that used to leave no trace: a backup without its rebuild kit, a state file nobody can read."""
import importlib.util
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)


def test_missing_rebuild_kit(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "EP", tmp_path)
    daily = tmp_path / "backups/managed/daily"
    daily.mkdir(parents=True)
    (tmp_path / "bin").mkdir()
    done = daily / "evolving-profile-complete-20260101-010101.ok"
    done.write_text("")
    assert hw.rebuild_kit_missing() is None                       # no builder installed
    builder = tmp_path / "bin/ep-rebuild-kit.py"
    builder.write_text("")
    os.utime(done, (time.time() - 3600,) * 2)
    assert hw.rebuild_kit_missing() is None                       # that set is older than the builder
    os.utime(builder, (time.time() - 7200,) * 2)
    assert hw.rebuild_kit_missing() == "20260101-010101"
    (daily / "evolving-profile-config-20260101-010101.rebuild-kit.enc").write_text("x")
    assert hw.rebuild_kit_missing() is None


def test_unreadable_state(tmp_path, monkeypatch):
    monkeypatch.setattr(hw, "EP", tmp_path)
    monkeypatch.setattr(hw, "AUDIT", tmp_path / "audit")
    assert hw.unreadable_state() == []
    (tmp_path / "audit").mkdir()
    bad, fixed = tmp_path / "bad.json", tmp_path / "fixed.json"
    bad.write_text("{")
    fixed.write_text("{}")
    now = datetime.now(timezone.utc).isoformat()
    rows = [{"at": now, "file": str(f)} for f in (bad, fixed, tmp_path.parent / "elsewhere.json")]
    rows.append({"at": "2020-01-01T00:00:00+00:00", "file": str(bad)})
    (tmp_path / "audit/state-read-errors.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert hw.unreadable_state() == ["bad.json"]
