"""WP-203 envelope helpers for ep_events (shared by replay adapters)."""
import hashlib
import json
import os
import re

ENV_FILE = os.path.expanduser("~/.evolving-profile/profiles/evolving-profile-api.env")
SOURCE_PRIORITY = ["native_file", "hook_live", "ep_transcript", "document_replay"]

_REDACT_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{16,}"),
    re.compile(r"(?i)(api[_-]?key|token|password|passwd|secret)\s*[=:]\s*\S+"),
    re.compile(r"postgres(ql)?://\S+"),
]

_ERROR_CLASSES = [
    ("timeout", re.compile(r"timed out|timeout")),
    ("not_found", re.compile(r"No such file|not found|ENOENT")),
    ("permission", re.compile(r"Permission denied|EACCES")),
    ("syntax", re.compile(r"SyntaxError|ParseError")),
    ("test_fail", re.compile(r"AssertionError|\d+ failed|FAILED")),
    ("network", re.compile(r"ECONNREFUSED|Connection refused|getaddrinfo|ETIMEDOUT")),
]


def connect(connect_timeout=None, statement_timeout_ms=None):
    import psycopg2  # lazy: unit tests do not need a database driver

    dsn = None
    with open(ENV_FILE) as fh:
        for line in fh:
            if line.startswith("EVOLVING_PROFILE_API_DATABASE_URL="):
                dsn = line.rstrip("\n").split("=", 1)[1]
                break
    if not dsn:
        raise RuntimeError("database url not found in env file")
    conn = psycopg2.connect(dsn, connect_timeout=connect_timeout) if connect_timeout else psycopg2.connect(dsn)
    with conn.cursor() as cur:
        cur.execute("SET search_path = ep_events")
        if statement_timeout_ms:
            cur.execute("SET statement_timeout = %d" % int(statement_timeout_ms))
    conn.commit()
    return conn


