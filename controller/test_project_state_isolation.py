import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONTROLLER_DIR = Path(__file__).resolve().parent
if str(CONTROLLER_DIR) not in sys.path:
    sys.path.insert(0, str(CONTROLLER_DIR))

from controller import ProjectStateStore


def test_active_source_isolated_across_sessions(tmp_path):
    store = ProjectStateStore(tmp_path / "project-current-state.json")
    ctx_a = {
        "project_key": "0b5cfea641542d5e",
        "project_cwd": "/tmp/ws",
        "session_id": "sess-a",
        "source_authority": True,
        "source_label": "SCRIPT.md",
        "source_kind": "attachment",
        "source_fingerprint": "fp-script",
    }
    res_a = store.touch(ctx_a, "check SCRIPT.md")
    assert res_a["active_source"]["label"] == "SCRIPT.md"
    assert res_a["active_source"]["session_id"] == "sess-a"
    assert res_a["authority_mode"] == "source_first"

    # Same session within TTL keeps active_source
    res_a2 = store.summary({"project_key": "0b5cfea641542d5e", "session_id": "sess-a"})
    assert res_a2["active_source"]["label"] == "SCRIPT.md"

    # Different session must NOT inherit SCRIPT.md
    res_b_summary = store.summary({"project_key": "0b5cfea641542d5e", "session_id": "sess-b"})
    assert res_b_summary["active_source"] is None
    assert res_b_summary["authority_mode"] == "shared_memory_fallback"

    res_b_touch = store.touch({"project_key": "0b5cfea641542d5e", "session_id": "sess-b"}, "unrelated question")
    assert res_b_touch["active_source"] is None
    assert res_b_touch["authority_mode"] == "shared_memory_fallback"


def test_active_source_expires_after_ttl(tmp_path):
    store = ProjectStateStore(tmp_path / "project-current-state.json")
    store.touch(
        {
            "project_key": "proj-1",
            "session_id": "sess-1",
            "source_authority": True,
            "source_label": "old.md",
            "source_fingerprint": "fp-old",
        },
        "inspect old.md",
    )
    future = datetime.now(timezone.utc) + timedelta(seconds=ProjectStateStore.ACTIVE_SOURCE_TTL_SECONDS + 5)
    row = store.state["projects"]["proj-1"]
    expired_summary = ProjectStateStore._summary(row, current_session_id="sess-1", now_dt=future)
    assert expired_summary["active_source"] is None
    assert expired_summary["authority_mode"] == "shared_memory_fallback"


def test_correction_never_blocks_memories_and_old_blocklist_is_dropped(tmp_path):
    path = tmp_path / "project-current-state.json"
    path.write_text('{"schema": 1, "projects": {"p": {"project_key": "p", "rejected_memory_ids": ["m1", "m2"]}}}', encoding="utf-8")
    store = ProjectStateStore(path)
    assert "rejected_memory_ids" not in store.state["projects"]["p"]
    store.record_correction({"project_key": "p", "corrected_ids": ["m3"]})
    row = store.state["projects"]["p"]
    assert row["authority_mode"] == "current_user_correction" and "m3" not in str(row)
