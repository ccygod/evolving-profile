"""Immutable lineage records for cross-agent source capture."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _project_identity(project_hint: str | None) -> str | None:
    value = str(project_hint or "").strip()
    if not value or value in {"/private/var/empty", "/var/empty"}:
        return None
    return value


def build_lineage(
    origin_agent: str,
    original_session_id: str,
    rollout_session_id: str,
    codex_thread_id: str | None,
    source_revision: str,
    source_path: str,
    project_hint: str | None,
    artifact_paths: list[str],
) -> dict[str, Any]:
    return {
        "schema": "evolving-profile.cross-agent-lineage.v1",
        "origin_agent": str(origin_agent or "unknown"),
        "original_session_id": str(original_session_id),
        "normalized_rollout_id": str(rollout_session_id),
        "codex_thread_id": str(codex_thread_id) if codex_thread_id else None,
        "source_revision": str(source_revision),
        "source_path": str(source_path),
        "project_identity": _project_identity(project_hint),
        "project_hint": str(project_hint) if project_hint else None,
        "artifact_paths": [str(path) for path in artifact_paths],
        "capture_status": "pending_capture",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def lineage_path(root: str | Path, rollout_session_id: str) -> Path:
    safe = "".join(ch for ch in str(rollout_session_id) if ch.isalnum() or ch in "-_")
    return Path(root) / "lineage" / f"{safe}.json"


def pending_capture_path(root: str | Path, rollout_session_id: str) -> Path:
    safe = "".join(ch for ch in str(rollout_session_id) if ch.isalnum() or ch in "-_")
    return Path(root) / "pending-capture" / f"{safe}.json"


def write_lineage(root: str | Path, value: dict[str, Any]) -> Path:
    path = lineage_path(root, value["normalized_rollout_id"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing.get("source_revision") == value.get("source_revision"):
            return path
        # Keep the previously published lineage immutable. A new source revision
        # gets a separate evidence record instead of replacing history.
        path = path.with_name(f"{path.stem}-{str(value.get('source_revision'))[:16]}.json")
    fd, tmp_name = tempfile.mkstemp(prefix=".lineage-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path


def write_pending_capture(root: str | Path, value: dict[str, Any]) -> Path:
    path = pending_capture_path(root, value["normalized_rollout_id"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".capture-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema": "evolving-profile.pending-capture.v1", **value}, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path
