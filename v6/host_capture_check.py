"""Read-only check that each hook-based host is still wired to EP and its sessions are captured.

Codex only runs a hook from ``hooks.json`` when ``config.toml`` records it as trusted
(``[hooks.state."<hooks.json>:<event>:<group>:<hook>"]``). A tool that rewrites
``config.toml`` (a provider switcher, an app update) can drop those entries together with
``[mcp_servers.evolving_profile_controller]``. Nothing fails loudly: the hooks stop running,
no session reaches the retention queue and the MCP tools disappear. This job reports it.

Findings (status ``attention`` when any is present, else ``ok``; ``skipped`` without Codex):

``untrusted_hooks``    EP hook entries in hooks.json without a trust record in config.toml
``mcp_missing``        config.toml declares no ``evolving_profile_controller`` MCP server
``uncaptured_sessions`` settled rollouts of the last ``--window-hours`` whose session id never
                       reached the retention queue (diagnostic / excluded cwds are ignored)

Writes nothing except its own report (``<state>/state/host-capture-check.json``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any

SCHEMA = "evolving-profile.host-capture-check.v1"
EP_MCP_SERVER = "evolving_profile_controller"


def _snake(event: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def _load_toml(path: Path) -> dict[str, Any]:
    import tomllib

    with path.open("rb") as handle:
        return tomllib.load(handle)


def _ep_hook_keys(hooks_path: Path) -> list[str]:
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    keys: list[str] = []
    for event, groups in (data.get("hooks") or {}).items():
        for gi, group in enumerate(groups or []):
            for hi, hook in enumerate((group or {}).get("hooks") or []):
                if "host-adapter" in str((hook or {}).get("command") or ""):
                    keys.append(f"{hooks_path}:{_snake(event)}:{gi}:{hi}")
    return keys


def _session_id(rollout: Path) -> str | None:
    match = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", rollout.name)
    return match.group(1) if match else None


def _rollout_cwd(rollout: Path) -> str | None:
    try:
        with rollout.open("r", encoding="utf-8", errors="replace") as handle:
            first = json.loads(handle.readline() or "{}")
        return (first.get("payload") or {}).get("cwd")
    except Exception:
        return None


def _captured_session_ids(queue_path: Path) -> set[str]:
    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    ids = {key.rsplit("::", 1)[-1] for key in (data.get("sessions") or {})}
    ids |= {str(item.get("session_id")) for item in data.get("items") or [] if item.get("session_id")}
    return ids


def check_codex(codex_home: Path, state_root: Path, *, now: float | None = None, window_hours: float = 72.0,
                settle_seconds: float = 1800.0) -> dict[str, Any]:
    now = time.time() if now is None else now
    hooks_path = codex_home / "hooks.json"
    config_path = codex_home / "config.toml"
    if not hooks_path.exists() or not config_path.exists():
        return {"host": "codex", "status": "skipped", "reason": "codex_not_configured"}
    findings: dict[str, Any] = {}
    try:
        config = _load_toml(config_path)
    except Exception as exc:
        return {"host": "codex", "status": "attention", "findings": {"config_unreadable": type(exc).__name__}}
    trusted = set(((config.get("hooks") or {}).get("state") or {}).keys())
    try:
        expected = _ep_hook_keys(hooks_path)
    except Exception as exc:
        return {"host": "codex", "status": "attention", "findings": {"hooks_unreadable": type(exc).__name__}}
    untrusted = [key.rsplit(":", 3)[-3] for key in expected if key not in trusted]
    if untrusted:
        findings["untrusted_hooks"] = sorted(set(untrusted))
    if expected and EP_MCP_SERVER not in (config.get("mcp_servers") or {}):
        findings["mcp_missing"] = EP_MCP_SERVER

    ep_config: dict[str, Any] = {}
    try:
        ep_config = json.loads((state_root / "codex.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    ignored = {str(p) for p in (ep_config.get("diagnosticCwds") or []) + (ep_config.get("retainExcludedCwds") or [])}
    queue_path = Path(ep_config.get("retainQueuePath") or state_root / "codex/state/retention-queue.json")
    captured = _captured_session_ids(queue_path)
    sessions_root = Path(ep_config.get("sessionRoot") or codex_home / "sessions")
    lower = now - window_hours * 3600.0
    missing: list[dict[str, Any]] = []
    if sessions_root.exists():
        for rollout in sessions_root.rglob("rollout-*.jsonl"):
            try:
                mtime = rollout.stat().st_mtime
            except OSError:
                continue
            if mtime < lower or now - mtime < settle_seconds:
                continue
            sid = _session_id(rollout)
            if not sid or sid in captured:
                continue
            cwd = _rollout_cwd(rollout)
            if cwd and any(cwd == p or cwd.startswith(p.rstrip("/") + "/") for p in ignored):
                continue
            missing.append({"session_id": sid, "modified_at": round(mtime)})
    if missing:
        missing.sort(key=lambda row: row["modified_at"])
        findings["uncaptured_sessions"] = {"count": len(missing), "oldest": missing[0], "newest": missing[-1]}
    return {"host": "codex", "status": "attention" if findings else "ok", "findings": findings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-root", default=os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile"))
    parser.add_argument("--codex-home", default=os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    parser.add_argument("--window-hours", type=float, default=72.0)
    args = parser.parse_args(argv)
    state_root = Path(args.state_root).expanduser()
    codex = check_codex(Path(args.codex_home).expanduser(), state_root, window_hours=args.window_hours)
    statuses = [codex["status"]]
    report = {
        "schema": SCHEMA,
        "status": "attention" if "attention" in statuses else ("ok" if "ok" in statuses else "skipped"),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hosts": [codex],
    }
    out = state_root / "state" / "host-capture-check.json"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, out)
    except OSError:
        pass
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
