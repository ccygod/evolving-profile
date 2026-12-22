"""Answers labelled as live authority must come from files that exist, or not be given at all."""
import json

import pytest

from lib import governance

QUERIES = {"backup": "EP 当前备份保留多少套、怎么加密", "limits": "当前 coding plan 并发上限是多少"}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(governance, "BACKUP_SCRIPT_PATH", tmp_path / "backup.zsh")
    monkeypatch.setattr(governance, "BACKUP_SETTINGS_PATH", tmp_path / "backup-settings.json")
    monkeypatch.setattr(governance, "API_PROFILE_ENV_PATH", tmp_path / "api.env")
    monkeypatch.setattr(governance, "_load_coding_plan_runtime",
                        lambda: {"max_concurrency": None, "active": None, "queued": None, "rate_limits": None})
    return tmp_path


def rows(kind):
    return [row for row in governance.apply_recall_governance(QUERIES[kind], [], {})
            if row["metadata"]["source"] in {"backup-runtime-authority", "coding-plan-runtime-authority"}]


def test_unreadable_sources_yield_no_authority(home):
    assert rows("backup") == [] and rows("limits") == []


def test_authority_reports_the_enforced_values(home):
    (home / "backup.zsh").write_text('KEYCHAIN_SERVICE="svc-v1"\nopenssl enc -pbkdf2 -iter 600000\n')
    (home / "backup-settings.json").write_text(json.dumps(
        {"local": {"retention_days": 14, "max_sets": 3}, "cloud": {"enabled": True, "retention_sets": 1}}))
    (home / "api.env").write_text("EVOLVING_PROFILE_API_RETAIN_LLM_MAX_CONCURRENT=4\n")
    backup, limits = rows("backup")[0]["text"], rows("limits")[0]["text"]
    assert "最多 3 套" in backup and "保留 1 套" in backup and "600000" in backup and "svc-v1" in backup
    assert "retain 4" in limits


def test_paths_point_at_files_this_repository_installs():
    # The previous constants kept the pre-rename names and silently read nothing for months.
    root = governance.Path(__file__).resolve().parents[1]
    assert (root / "scripts" / governance.BACKUP_SCRIPT_PATH.name).is_file()
    script = (root / "scripts" / governance.BACKUP_SCRIPT_PATH.name).read_text(encoding="utf-8")
    assert governance.BACKUP_SETTINGS_PATH.name in script
