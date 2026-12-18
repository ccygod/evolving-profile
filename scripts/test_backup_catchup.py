"""The `catchup` mode of the backup script: skip (without a receipt) when a recent complete set exists."""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "evolving-profile-backup.zsh"
pytestmark = pytest.mark.skipif(not (shutil.which("zsh") and shutil.which("jq")), reason="needs zsh and jq")


def _state(tmp_path, marker_age_minutes):
    (tmp_path / "profiles").mkdir()
    (tmp_path / "logs").mkdir()
    daily = tmp_path / "backups/managed/daily"
    daily.mkdir(parents=True)
    (tmp_path / "profiles/evolving-profile-api.env").write_text("EVOLVING_PROFILE_API_DATABASE_URL=postgresql://unused\n")
    if marker_age_minutes is not None:
        marker = daily / "evolving-profile-complete-20260101-000000.ok"
        marker.write_text("backup_set_complete 20260101-000000\n")
        old = time.time() - marker_age_minutes * 60
        os.utime(marker, (old, old))
    return tmp_path


def _run(state, *args):
    # A stub `security` first on PATH: the real login keychain must never be touched by a test.
    stub = state / "stubbin"
    stub.mkdir(exist_ok=True)
    (stub / "security").write_text("#!/bin/sh\nexit 9\n")
    (stub / "security").chmod(0o755)
    env = {**os.environ, "EVOLVING_PROFILE_STATE_ROOT": str(state), "EVOLVING_PROFILE_PG_BIN": str(stub)}
    return subprocess.run(["zsh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)


def test_catchup_skips_when_a_complete_set_is_recent_and_writes_no_receipt(tmp_path):
    state = _state(tmp_path, marker_age_minutes=60)
    done = _run(state, "catchup")
    assert done.returncode == 0
    assert json.loads(done.stdout)["status"] == "not_due"
    assert not (state / "logs/backup-run-receipts.jsonl").exists()


def test_catchup_proceeds_when_the_last_complete_set_is_old(tmp_path):
    state = _state(tmp_path, marker_age_minutes=24 * 60)
    done = _run(state, "catchup")
    assert "not_due" not in done.stdout  # it went on to the real backup (which fails here at the stubbed keychain), and left a receipt
    receipts = (state / "logs/backup-run-receipts.jsonl").read_text().splitlines()
    assert json.loads(receipts[-1])["status"] == "failed"


def test_unknown_mode_is_still_rejected(tmp_path):
    assert _run(_state(tmp_path, None), "nonsense").returncode == 2
