"""Check that each hook-based host is still wired to EP and its sessions are captured.

Codex only runs a hook from ``hooks.json`` when ``config.toml`` records it as trusted
(``[hooks.state."<hooks.json>:<event>:<group>:<hook>"]``). A tool that rewrites
``config.toml`` (a provider switcher, an app update) can drop those entries together with
``[mcp_servers.evolving_profile_controller]``. Nothing fails loudly: the hooks stop running,
no session reaches the retention queue and the MCP tools disappear. This job reports it.

Findings (status ``attention`` when any is present, else ``ok``; ``skipped`` without Codex):

``untrusted_hooks``    EP hook entries in hooks.json without a trust record in config.toml
``mcp_missing``        config.toml declares no ``evolving_profile_controller`` MCP server
``uncaptured_sessions`` settled rollouts whose session id never reached the retention queue
                       (diagnostic / excluded cwds are ignored). ``--window-hours`` limits only where new ones
                       are looked for: a session once found stays in the record, and the status stays
                       ``attention``, until its text is in the Bank or there is nothing to retain. With ``--backfill``
                       also sessions whose later part is missing: the person spoke after the last stored document.
``queue_unreadable``   the retention queue exists but cannot be read, so sessions were not compared

Writes its report (``<state>/state/host-capture-check.json``) and the record of missed sessions
(``host-capture-missing.json`` beside it). With ``--backfill`` or ``EP_CODEX_CAPTURE_BACKFILL=1`` it also retains the
missed sessions from the event ledger (``v6.codex_capture_backfill``); ``--dry-run`` shows that plan and writes nothing.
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
    except (OSError, ValueError, AttributeError):
        return None


def _captured_session_ids(queue_path: Path) -> set[str] | None:
    """Session ids the hook has queued; None when the queue is there but unreadable."""
    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    ids = {key.rsplit("::", 1)[-1] for key in (data.get("sessions") or {})}
    ids |= {str(item.get("session_id")) for item in data.get("items") or [] if item.get("session_id")}
    return ids


def _waiting_session_ids(queue_path: Path) -> set[str]:
    """Sessions with text still in the queue: late, not lost."""
    try:
        data = json.loads(queue_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(item.get("session_id") or "").split(":", 1)[0] for item in data.get("items") or []}


def untrusted_hooks(codex_home: Path | None = None) -> list[str]:
    """EP's Codex hooks that the user has not approved yet; empty when Codex is not connected."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        keys = _ep_hook_keys(home / "hooks.json")
        trusted = ((_load_toml(home / "config.toml").get("hooks") or {}).get("state") or {}).keys()
    except (OSError, ValueError):
        return []
    return [key for key in keys if key not in trusted]


def _record_path(state_root: Path) -> Path:
    return state_root / "state" / "host-capture-missing.json"


def load_records(state_root: Path) -> dict[str, dict[str, Any]]:
    """{session id: record}. A damaged file raises: starting over would forget the missed sessions."""
    try:
        return json.loads(_record_path(state_root).read_text(encoding="utf-8"))["sessions"]
    except FileNotFoundError:
        return {}


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_records(state_root: Path, records: dict[str, dict[str, Any]]) -> None:
    _write_json(_record_path(state_root), {"version": 1, "sessions": records})


def _codex_config(state_root: Path) -> dict[str, Any]:
    try:
        return json.loads((state_root / "codex.json").read_text(encoding="utf-8"))
    except FileNotFoundError:  # a damaged file raises: without its exclusions every excluded session would look missed
        return {}


