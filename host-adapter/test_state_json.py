"""损坏的状态文件不许被空底子覆盖；读的一方看不到半份。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import knowledge_plane as kp  # noqa: E402
from lib import mechanism_retire as MR  # noqa: E402
from lib import state_json  # noqa: E402

BROKEN = '{"inbox/old.md": {"held": true}, "x": '


@pytest.fixture(autouse=True)
def _root(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    monkeypatch.setattr(kp, "KP_ROOT", tmp_path)
    monkeypatch.setattr(kp, "REVIEW_STATE_PATH", tmp_path / "review-state.json")
    monkeypatch.setattr(kp, "AUDIT_PATH", tmp_path / "audit.jsonl")


def test_broken_hold_list_is_not_overwritten(tmp_path):
    path = tmp_path / "review-state.json"
    path.write_text(BROKEN, encoding="utf-8")
    with pytest.raises(ValueError, match="state_unreadable"):
        kp.review_defer("inbox/a.md")
    assert path.read_text(encoding="utf-8") == BROKEN
    assert (tmp_path / "review-state.json.unreadable").exists()
    row = json.loads((tmp_path / "audit" / "state-read-errors.jsonl").read_text().splitlines()[-1])
    assert row["action"] == "write_refused"


def test_broken_retire_list_is_kept():
    path = MR.state_dir() / "retired.json"
    path.parent.mkdir(parents=True)
    path.write_text(BROKEN, encoding="utf-8")
    assert MR.load() == {}
    with pytest.raises(ValueError, match="state_unreadable"):
        MR.restore("x", reason="t")
    assert path.read_text(encoding="utf-8") == BROKEN


def test_missing_file_starts_empty(tmp_path):
    assert kp.review_defer("inbox/a.md")["ok"] and kp.review_defer("inbox/b.md")["ok"]
    assert set(json.loads((tmp_path / "review-state.json").read_text())) == {"inbox/a.md", "inbox/b.md"}


def test_failed_write_leaves_the_old_file(tmp_path):
    path = tmp_path / "s.json"
    state_json.write(path, {"a": 1})
    with pytest.raises(TypeError):
        state_json.write(path, {"a": object()})
    assert json.loads(path.read_text()) == {"a": 1} and not list(tmp_path.glob(".s.json*"))
