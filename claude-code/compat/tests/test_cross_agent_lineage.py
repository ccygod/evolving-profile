from __future__ import annotations

import json

from cross_agent_lineage import build_lineage, lineage_path, pending_capture_path, write_lineage, write_pending_capture
import desktop_rollout


def test_lineage_preserves_agent_session_rollout_thread_and_artifact(tmp_path):
    value = build_lineage(
        origin_agent="claude-desktop",
        original_session_id="071f6a7b-ac02-4093-88bd-abce90f7fbb5",
        rollout_session_id="513bccbd-4630-4257-b058-f16f8cb246b8",
        codex_thread_id="01a18fbb-8213-73f1-95db-423965ceaa40",
        source_revision="rev-1",
        source_path="/tmp/audit.jsonl",
        project_hint="/private/var/empty",
        artifact_paths=["/tmp/report.docx"],
    )

    assert value["origin_agent"] == "claude-desktop"
    assert value["original_session_id"].startswith("071f6a7b")
    assert value["normalized_rollout_id"].startswith("513bccbd")
    assert value["codex_thread_id"].startswith("01a18fbb")
    assert value["project_identity"] is None


def test_write_lineage_is_atomic_and_idempotent(tmp_path):
    value = build_lineage("claude-desktop", "s1", "r1", None, "rev-1", "/tmp/audit", None, [])
    path = write_lineage(tmp_path, value)

    assert path == lineage_path(tmp_path, "r1")
    assert json.loads(path.read_text()) == value
    assert write_lineage(tmp_path, value) == path


def test_changed_source_revision_does_not_overwrite_prior_lineage(tmp_path):
    first = build_lineage("claude-desktop", "s1", "r1", None, "rev-1", "/tmp/audit", None, [])
    second = build_lineage("claude-desktop", "s1", "r1", None, "rev-2", "/tmp/audit", None, [])
    first_path = write_lineage(tmp_path, first)
    second_path = write_lineage(tmp_path, second)
    assert first_path != second_path
    assert json.loads(first_path.read_text())["source_revision"] == "rev-1"
    assert json.loads(second_path.read_text())["source_revision"] == "rev-2"


def test_pending_capture_marker_is_durable(tmp_path):
    value = build_lineage("claude-desktop", "s1", "r1", None, "rev-1", "/tmp/audit", None, [])
    path = write_pending_capture(tmp_path, value)
    assert path == pending_capture_path(tmp_path, "r1")
    assert json.loads(path.read_text())["capture_status"] == "pending_capture"


def test_desktop_session_id_is_recovered_from_real_claude_path():
    path = "/Users/example/Library/Application Support/Claude-3p/local-agent-mode-sessions/071f6a7b-ac02-4093-88bd-abce90f7fbb5/00000000/audit.jsonl"
    assert desktop_rollout._original_session_id(path, "rollout") == "071f6a7b-ac02-4093-88bd-abce90f7fbb5"
