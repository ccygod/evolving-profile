import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load("backup_second_disk", "backup-second-disk.py")


def local_set(root, stamp, body=b"dump", complete=True):
    daily = root / "backups/managed/daily"
    daily.mkdir(parents=True, exist_ok=True)
    name = f"evolving-profile-db-{stamp}.dump"
    (daily / name).write_bytes(body)
    (daily / f"SHA256SUMS-{stamp}").write_text(f"{hashlib.sha256(body).hexdigest()}  {name}\n")
    if complete:
        (daily / f"evolving-profile-complete-{stamp}.ok").write_text("ok")


def chunk(root, name, body=b"c"):
    p = root / "backups/managed/cas/objects" / name[:2] / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(body)
    (root / "backups/managed/cas/store.json").write_text("{}")


@pytest.fixture
def disks(tmp_path, monkeypatch):
    root, disk = tmp_path / "state", tmp_path / "disk"
    root.mkdir(), disk.mkdir()
    real = m.os.stat

    class Other:
        st_dev = -1

    monkeypatch.setattr(m.os, "stat", lambda p, *a, **k: Other() if Path(p) == disk else real(p, *a, **k))
    return root, disk


def test_copies_complete_sets_once_and_keeps_the_newest(disks):
    root, disk = disks
    for day in (1, 2, 3):
        local_set(root, f"2026010{day}-030000")
    local_set(root, "20260104-030000", complete=False)
    chunk(root, "ab01")
    out = m.run(root, disk, "EP", 2)
    assert out["copied"] == out["sets"] == ["20260102-030000", "20260103-030000"] and out["new_objects"] == 1
    assert (disk / "EP/cas/objects/ab/ab01").read_bytes() == b"c" and (disk / "EP/cas/store.json").is_file()
    local_set(root, "20260105-030000")
    (disk / "EP/daily/my-notes.txt").write_text("not ours")
    out = m.run(root, disk, "EP", 2)
    assert out["copied"] == ["20260105-030000"] and out["removed"] == ["20260102-030000"] and out["new_objects"] == 0
    assert (disk / "EP/daily/my-notes.txt").exists()
    assert not list((disk / "EP").rglob("*20260102*")) and not list((disk / "EP").rglob("*.tmp"))
    assert len(m.complete_sets(root / "backups/managed/daily")) == 4   # the local sets are never touched


def test_a_damaged_local_file_or_copy_is_not_reported_as_a_backup(disks, monkeypatch):
    root, disk = disks
    local_set(root, "20260101-030000")
    (root / "backups/managed/daily/evolving-profile-db-20260101-030000.dump").write_bytes(b"rot!")
    with pytest.raises(ValueError, match="checksum"):
        m.run(root, disk, "EP", 2)
    assert m.complete_sets(disk / "EP/daily") == {}
    local_set(root, "20260101-030000")
    monkeypatch.setattr(m, "digest", lambda *a, **k: "0")
    with pytest.raises(OSError, match="read-back"):
        m.run(root, disk, "EP", 2)
    assert m.complete_sets(disk / "EP/daily") == {}


def test_refuses_the_same_disk_and_paths_outside_the_volume(tmp_path, disks):
    root, disk = disks
    local_set(root, "20260101-030000")
    with pytest.raises(ValueError, match="same disk"):
        m.run(root, tmp_path, "EP", 2)
    for bad in ("", "/x", "../x"):
        with pytest.raises(ValueError, match="relative"):
            m.run(root, disk, bad, 2)


def test_missing_disk_keeps_the_last_success_and_health_reports_it_when_old(tmp_path, monkeypatch, capsys):
    hw = load("hw_second_disk", "ep-health-watch.py")
    monkeypatch.setattr(hw, "EP", tmp_path)
    assert hw.second_disk_problem() is None                         # not configured
    (tmp_path / "config").mkdir(), (tmp_path / "control-plane").mkdir()
    (tmp_path / "config/backup-second-disk.json").write_text(json.dumps({"enabled": True, "volume_uuid": "U"}))
    assert "never run" in hw.second_disk_problem()
    receipt = tmp_path / "control-plane/backup-second-disk.json"
    receipt.write_text(json.dumps({"last_success_at": 1000.0, "latest": "s"}))

    def gone(uuid):
        raise m.Missing("not mounted")

    monkeypatch.setattr(m, "volume_mount", gone)
    monkeypatch.setattr(m.sys, "argv", ["x", "--state-root", str(tmp_path)])
    assert m.main() == 3
    row = json.loads(receipt.read_text())
    assert row["status"] == "disk_not_connected" and row["last_success_at"] == 1000.0 and row["latest"] == "s"
    assert hw.second_disk_problem(now=1000 + 86400) is None
    assert "disk_not_connected" in hw.second_disk_problem(now=1000 + 5 * 86400)
