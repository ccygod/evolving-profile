"""Ledger -> Bank bridge for hosts that have no native retain hook.

Some hosts (Antigravity, Doubao) are captured into ``ep_events.events`` by the
event adapters, so the work ledger and scenario summaries see them, but nothing
ever retains their dialogue into the Bank.  ``user_recall`` / ``user_research``
therefore cannot find that work.  This bridge closes the gap generically: it
reads already-normalised user/assistant messages from the event ledger and
submits them to the Bank retain endpoint in bounded batches.

Guarantees
- Per-session watermark (``seq``), committed only after the API accepts a batch.
- Deterministic ``document_id`` / ``operation_id``: a retried batch is a no-op.
- Sessions are retained only after they have been idle ``--min-idle-min``.
- Sessions that were already retained manually (existing ``<host>-<sid8>-*``
  documents) are bootstrapped past the manually covered range to avoid
  duplicate memories.
- Read-only on the ledger; the only write is the retain API call + state file.
- WorkBuddy had its own bridge (documents ``workbuddy-batch-*``, watermarks in file bytes). It is read here only
  after ``v6.ledger_bridge_migrate_workbuddy`` has turned those watermarks into ledger positions; before that the
  host is skipped, because starting from zero would submit everything that bridge already stored.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


# Hosts with no native retain hook. Doubao (agent mode) joined 2026-12-10 with events/adapters/doubao.py.
DEFAULT_HOSTS = ("antigravity", "doubao")
MAX_MSG_CHARS = 4000
MAX_BATCH_CHARS = 12000
# Short assistant lines are progress chatter. Short user lines are decisions ("方案一，开工", "200万，写吧"):
# they are kept, and only a stretch with nothing longer than this in it is not worth a submission.
MIN_MSG_CHARS = 8
HOST_LABEL = {"antigravity": "Antigravity", "doubao": "豆包", "workbuddy": "WorkBuddy"}
# Hosts to add to DEFAULT_HOSTS without a code change (comma separated), e.g. ``workbuddy``.
EXTRA_HOSTS_ENV = "EP_LEDGER_BRIDGE_EXTRA_HOSTS"
# A host that an older bridge fed: {host: metadata.source of that bridge's documents}.
LEGACY_BRIDGE_SOURCE = {"workbuddy": "workbuddy-session-bridge"}
# Role attribution on retain. Without ``source_attribution_required`` the API does not record who said a fact
# (metadata.source_role), so assistant self-reports fell to ``unknown_legacy`` (ranked ABOVE assistant_unconfirmed)
# and could outrank or supersede what the user said. Set EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION=0 to go back.
ATTRIBUTION_REQUIRED = "role_quote_v1"
MAX_OPERATION_RETRIES = 5


def role_attribution_enabled() -> bool:
    return os.environ.get("EP_LEDGER_BRIDGE_ROLE_ATTRIBUTION", "1").strip().lower() not in ("0", "false", "off", "no")


def _load_origin():
    """host-adapter/lib/message_origin.py, which decides who said a message for every reader (loaded by path)."""
    import importlib.util

    root = Path(__file__).resolve().parents[1]      # the checkout, or <state root>/runtime
    path = root / "host-adapter" / "lib" / "message_origin.py"
    spec = importlib.util.spec_from_file_location("ep_message_origin", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_ORIGIN = _load_origin()


def _typed_by_agent(cur, session_id: str, rows: list[tuple], flagged: frozenset[int] = frozenset()) -> frozenset[int]:
    """The seqs of user rows that another agent's computer-use action typed into the app.

    ``flagged``: those the ledger already marks (events/agent_typed.py). The live look-up stays for sessions
    whose typing action reached the ledger after that ran."""
    messages = [(seq, at, text) for seq, role, at, text, _p in rows if role == "user" and seq not in flagged]
    heads = _ORIGIN.typed_heads(messages)
    if not heads:
        return flagged
    times = [at for seq, at, _text in messages if seq in heads]
    cur.execute(
        """SELECT occurred_at, tool->>'target' FROM ep_events.events
           WHERE event_type = 'tool_call' AND occurred_at BETWEEN %s AND %s AND session_id <> %s
             AND tool->>'name' ~* %s""",
        (min(times) - _ORIGIN.TYPED_BEFORE, max(times) + _ORIGIN.TYPED_AFTER, session_id, _ORIGIN.TYPING_TOOL_SQL),
    )
    return flagged | _ORIGIN.typed_by_agent(messages, cur.fetchall())


def build_content(src: dict[str, Any], batch: list[tuple], *, per_message_record: bool = True,
                  typed_by_agent: frozenset[int] = frozenset()) -> str:
    """The retain text of one batch: a source_record line, then one ``[role: ...]`` block per message.

    The block header carries the ledger seq and time (``[role: user; seq: 12; at: ...]``), which the API's
    source parser reads as the message's own source record, so every fact can be tied to one message and its role.
    A message another agent typed gets a record that marks its whole text as not the person's testimony."""
    if not per_message_record:
        return "\n\n".join([f"[source_record: {json.dumps(src, ensure_ascii=False)}]"]
                           + [f"[role: {role}]\n{text}\n[{role}:end]" for _seq, role, _at, text, _p in batch])
    body = []
    for seq, role, at, text, _p in batch:
        record = {} if body else dict(src)       # the batch record rides on the first message
        if seq in typed_by_agent:
            record.update(entered_by="another_agent", original_message_quoted_ranges=[[0, len(text)]])
        stamp = at.astimezone(timezone.utc).isoformat() if hasattr(at, "astimezone") else str(at)
        # The parser takes a source_record only when it sits right above a role header.
        lead = f"[source_record: {json.dumps(record, ensure_ascii=False)}]\n" if record else ""
        body.append(f"{lead}[role: {role}; seq: {seq}; at: {stamp}]\n{text}\n[{role}:end]")
    return "\n\n".join(body)