def event_id(host, session_id, source_kind, native_key):
    raw = "|".join([str(host), str(session_id), str(source_kind), str(native_key)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def redact(text):
    text = "" if text is None else str(text)
    for pat in _REDACT_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text


def tool_target(tool_name, tool_input):
    target = None
    if isinstance(tool_input, dict):
        target = tool_input.get("file_path") or tool_input.get("path")
        if not target:
            target = tool_input.get("command")
        if not target:
            target = json.dumps(tool_input, ensure_ascii=False)
    elif tool_input is not None:
        target = str(tool_input)
    else:
        target = ""
    return redact(str(target))[:500]


def classify_error(text):
    text = "" if text is None else str(text)
    for name, pat in _ERROR_CLASSES:
        if pat.search(text):
            return name
    return "other"


def error_head(text):
    return redact(text)[:300]


def project_key(path):
    if not path:
        return None
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    if not parts:
        return None
    return parts[-1].lower().replace(" ", "-")


BODY_EVENT_TYPES = ("user_message", "assistant_message", "assistant_final")


def redact_body(text):
    """Message bodies are kept verbatim: the user wants keys and passwords pasted in
    chat to reach their own Bank unchanged (2026-11-23, replaces WP-218 masking).
    Kept as a no-op so callers and the ``redacted`` stats keep their shape."""
    return text, {}


_SURR_RE = re.compile("[\ud800-\udfff]")


def clean_text(s):
    """Drop NUL; replace lone surrogates with U+FFFD. Returns (text, nul_count, surrogate_count)."""
    nul = s.count("\x00")
    if nul:
        s = s.replace("\x00", "")
    sur = len(_SURR_RE.findall(s))
    if sur:
        s = _SURR_RE.sub("\ufffd", s)
    return s, nul, sur


class CleanStats(dict):
    """{field: chars handled}; .nul / .surrogates hold the totals by kind."""
    nul = 0
    surrogates = 0
    redacted = {}


def _clean_value(v, name, stats):
    if isinstance(v, str):
        v2, n, sr = clean_text(v)
        if n or sr:
            stats[name] = stats.get(name, 0) + n + sr
            stats.nul += n
            stats.surrogates += sr
        return v2
    if isinstance(v, dict):
        return {(_clean_value(k, name, stats) if isinstance(k, str) else k):
                _clean_value(x, "%s.%s" % (name, k), stats) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean_value(x, name, stats) for x in v]
    return v


def clean_row(row):
    stats = CleanStats()
    out = {k: _clean_value(v, k, stats) for k, v in row.items()}
    stats.redacted = {}
    if out.get("event_type") in BODY_EVENT_TYPES and isinstance(out.get("body"), str) and out["body"]:
        out["body"], stats.redacted = redact_body(out["body"])
    return out, stats


_COLS = [
    "event_id", "host", "session_id", "source_kind", "seq", "turn_key", "event_type",
    "role", "occurred_at", "time_quality", "project_path", "project_key", "body",
    "body_sha256", "body_chars", "tool", "is_automated", "is_sidechain", "source_uri",
    "source_locator", "adapter_version", "replay_batch_id",
]


def _settle_running(cur, rows):
    """A stored event never changes, except a result first seen while its command was still running."""
    from psycopg2.extras import Json
    ended = {r["event_id"]: r["tool"] for r in rows
             if r.get("event_type") == "tool_result" and (r.get("tool") or {}).get("outcome") not in (None, "running")}
    if not ended:
        return
    cur.execute("SELECT event_id FROM ep_events.events WHERE event_id = ANY(%s) AND tool->>'outcome' = 'running'", (list(ended),))
    for (event_id,) in cur.fetchall():
        cur.execute("UPDATE ep_events.events SET tool = %s WHERE event_id = %s", (Json(ended[event_id]), event_id))


def insert_events(conn, rows):
    from psycopg2.extras import Json, execute_values

    inserted = 0
    skipped = 0
    sql = (
        "INSERT INTO ep_events.events (" + ",".join(_COLS) + ") VALUES %s "
        "ON CONFLICT (event_id) DO NOTHING RETURNING 1"
    )
    rows = [clean_row(r)[0] for r in rows]
    for i in range(0, len(rows), 1000):
        batch = rows[i:i + 1000]
        values = []
        for r in batch:
            v = []
            for c in _COLS:
                x = r.get(c)
                if c == "tool" and x is not None:
                    x = Json(x)
                elif c in ("is_automated", "is_sidechain") and x is None:
                    x = False
                v.append(x)
            values.append(tuple(v))
        with conn.cursor() as cur:
            res = execute_values(cur, sql, values, page_size=1000, fetch=True)
            n = len(res)
            _settle_running(cur, batch)
        inserted += n
        skipped += len(batch) - n
    conn.commit()
    return inserted, skipped


def upsert_session(conn, host, session_id, source_kind):
    """Recompute the sessions row from events; authoritative source = highest priority present."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT array_agg(DISTINCT source_kind), min(occurred_at), max(occurred_at), count(*) "
            "FROM ep_events.events WHERE host=%s AND session_id=%s",
            (host, session_id),
        )
        sources, first_at, last_at, cnt = cur.fetchone()
        sources = list(sources or [source_kind])
        auth = next((s for s in SOURCE_PRIORITY if s in sources), source_kind)
        cur.execute(
            "SELECT project_key FROM ep_events.events WHERE host=%s AND session_id=%s "
            "AND project_key IS NOT NULL ORDER BY seq LIMIT 1",
            (host, session_id),
        )
        row = cur.fetchone()
        pk = row[0] if row else None
        cur.execute(
            "INSERT INTO ep_events.sessions (host, session_id, authoritative_source, sources, "
            "first_at, last_at, project_key, event_count, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s, now()) "
            "ON CONFLICT (host, session_id) DO UPDATE SET authoritative_source=EXCLUDED.authoritative_source, "
            "sources=EXCLUDED.sources, first_at=EXCLUDED.first_at, last_at=EXCLUDED.last_at, "
            "project_key=EXCLUDED.project_key, event_count=EXCLUDED.event_count, updated_at=now()",
            (host, session_id, auth, sources, first_at, last_at, pk, cnt),
        )
    conn.commit()