def uncaptured_finding(records: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    from .codex_capture_backfill import OPEN

    rows = sorted(({"session_id": sid, "modified_at": rec["modified_at"], "status": rec["status"]}
                   for sid, rec in records.items() if rec["status"] in OPEN), key=lambda row: row["modified_at"])
    return {"count": len(rows), "oldest": rows[0], "newest": rows[-1]} if rows else None


def check_codex(codex_home: Path, state_root: Path, *, now: float | None = None, window_hours: float = 72.0,
                settle_seconds: float = 1800.0, records: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """``records`` (see ``load_records``) is updated in place; the caller stores it."""
    records = {} if records is None else records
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

    ep_config = _codex_config(state_root)
    ignored = {str(p) for p in (ep_config.get("diagnosticCwds") or []) + (ep_config.get("retainExcludedCwds") or [])}
    queue_path = Path(ep_config.get("retainQueuePath") or state_root / "codex/state/retention-queue.json")
    captured = _captured_session_ids(queue_path)
    sessions_root = Path(ep_config.get("sessionRoot") or codex_home / "sessions")
    lower = now - window_hours * 3600.0

    def is_ignored(cwd: str | None) -> bool:
        return bool(cwd) and any(cwd == p or cwd.startswith(p.rstrip("/") + "/") for p in ignored)

    if captured is None:
        findings["queue_unreadable"] = queue_path.name
    else:
        for sid, rec in records.items():
            if sid in captured and not rec.get("tail_after"):  # the queue knows a cut-off session by its first part
                rec["status"] = "captured"
            elif is_ignored(rec.get("cwd")):
                rec["status"] = "excluded"
        for rollout in sessions_root.rglob("rollout-*.jsonl") if sessions_root.exists() else ():
            try:
                mtime = rollout.stat().st_mtime
            except OSError:
                continue
            if mtime < lower or now - mtime < settle_seconds:
                continue
            sid = _session_id(rollout)
            if not sid or sid in captured:
                continue
            known = records.get(sid)
            if known and round(mtime) <= known["modified_at"]:
                continue
            cwd = _rollout_cwd(rollout)
            if is_ignored(cwd):
                continue
            # new, or continued after its record was closed and still not captured by the hook
            records[sid] = {**(known or {"first_seen": round(now)}), "status": "missing", "modified_at": round(mtime), "cwd": cwd}
    missing = uncaptured_finding(records)
    if missing:
        findings["uncaptured_sessions"] = missing
    return {"host": "codex", "status": "attention" if findings else "ok", "findings": findings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state-root", default=os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or str(Path.home() / ".evolving-profile"))
    parser.add_argument("--codex-home", default=os.environ.get("CODEX_HOME") or str(Path.home() / ".codex"))
    parser.add_argument("--window-hours", type=float, default=72.0)
    parser.add_argument("--backfill", action="store_true", default=os.environ.get("EP_CODEX_CAPTURE_BACKFILL", "").strip().lower() in ("1", "true", "on", "yes"),
                        help="retain missed Codex sessions from the event ledger (default: EP_CODEX_CAPTURE_BACKFILL, off)")
    parser.add_argument("--dry-run", action="store_true", help="write nothing; with --backfill show what would be submitted")
    parser.add_argument("--bank", default=os.environ.get("EVOLVING_PROFILE_BANK_ID", ""))
    parser.add_argument("--api-base", default=os.environ.get("EP_API_BASE", "http://127.0.0.1:12088"))
    parser.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_ADMIN_DSN") or os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    args = parser.parse_args(argv)
    state_root = Path(args.state_root).expanduser()
    codex_home = Path(args.codex_home).expanduser()
    try:
        records, record_error = load_records(state_root), None
    except Exception as exc:
        records, record_error = {}, type(exc).__name__
    codex = check_codex(codex_home, state_root, window_hours=args.window_hours, records=records)

    def save() -> None:
        if not args.dry_run and record_error is None:
            save_records(state_root, records)

    if record_error:
        codex["status"] = "attention"
        codex.setdefault("findings", {})["record_unreadable"] = record_error
    elif codex["status"] != "skipped":
        save()
        comparable = "queue_unreadable" not in codex["findings"]
        submitted = any(rec["status"] == "submitted" for rec in records.values())
        if comparable and (args.backfill or submitted):
            from . import codex_capture_backfill

            config = _codex_config(state_root)
            excluded = [str(p).rstrip("/") for p in (config.get("diagnosticCwds") or []) + (config.get("retainExcludedCwds") or [])]
            try:
                if not args.bank:
                    raise RuntimeError("bank_id_missing")
                codex["backfill"] = codex_capture_backfill.run(
                    records, config=config, state_root=state_root, bank=args.bank, api_base=args.api_base,
                    dsn=args.dsn, dry_run=args.dry_run, submit=args.backfill, save=save,
                    waiting=_waiting_session_ids(Path(config.get("retainQueuePath") or state_root / "codex/state/retention-queue.json")),
                    ignored=lambda cwd: any(str(cwd or "") == p or str(cwd or "").startswith(p + "/") for p in excluded))
            except Exception as exc:  # the check itself must still be reported
                codex["backfill"] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            save()
            codex["findings"].pop("uncaptured_sessions", None)
            still_open = uncaptured_finding(records)
            if still_open:
                codex["findings"]["uncaptured_sessions"] = still_open
            codex["status"] = "attention" if codex["findings"] else "ok"
    statuses = [codex["status"]]
    report = {
        "schema": SCHEMA,
        "status": "attention" if "attention" in statuses else ("ok" if "ok" in statuses else "skipped"),
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hosts": [codex],
    }
    if not args.dry_run:
        try:
            _write_json(state_root / "state" / "host-capture-check.json", report)
        except OSError:
            pass
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