def configured_hosts() -> tuple[str, ...]:
    extra = [h.strip() for h in os.environ.get(EXTRA_HOSTS_ENV, "").split(",")]
    return DEFAULT_HOSTS + tuple(h for h in dict.fromkeys(extra) if h in HOST_LABEL and h not in DEFAULT_HOSTS)


@contextlib.contextmanager
def state_lock(path: Path):
    """Yield True while holding the state file's lock, False when another process holds it."""
    try:
        import fcntl
    except ImportError:  # Windows: one scheduler process, nothing to exclude
        yield True
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _connect(dsn: str | None):
    import psycopg2

    if dsn:
        return psycopg2.connect(dsn)
    return psycopg2.connect(
        port=int(os.environ.get("PGPORT", "15432")),
        dbname=os.environ.get("PGDATABASE", "evolving_profile"),
        user=os.environ.get("PGUSER", "evolving_profile_admin"),
    )


def _load_state(path: Path) -> dict[str, Any]:
    """No file means a first run. An unreadable one does not: raise, so the damaged file is kept and the
    job shows up as failed instead of quietly starting over."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "sessions": {}}
    if not isinstance(value, dict) or not isinstance(value.get("sessions"), dict):
        raise ValueError("ledger_bridge_state_unreadable")
    return value


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"…[truncated {len(text) - limit} chars]"


def _own_seq(cur, bank: str, host: str, session_id: str) -> int:
    """Return the last seq this bridge itself already stored, so a lost state file costs nothing."""
    cur.execute(
        "SELECT max(split_part(retain_params->'metadata'->>'seq_range', '-', 2)::bigint) FROM public.documents "
        "WHERE bank_id=%s AND id LIKE %s AND retain_params->'metadata'->>'session_ids'=%s "
        "AND retain_params->'metadata'->>'seq_range' ~ '^[0-9]+-[0-9]+$'",
        (bank, f"{host}-ledger-{session_id[:8]}-%", session_id),
    )
    own = cur.fetchone()[0]
    return -1 if own is None else int(own)


def _bootstrap_seq(cur, bank: str, host: str, session_id: str) -> int:
    """Return the last seq already covered by manual/legacy retains of this session."""
    legacy_source = LEGACY_BRIDGE_SOURCE.get(host)
    if legacy_source:  # a session the older bridge picked up after the watermarks were migrated
        cur.execute(
            "SELECT max(created_at) FROM public.documents WHERE bank_id=%s "
            "AND retain_params->'metadata'->>'source'=%s AND retain_params->'metadata'->>'session_ids'=%s",
            (bank, legacy_source, session_id),
        )
    else:
        cur.execute(
            "SELECT max(created_at) FROM public.documents WHERE bank_id=%s AND id LIKE %s",
            (bank, f"{host}-{session_id[:8]}-%"),
        )
    covered_until = cur.fetchone()[0]
    if covered_until is None:
        return -1
    cur.execute(
        "SELECT coalesce(max(seq), -1) FROM ep_events.events WHERE host=%s AND session_id=%s AND occurred_at <= %s",
        (host, session_id, covered_until),
    )
    return int(cur.fetchone()[0])


def said_at(at: datetime) -> str:
    """In the zone of the person, not of the machine: the day in it becomes the date of the memory."""
    try:
        zone = ZoneInfo((os.environ.get("EVOLVING_PROFILE_TZ") or "").strip() or "Asia/Shanghai")
    except Exception:
        zone = ZoneInfo("Asia/Shanghai")
    return at.astimezone(zone).isoformat()


def _batches(rows: list[tuple]) -> list[list[tuple]]:
    out, cur, size = [], [], 0
    for row in rows:
        piece = len(row[3]) + 16
        if cur and size + piece > MAX_BATCH_CHARS:
            out.append(cur)
            cur, size = [], 0
        cur.append(row)
        size += piece
    if cur:
        out.append(cur)
    return out


def _post(api_base: str, bank: str, item: dict[str, Any], operation_id: str, timeout: int = 45) -> tuple[int, Any]:
    url = f"{api_base.rstrip('/')}/v1/default/banks/{bank}/memories"
    payload = {"async": True, "operation_id": operation_id, "items": [item]}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode("utf-8", "replace")[:300]}
    except Exception as e:  # network failure: keep watermark, retry next run
        return 0, {"error": f"{type(e).__name__}: {e}"}


def _get_status(api_base: str, bank: str, operation_id: str, timeout: int = 10) -> str | None:
    """The operation's status, or None when the answer says nothing about it."""
    url = f"{api_base.rstrip('/')}/v1/default/banks/{bank}/operations/{operation_id}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            status = json.loads(r.read() or b"{}").get("status")
    except Exception as exc:
        print(f"status of {operation_id} unknown: {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)
        return None
    return status if status in ("pending", "processing", "completed", "failed", "cancelled", "not_found") else None


def _retry(api_base: str, bank: str, operation_id: str, timeout: int = 10) -> bool:
    url = f"{api_base.rstrip('/')}/v1/default/banks/{bank}/operations/{operation_id}/retry"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=b"", method="POST"), timeout=timeout):
            return True
    except Exception as exc:
        print(f"retry of {operation_id} refused: {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)
        return False


def _settle_inflight(state: dict[str, Any], api_base: str, bank: str, summary: dict[str, Any]) -> None:
    """Follow accepted submissions to their end: acceptance is not storage.

    failed/cancelled is retried in place (the payload is on the server); not_found moves the watermark
    back so this run sends the messages again; an unclear answer waits for the next run."""
    for key, rec in state["sessions"].items():
        keep = []
        for sub in rec.get("inflight") or []:
            status = _get_status(api_base, bank, sub["op"])
            if status == "completed":
                continue
            if status == "not_found":
                rec["seq"] = min(int(rec["seq"]), int(sub["first"]) - 1)
                summary["resubmitting"] = summary.get("resubmitting", 0) + 1
                continue
            if status in ("failed", "cancelled"):
                if sub.get("retries", 0) >= MAX_OPERATION_RETRIES:
                    summary["failed"] += 1
                    summary.setdefault("errors", []).append(f"{key}: operation {sub['op']} {status} after retries")
                elif _retry(api_base, bank, sub["op"]):
                    sub["retries"] = sub.get("retries", 0) + 1
            keep.append(sub)
        if keep:
            rec["inflight"] = keep
        else:
            rec.pop("inflight", None)


def run(*, state_path: Path, dry_run: bool = False, **kwargs: Any) -> dict[str, Any]:
    if dry_run:
        return _run(state_path=state_path, dry_run=True, **kwargs)
    with state_lock(state_path) as held:
        if not held:
            return {"status": "ok", "skipped": "another_run_holds_the_state"}
        return _run(state_path=state_path, dry_run=False, **kwargs)


def _run(*, bank: str, hosts: tuple[str, ...], state_path: Path, api_base: str, dsn: str | None,
         min_idle_min: float = 15.0, dry_run: bool = False, max_batches: int = 200) -> dict[str, Any]:
    state = _load_state(state_path)
    unmigrated = [h for h in hosts if h in LEGACY_BRIDGE_SOURCE and h not in (state.get("migrations") or {})]
    hosts = tuple(h for h in hosts if h not in unmigrated)
    conn = _connect(dsn)
    summary: dict[str, Any] = {"status": "ok", "dry_run": dry_run, "hosts": list(hosts), "submitted": 0,
                               "sessions_processed": 0, "sessions_active_skipped": 0, "bootstrapped": 0,
                               "failed": 0, "messages": 0}
    if unmigrated:
        summary["hosts_waiting_for_migration"] = unmigrated
    if not dry_run:
        _settle_inflight(state, api_base, bank, summary)
        _save_state(state_path, state)
    try:
        conn.set_session(readonly=True, autocommit=True)
        cur = conn.cursor()
        cur.execute(
            """SELECT host, session_id, max(seq), max(occurred_at),
                      extract(epoch FROM now() - max(occurred_at)) / 60.0
               FROM ep_events.events
               WHERE host = ANY(%s) AND event_type IN ('user_message','assistant_message')
               GROUP BY host, session_id ORDER BY max(occurred_at)""",
            (list(hosts),),
        )
        sessions = cur.fetchall()
        for host, sid, max_seq, _last_at, idle_min in sessions:
            key = f"{host}:{sid}"
            rec = state["sessions"].get(key)
            if rec is None:
                seq0 = _own_seq(cur, bank, host, sid)
                if seq0 < 0:
                    seq0 = _bootstrap_seq(cur, bank, host, sid)
                rec = {"seq": seq0, "batches": 0}
                if seq0 >= 0:
                    summary["bootstrapped"] += 1
                if not dry_run:
                    state["sessions"][key] = rec
            if int(max_seq) <= int(rec["seq"]):
                continue
            if idle_min is not None and float(idle_min) < min_idle_min:
                summary["sessions_active_skipped"] += 1
                continue
            cur.execute(
                """SELECT seq, role, occurred_at, body, project_path, tool
                   FROM ep_events.events
                   WHERE host=%s AND session_id=%s AND seq > %s
                     AND event_type IN ('user_message','assistant_message')
                     AND NOT coalesce(is_sidechain, false)
                     AND (NOT coalesce(is_automated, false) OR tool->>'entered_by' = 'another_agent')
                     AND coalesce(body,'') <> ''
                   ORDER BY seq""",
                (host, sid, int(rec["seq"])),
            )
            fetched = cur.fetchall()
            flagged = frozenset(s for s, _r, _t, _b, _p, tool in fetched if _ORIGIN.entered_by_agent(tool))
            rows = [(s, r, t, _truncate(b.strip(), MAX_MSG_CHARS), p) for s, r, t, b, p, _tool in fetched
                    if b and b.strip() and (r == "user" or len(b.strip()) >= MIN_MSG_CHARS)]
            if not any(len(row[3]) >= MIN_MSG_CHARS for row in rows):
                rec["seq"] = int(max_seq)
                continue
            summary["sessions_processed"] += 1
            project = next((p for *_x, p in rows if p), "") or ""
            attribute = role_attribution_enabled()
            typed = _typed_by_agent(cur, sid, rows, flagged) if attribute else frozenset()
            ok = True
            for part, batch in enumerate(_batches(rows), 1):
                if summary["submitted"] >= max_batches:
                    ok = False
                    break
                first, last = batch[0][0], batch[-1][0]
                src = {"session_id": sid, "host": host, "project": project, "seq_range": [first, last],
                       "recorded_at": batch[0][2].astimezone(timezone.utc).isoformat(),
                       "time_semantics": "host_recorded_time_not_claim_valid_time",
                       "capture": "ep_events ledger bridge"}
                content = build_content(src, batch, per_message_record=attribute, typed_by_agent=typed)
                by_agent = [str(row[0]) for row in batch if row[0] in typed]
                digest = hashlib.sha256(f"{host}:{sid}:{first}:{last}:{content}".encode()).hexdigest()
                label = HOST_LABEL.get(host, host)
                name = os.environ.get("EP_USER_DISPLAY_NAME", "").strip()
                speaker = f"{name}（人类用户）" if name else "人类用户"
                tags = [host, "ledger-bridge", f"host:{host}", f"host_family:{host}"]
                item = {
                    "content": content,
                    "context": (f"说话者：{speaker}与 {label} 智能体在本地客户端中的会话，由 EP 事件账本桥接自动捕获，未经人工筛选。"
                                "[role: user] 为人类发言，[role: assistant] 为智能体输出；助手自报的执行结果、状态与判断不等于用户确认。"
                                + (f"例外：seq 为 {'、'.join(by_agent)} 的 [role: user] 消息由另一个智能体操作电脑代为输入，"
                                   "不是用户本人的发言，不要写成用户的要求、偏好或决定。" if by_agent else "")),
                    "timestamp": said_at(batch[0][2]),
                    "metadata": {"source": f"{host}-ledger-bridge", "host": host, "origin_agent": host, "project": project,
                                 "session_ids": sid, "seq_range": f"{first}-{last}", "turn_count": str(len(batch)),
                                 "estimated_tokens": str(len(content) // 3)},
                    "tags": tags,
                    "document_id": f"{host}-ledger-{sid[:8]}-{digest[:12]}",
                }
                if attribute:
                    item["metadata"]["source_attribution_required"] = ATTRIBUTION_REQUIRED
                summary["messages"] += len(batch)
                if dry_run:
                    summary.setdefault("preview", []).append(
                        {"doc": item["document_id"], "turns": len(batch), "chars": len(content), "ts": item["timestamp"]})
                    summary["submitted"] += 1
                    continue
                op_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ep-ledger-bridge:{bank}:{host}:{sid}:{first}:{last}:{digest}"))
                status, resp = _post(api_base, bank, item, op_id)
                # Accepted means the API names this operation back. An empty body, or a 409 (the id belongs
                # to something else), is not an acceptance: keep the watermark.
                if status in (200, 201, 202) and isinstance(resp, dict) and resp.get("operation_id") == op_id:
                    summary["submitted"] += 1
                    rec.setdefault("inflight", []).append({"op": op_id, "first": int(first)})
                    rec["seq"] = int(last)
                    rec["batches"] = int(rec.get("batches", 0)) + 1
                    rec["updated_at"] = datetime.now(timezone.utc).isoformat()
                    _save_state(state_path, state)
                else:
                    ok = False
                    summary["failed"] += 1
                    summary.setdefault("errors", []).append(f"{key}: status={status} {str(resp)[:160]}")
                    break
            if ok and not dry_run:
                rec["seq"] = max(int(rec["seq"]), int(max_seq))
        if not dry_run:
            _save_state(state_path, state)
        if summary["failed"]:
            summary["status"] = "partial"
        summary.pop("preview", None) if not dry_run else None
        if dry_run and "preview" in summary:
            summary["preview"] = summary["preview"][:30]
        return summary
    finally:
        conn.close()


def main() -> int:
    root = Path(os.environ.get("EP_DATA_ROOT") or Path.home() / ".evolving-profile").expanduser()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bank", default=os.environ.get("EVOLVING_PROFILE_BANK_ID", ""))
    ap.add_argument("--host", action="append", dest="hosts")
    ap.add_argument("--state", default=str(root / "state" / "ledger-bank-bridge.json"))
    ap.add_argument("--api-base", default=os.environ.get("EP_API_BASE", "http://127.0.0.1:12088"))
    ap.add_argument("--dsn", default=os.environ.get("EVOLVING_PROFILE_ADMIN_DSN") or os.environ.get("EVOLVING_PROFILE_API_DATABASE_URL"))
    ap.add_argument("--min-idle-min", type=float, default=15.0)
    ap.add_argument("--max-batches", type=int, default=200)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if not args.bank:
        print(json.dumps({"status": "skipped", "reason": "bank_id_missing"}))
        return 0
    result = run(bank=args.bank, hosts=tuple(args.hosts or configured_hosts()), state_path=Path(args.state),
                 api_base=args.api_base, dsn=args.dsn, min_idle_min=args.min_idle_min,
                 dry_run=args.dry_run, max_batches=args.max_batches)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ok" else 3


if __name__ == "__main__":
    raise SystemExit(main())
