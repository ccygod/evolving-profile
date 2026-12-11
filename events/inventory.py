"""WP-208 inventory core: read-only, parameter-bound queries over the work ledger and facts.

Entry point: run(params: dict) -> dict. No raw SQL is accepted; column names come from the
whitelisted maps below and every value is bound as a query parameter.
"""
import base64
import hashlib
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import envelope

TZ = ZoneInfo("Asia/Shanghai")
UNKNOWN = "未知"
MAX_ROWS_CHARS = 8000
DEFAULT_BANK = os.environ.get("EVOLVING_PROFILE_BANK_ID", "default")

SCOPES = ["turns", "artifacts", "fix_episodes", "facts", "summaries"]
GROUPS = ["day", "week", "month", "project", "entity", "host", "type", "status", "session"]
HOSTS = ["codex", "claude-code", "claude-desktop", "trae", "workbuddy", "unknown"]
TOP_KEYS = ["scope", "time", "projects", "entities", "types", "hosts", "status", "roles", "text_contains",
            "include_automated", "unknown_policy", "group_by", "detail", "sort", "page_size", "cursor"]
LIST_KEYS = ["scope", "projects", "entities", "types", "hosts", "status", "roles", "group_by"]
FILTER_FIELDS = ["project", "host", "status", "role"]
LEDGER_SCOPES = ["turns", "artifacts", "fix_episodes"]

NORM_COLS = ["id", "kind", "at", "tq", "host", "project", "title", "status", "source", "session", "typ",
             "excerpt", "ent_ids", "no_es", "tb", "automated", "dkey", "uf", "src"]

JOIN_S = " LEFT JOIN ep_events.sessions ss ON ss.host = w.host AND ss.session_id = w.session_id"
LOW_FIDELITY = ["ep_transcript", "document_replay"]
SOURCES = ["native_file", "hook_live", "ep_transcript", "document_replay"]
UNACCEPTED = ["fix_episodes"]
JOIN_W = (" JOIN ep_events.work_ledger w ON w.host = {t}.host AND w.session_id = {t}.session_id"
          " AND w.turn_seq = {t}.{seq}")

# scope -> from clause, normalized column expressions (whitelist), filter-field column expressions
SCOPE_DEF = {
    "turns": {
        "from": " FROM ep_events.work_ledger w" + JOIN_S,
        "cols": {
            "id": "w.host || ':' || w.session_id || ':' || w.turn_seq::text", "kind": "'turn'",
            "at": "w.started_at", "tq": "w.time_quality", "host": "w.host", "project": "w.project_key",
            "title": "left(coalesce(nullif(w.summary_line, ''), w.user_request, ''), 120)",
            "status": "w.status", "source": "'turn:' || w.host || ':' || w.session_id || ':' || w.turn_seq::text",
            "session": "w.session_id", "typ": "'turn'", "excerpt": "left(coalesce(w.user_request, ''), 200)",
            "no_es": "false", "tb": "NULL::text", "automated": "w.is_automated", "dkey": "NULL::text"},
        "fields": {"project": "nullif(w.project_key, '')", "host": "nullif(w.host, '')",
                   "status": "nullif(w.status, '')", "time": "w.started_at"},
        "time": "w.started_at"},
    "artifacts": {
        "from": " FROM ep_events.ledger_artifacts a" + JOIN_W.format(t="a", seq="turn_seq") + JOIN_S,
        "cols": {
            "id": "a.host || ':' || a.session_id || ':' || a.turn_seq::text || ':' || a.action_seq::text",
            "kind": "'artifact'", "at": "w.started_at", "tq": "w.time_quality", "host": "w.host",
            "project": "w.project_key", "title": "left(a.op || ' ' || coalesce(a.path, ''), 120)",
            "status": "w.status", "source": "'turn:' || a.host || ':' || a.session_id || ':' || a.turn_seq::text",
            "session": "a.session_id", "typ": "a.op", "excerpt": "left(coalesce(a.path, ''), 200)",
            "no_es": "false", "tb": "NULL::text", "automated": "w.is_automated", "dkey": "NULL::text"},
        "fields": {"project": "nullif(w.project_key, '')", "host": "nullif(w.host, '')",
                   "status": "nullif(w.status, '')", "time": "w.started_at"},
        "time": "w.started_at"},
    "fix_episodes": {
        "from": " FROM ep_events.ledger_fix_episodes f" + JOIN_W.format(t="f", seq="fix_turn_seq") + JOIN_S,
        "cols": {
            "id": "f.id::text", "kind": "'fix_episode'", "at": "w.started_at", "tq": "w.time_quality",
            "host": "w.host", "project": "w.project_key",
            "title": "left(coalesce(f.error_class, '') || ' ' || coalesce(f.cmd_signature, ''), 120)",
            "status": "NULL::text", "source": "'fix:' || f.id::text", "session": "f.session_id",
            "typ": "f.error_class", "excerpt": "left(coalesce(f.cmd_signature, ''), 200)",
            "no_es": "false", "tb": "NULL::text", "automated": "w.is_automated", "dkey": "NULL::text"},
        "fields": {"project": "nullif(w.project_key, '')", "host": "nullif(w.host, '')", "time": "w.started_at"},
        "time": "w.started_at"},
    "facts": {
        "from": " FROM ep_events.facts_view f",
        "cols": {
            "id": "f.id::text", "kind": "'fact'", "at": "{atcol}", "tq": "f.time_basis", "host": "f.host",
            "project": "f.project", "title": "left(f.text, 120)", "status": "NULL::text",
            "source": "'fact:' || f.id::text", "session": "f.document_id", "typ": "f.fact_type",
            "excerpt": "left(f.text, 200)", "no_es": "f.no_event_source", "tb": "f.time_basis",
            "automated": "false", "dkey": "f.text_hash"},
        "fields": {"project": "nullif(f.project, '')", "host": "nullif(f.host, '')",
                   "role": "nullif(f.role, '')"},
        "time": "{atcol}"},
    "summaries": {
        "from": " FROM ep_events.summaries s",
        "cols": {
            "id": "s.level || ':' || s.key", "kind": "'summary'", "at": "s.period_start", "tq": "'period'",
            "host": "NULL::text", "project": "s.project_keys[1]", "title": "left(coalesce(s.path, s.key), 120)",
            "status": "s.status", "source": "'summary:' || s.level || ':' || s.key", "session": "NULL::text",
            "typ": "s.level", "excerpt": "left(coalesce(s.path, s.key), 200)", "no_es": "false",
            "tb": "NULL::text", "automated": "false", "dkey": "NULL::text"},
        "fields": {"project": "nullif(s.project_keys[1], '')", "status": "nullif(s.status, '')"},
        "time": "s.period_start"},
}
TYPE_COL = {"turns": "w.tools_used && %s::text[]", "artifacts": "a.op = ANY(%s)",
            "fix_episodes": "f.error_class = ANY(%s)", "facts": "f.fact_type = ANY(%s)",
            "summaries": "s.level = ANY(%s)"}


def _like_escape(v):
    return v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _bank():
    try:
        with open(envelope.ENV_FILE) as fh:
            for line in fh:
                if line.startswith("EVOLVING_PROFILE_API_SOURCE_SEARCH_BANKS="):
                    v = line.rstrip("\n").split("=", 1)[1].split(",")[0].strip()
                    if v:
                        return v
    except OSError:
        pass
    return DEFAULT_BANK


def open_readonly():
    """Connection whose current transaction is read-only (every run opens a fresh one)."""
    conn = envelope.connect()
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
    return conn


# ---------------------------------------------------------------- validation
def _err(code, name=None, **kw):
    out = {"error": code}
    if name is not None:
        out["name"] = name
    out.update(kw)
    return out


def _parse_time(v, name):
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None, _err("bad_time", name)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.isoformat(), None


def _normalize(params):
    if not isinstance(params, dict):
        return None, _err("bad_params")
    for k in params:
        if k not in TOP_KEYS:
            return None, _err("unknown_param", k)
    if params.get("cursor"):
        for k in params:
            if k not in ("cursor", "page_size"):
                return None, _err("cursor_conflict", k)
    p = {"scope": ["turns", "facts"], "time": {}, "projects": [], "entities": [], "types": [], "hosts": [],
         "status": [], "roles": [], "text_contains": "", "include_automated": False,
         "unknown_policy": "separate", "group_by": [], "detail": "counts", "sort": "time_asc",
         "page_size": 20, "cursor": None}
    for k, v in params.items():
        if v is None:
            continue
        if k in LIST_KEYS:
            if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
                return None, _err("bad_value", k)
        p[k] = v
    if len(p["group_by"]) > 2:
        return None, _err("too_many_group_by", "group_by")
    for g in p["group_by"]:
        if g not in GROUPS:
            return None, _err("bad_value", "group_by", value=g)
    if not isinstance(p["page_size"], int) or isinstance(p["page_size"], bool) or p["page_size"] < 1:
        return None, _err("bad_value", "page_size")
    if p["page_size"] > 50:
        return None, _err("page_size_too_large", "page_size")
    for s in p["scope"]:
        if s not in SCOPES:
            return None, _err("unknown_scope", "scope", value=s)
    if not p["scope"]:
        return None, _err("bad_value", "scope")
    for k, allowed in (("unknown_policy", ["separate", "include", "exclude"]),
                       ("detail", ["counts", "titles", "rows"]), ("sort", ["time_asc", "time_desc"])):
        if p[k] not in allowed:
            return None, _err("bad_value", k)
    if not isinstance(p["time"], dict):
        return None, _err("bad_value", "time")
    t = {}
    for k, v in p["time"].items():
        if k not in ("from", "to", "field"):
            return None, _err("unknown_param", "time." + k)
        if k == "field":
            if v not in ("occurred", "ingested"):
                return None, _err("bad_value", "time.field")
            t[k] = v
        elif v:
            iso, e = _parse_time(v, "time." + k)
            if e:
                return None, e
            t[k] = iso
    t.setdefault("field", "occurred")
    p["time"] = t
    if not isinstance(p["text_contains"], str):
        return None, _err("bad_value", "text_contains")
    if not isinstance(p["include_automated"], bool):
        return None, _err("bad_value", "include_automated")
    if "entity" in p["group_by"] and not p["entities"]:
        return None, _err("group_by_entity_needs_entities", "group_by")
    return p, None


def _hash(p):
    keep = {k: v for k, v in p.items() if k not in ("cursor", "page_size")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _decode_cursor(c):
    try:
        d = json.loads(base64.urlsafe_b64decode(c.encode()).decode())
        return d if isinstance(d, dict) and {"params", "hash", "offset", "total", "as_of"} <= set(d) else None
    except Exception:
        return None


def _encode_cursor(d):
    return base64.urlsafe_b64encode(json.dumps(d, ensure_ascii=False).encode()).decode()


# ---------------------------------------------------------------- SQL building
def _build(scope, ctx, skip_field=None, automated="filter", dedup=True):
    """Return (sql, params) for one scope; every identifier is from the whitelist maps."""
    p = ctx["p"]
    d = SCOPE_DEF[scope]
    atcol = "f.created_at" if (p["time"]["field"] == "ingested") else "f.effective_at"
    cols = {k: v.replace("{atcol}", atcol) for k, v in d["cols"].items()}
    time_col = d["time"].replace("{atcol}", atcol)
    fields = d["fields"]
    policy = p["unknown_policy"]

    sel_params, where, wparams = [], [], []
    # ent_ids: only needed when grouping by entity
    if "entity" in p["group_by"] and scope == "turns":
        cols["ent_ids"] = ("ARRAY(SELECT DISTINCT le.entity_id FROM ep_events.ledger_entities le WHERE "
                           "le.host = w.host AND le.session_id = w.session_id AND le.turn_seq = w.turn_seq "
                           "AND le.entity_id = ANY(%s::uuid[]))")
        sel_params.append(ctx["ent_ids"])
    elif "entity" in p["group_by"] and scope == "facts":
        cols["ent_ids"] = ("ARRAY(SELECT DISTINCT ue.entity_id FROM public.unit_entities ue WHERE "
                           "ue.unit_id = f.id AND ue.entity_id = ANY(%s::uuid[]))")
        sel_params.append(ctx["ent_ids"])
    else:
        cols["ent_ids"] = "NULL::uuid[]"

    filt = {}  # field -> (cond sql, params)
    if p["projects"] and "project" in fields:
        v = p["projects"]
        if scope == "facts":
            filt["project"] = ("lower(regexp_replace(rtrim(f.project, '/'), '^.*/', '')) = ANY(%s)",
                               [[x.lower() for x in v]])
        elif scope == "summaries":
            filt["project"] = ("s.project_keys && %s::text[]", [v])
        else:
            filt["project"] = ("(w.project_key = ANY(%s) OR w.project_path LIKE ANY(%s))",
                               [v, [_like_escape(x) + "%" for x in v]])
    if p["hosts"] and "host" in fields:
        if scope == "facts":
            filt["host"] = ("string_to_array(f.host, ',') && %s::text[]", [p["hosts"]])
        else:
            filt["host"] = ("w.host = ANY(%s)", [p["hosts"]])
    if "time" in fields and p["time"]["field"] == "occurred" and (p["time"].get("from") or p["time"].get("to")):
        tc, tp = [], []
        if p["time"].get("from"):
            tc.append("w.started_at >= %s")
            tp.append(p["time"]["from"])
        if p["time"].get("to"):
            tc.append("w.started_at < %s")
            tp.append(p["time"]["to"])
        filt["time"] = ("(" + " AND ".join(tc) + ")", tp)
    if p["status"] and "status" in fields:
        filt["status"] = (("s.status" if scope == "summaries" else "w.status") + " = ANY(%s)", [p["status"]])
    if p["roles"] and "role" in fields:
        filt["role"] = ("f.role = ANY(%s)", [p["roles"]])

    uf_parts = []
    for fld, cond in filt.items():
        col = fields[fld]
        if fld == skip_field:
            where.append(col + " IS NULL")
        elif policy == "include":
            where.append("(" + cond[0] + " OR " + col + " IS NULL)")
            wparams += cond[1]
            uf_parts.append("CASE WHEN " + col + " IS NULL THEN '" + fld + "' END")
        else:
            where.append(cond[0])
            wparams += cond[1]
    if skip_field and skip_field not in filt:
        where.append("false")
    cols["src"] = "ss.authoritative_source" if scope in LEDGER_SCOPES else "NULL::text"
    cols["uf"] = ("array_remove(ARRAY[" + ", ".join(uf_parts) + "]::text[], NULL)") if uf_parts else "'{}'::text[]"

    if scope == "facts":
        where.append("f.bank_id = %s")
        wparams.append(ctx["bank"])
        where.append("f.created_at <= %s")
        wparams.append(ctx["as_of"])
    if p["time"].get("from") and (scope == "facts" or (scope == "summaries" and p["time"]["field"] == "occurred")):
        where.append(time_col + " >= %s")
        wparams.append(p["time"]["from"])
    if p["time"].get("to") and (scope == "facts" or (scope == "summaries" and p["time"]["field"] == "occurred")):
        where.append(time_col + " < %s")
        wparams.append(p["time"]["to"])
    if p["types"]:
        where.append(TYPE_COL[scope])
        wparams.append(p["types"])
    if p["text_contains"] and scope in ("turns", "facts"):
        tcol = "w.user_request" if scope == "turns" else "f.text"
        where.append("POSITION(lower(%s) IN lower(coalesce(" + tcol + ", ''))) > 0")
        wparams.append(p["text_contains"])
    if p["entities"] and scope == "turns":
        where.append("EXISTS (SELECT 1 FROM ep_events.ledger_entities le WHERE le.host = w.host AND "
                     "le.session_id = w.session_id AND le.turn_seq = w.turn_seq AND le.entity_id = ANY(%s::uuid[]))")
        wparams.append(ctx["ent_ids"])
    if p["entities"] and scope == "facts":
        where.append("EXISTS (SELECT 1 FROM public.unit_entities ue WHERE ue.unit_id = f.id AND "
                     "ue.entity_id = ANY(%s::uuid[]))")
        wparams.append(ctx["ent_ids"])
    if scope == "turns":  # artifacts and fix episodes of automated turns still count
        if automated == "only":
            where.append("w.is_automated")
        elif automated == "filter" and not p["include_automated"]:
            where.append("NOT w.is_automated")

    select = "SELECT " + ", ".join(cols[c] + " AS " + c for c in NORM_COLS) + d["from"]
    select = select.replace("{atcol}", atcol)
    if where:
        select += " WHERE " + " AND ".join(where)
    sql, params = select, sel_params + wparams
    if scope == "facts" and dedup:
        sql = ("SELECT * FROM (SELECT DISTINCT ON (dkey) * FROM (" + select +
               ") b ORDER BY dkey, at, id) dd")
    return sql, params


def _union(ctx, **kw):
    sqls, params = [], []
    for s in ctx["p"]["scope"]:
        sql, pr = _build(s, ctx, **kw)
        sqls.append("(" + sql + ")")
        params += pr
    return " UNION ALL ".join(sqls), params


def _count(cur, sql, params):
    cur.execute("SELECT count(*) FROM (" + sql + ") t", params)
    return cur.fetchone()[0]


def _group_key_sql(g):
    if g == "day":
        return "coalesce(to_char(date_trunc('day', m.at AT TIME ZONE 'Asia/Shanghai'), 'YYYY-MM-DD'), '" + UNKNOWN + "')"
    if g == "week":
        return "coalesce(to_char(date_trunc('week', m.at AT TIME ZONE 'Asia/Shanghai'), 'YYYY-MM-DD'), '" + UNKNOWN + "')"
    if g == "month":
        return "coalesce(to_char(date_trunc('month', m.at AT TIME ZONE 'Asia/Shanghai'), 'YYYY-MM'), '" + UNKNOWN + "')"
    if g == "entity":
        return "coalesce(e.eid::text, '" + UNKNOWN + "')"
    col = {"project": "m.project", "host": "m.host", "type": "m.typ", "status": "m.status",
           "session": "m.session"}[g]
    return "coalesce(nullif(" + col + ", ''), '" + UNKNOWN + "')"


# ---------------------------------------------------------------- main
def _resolve_entities(cur, names, bank):
    out, ids = {}, []
    for n in names:
        cur.execute("SELECT id::text, canonical_name FROM public.entities WHERE bank_id = %s AND "
                    "(canonical_name = %s OR metadata->'aliases' @> jsonb_build_array(%s::text)) "
                    "ORDER BY canonical_name", (bank, n, n))
        rows = cur.fetchall()
        out[n] = [{"id": r[0], "canonical_name": r[1]} for r in rows]
        ids += [r[0] for r in rows]
    return out, ids


def run(params):
    p, e = _normalize(params)
    if e:
        return e
    cursor_state = None
    if p["cursor"]:
        cursor_state = _decode_cursor(p["cursor"]) if isinstance(p["cursor"], str) else None
        if not cursor_state:
            return _err("bad_cursor", "cursor")
        page_size = p["page_size"] if "page_size" in params else cursor_state["params"].get("page_size", 20)
        p, e = _normalize(cursor_state["params"])
        if e:
            return _err("bad_cursor", "cursor")
        if _hash(p) != cursor_state["hash"]:
            return _err("bad_cursor", "cursor")
        p["page_size"] = page_size
        if page_size > 50:
            return _err("page_size_too_large", "page_size")
        offset = int(cursor_state["offset"])
    else:
        offset = 0

    conn = open_readonly()
    try:
        cur = conn.cursor()
        bank = _bank()
        if cursor_state:
            as_of = cursor_state["as_of"]
        else:
            cur.execute("SELECT now()")
            as_of = cur.fetchone()[0].isoformat()
        ent_map, ent_ids = _resolve_entities(cur, p["entities"], bank) if p["entities"] else ({}, [])
        ctx = {"p": p, "bank": bank, "as_of": as_of, "ent_ids": ent_ids}
        ent_names = {x["id"]: x["canonical_name"] for v in ent_map.values() for x in v}
        notes = []

        # totals per scope (dedup for facts)
        total = {}
        for s in p["scope"]:
            sql, pr = _build(s, ctx)
            total[s] = _count(cur, sql, pr)
        total_all = sum(total.values())

        # unknown buckets: per filtered field, rows that cannot be judged on that field
        unknown = {}
        applicable = {"project": p["projects"], "host": p["hosts"], "status": p["status"], "role": p["roles"],
                      "time": (p["time"].get("from") or p["time"].get("to")) if p["time"]["field"] == "occurred" else None}
        for fld, vals in applicable.items():
            if not vals:
                continue
            n, used = 0, False
            for s in p["scope"]:
                if fld in SCOPE_DEF[s]["fields"]:
                    used = True
                    sql, pr = _build(s, ctx, skip_field=fld)
                    n += _count(cur, sql, pr)
            if used:
                unknown[fld] = n

        # receipt notes about parameters that do not apply to a scope
        if p["status"]:
            for s in p["scope"]:
                if "status" not in SCOPE_DEF[s]["fields"]:
                    notes.append("status filter ignored for scope " + s)
        if p["roles"]:
            for s in p["scope"]:
                if s == "turns":
                    notes.append("turns: role fixed to user; roles param ignored" +
                                 (" (assistant ignored)" if "assistant" in p["roles"] else ""))
                elif s != "facts":
                    notes.append("roles filter ignored for scope " + s)
        if p["hosts"]:
            for s in p["scope"]:
                if "host" not in SCOPE_DEF[s]["fields"] and s == "summaries":
                    notes.append("hosts filter ignored for scope summaries")
        if p["entities"]:
            for s in p["scope"]:
                if s not in ("turns", "facts"):
                    notes.append("entities filter ignored for scope " + s)
        if p["text_contains"]:
            for s in p["scope"]:
                if s not in ("turns", "facts"):
                    notes.append("text_contains ignored for scope " + s)
        if p["time"]["field"] == "ingested":
            for s in p["scope"]:
                if s != "facts":
                    notes.append("time.field=ingested only applies to facts; " + s + " uses occurred time")

        union_sql, union_params = _union(ctx)

        # groups
        groups = []
        if p["group_by"]:
            keys = [_group_key_sql(g) for g in p["group_by"]]
            lateral = " LEFT JOIN LATERAL unnest(m.ent_ids) AS e(eid) ON true" if "entity" in p["group_by"] else ""
            sel = ", ".join(k + " AS k" + str(i) for i, k in enumerate(keys))
            gb = ", ".join("k" + str(i) for i in range(len(keys)))
            cur.execute("SELECT " + sel + ", count(*), min(m.at), max(m.at) FROM (" + union_sql + ") m" +
                        lateral + " GROUP BY " + gb, union_params)
            for r in cur.fetchall():
                parts = [ent_names.get(x, x) if g == "entity" else x for g, x in zip(p["group_by"], r[:len(keys)])]
                groups.append({"key": " / ".join(parts), "count": r[len(keys)],
                               "first_at": r[len(keys) + 1].isoformat() if r[len(keys) + 1] else None,
                               "last_at": r[len(keys) + 2].isoformat() if r[len(keys) + 2] else None,
                               "_u": any(x == UNKNOWN for x in parts)})
            groups.sort(key=lambda g: (g["_u"], g["key"]))
            for g in groups:
                del g["_u"]

        # rows
        rows, returned_rows = [], []
        if p["detail"] != "counts":
            order = "ASC" if p["sort"] == "time_asc" else "DESC"
            cur.execute("SELECT id, kind, at, tq, host, project, title, status, source, excerpt, uf, src FROM (" +
                        union_sql + ") m ORDER BY at " + order + ", kind, id LIMIT %s OFFSET %s",
                        union_params + [p["page_size"], offset])
            for r in cur.fetchall():
                row = {"id": r[0], "kind": r[1], "at": r[2].isoformat() if r[2] else None, "title": r[6],
                       "source": r[8]}
                if r[1] in ("turn", "artifact", "fix_episode"):
                    row["authoritative_source"] = r[11]
                    row["source_incomplete"] = r[11] in LOW_FIDELITY
                    if r[1] == "fix_episode":
                        row["unaccepted"] = True
                if p["detail"] == "rows":
                    row.update({"time_quality": r[3], "host": r[4], "project": r[5], "status": r[7],
                                "excerpt": r[9]})
                    if p["unknown_policy"] == "include":
                        row["unknown_fields"] = list(r[10] or [])
                rows.append(row)
        truncated_n = 0
        while rows and len(json.dumps(rows, ensure_ascii=False)) > MAX_ROWS_CHARS:
            rows.pop()
            truncated_n += 1
        returned = len(rows)
        if p["detail"] == "counts":
            next_cursor = None
        else:
            consumed = offset + returned
            next_cursor = None
            if consumed < total_all:
                next_cursor = _encode_cursor({"params": {k: v for k, v in p.items() if k != "cursor"},
                                              "hash": _hash(p), "offset": consumed,
                                              "total": total, "as_of": as_of})

        # receipt
        cur.execute("SELECT coalesce(tq, 'unknown'), count(*) FROM (" + union_sql + ") m GROUP BY 1", union_params)
        tq = {r[0]: r[1] for r in cur.fetchall()}
        excluded = {}
        if not p["include_automated"]:
            n = 0
            for s in p["scope"]:
                if s == "turns":
                    sql, pr = _build(s, ctx, automated="only")
                    n += _count(cur, sql, pr)
            excluded["automated"] = n
        cur.execute("SELECT src, count(*) FROM (" + union_sql + ") m WHERE src IS NOT NULL OR kind IN "
                    "('turn', 'artifact', 'fix_episode') GROUP BY 1", union_params)
        dist = {k: 0 for k in SOURCES}
        for k, n in cur.fetchall():
            dist[k if k else "unknown"] = dist.get(k if k else "unknown", 0) + n
        receipt = {"query": {k: v for k, v in p.items() if k != "cursor"}, "entities_resolved": ent_map,
                   "data_as_of": as_of, "time_quality": tq, "excluded": excluded, "notes": sorted(set(notes)),
                   "truncated": truncated_n > 0}
        if "facts" in p["scope"] and p["projects"]:
            receipt["project_match"] = "path_tail"
            receipt["notes"] = sorted(set(receipt["notes"]) | {"facts 项目过滤按路径末段（大小写不敏感精确相等），可能漏"})
        if "facts" in p["scope"] and p["hosts"]:
            receipt["host_match"] = "list_element"
        receipt["source_distribution"] = dist
        receipt["source_incomplete"] = sum(dist.get(k, 0) for k in LOW_FIDELITY)
        if receipt["source_incomplete"]:
            receipt["notes"] = sorted(set(receipt["notes"]) | {
                "部分回合来源不完整（ep_transcript、document_replay 为低保真来源），见 source_incomplete"})
        unacc = [s for s in p["scope"] if s in UNACCEPTED]
        if unacc:
            receipt["unaccepted_scopes"] = unacc
            receipt["notes"] = sorted(set(receipt["notes"]) | {"fix_episodes 台账表未验收，结果不可当作可信数字"})
        if truncated_n:
            receipt["truncated_rows_dropped"] = truncated_n
        if "facts" in p["scope"]:
            sql, pr = _build("facts", ctx, dedup=False)
            receipt["before_dedup"] = _count(cur, sql, pr)
            fsql, fpr = _build("facts", ctx)
            cur.execute("SELECT count(*) FILTER (WHERE no_es), count(*) FILTER (WHERE tb = 'ingested') FROM (" +
                        fsql + ") t", fpr)
            r = cur.fetchone()
            receipt["no_event_source"] = r[0]
            receipt["time_basis_ingested"] = r[1] if (p["time"].get("from") or p["time"].get("to")) else 0
        if cursor_state:
            receipt["stale"] = (cursor_state["total"] != total)
        out = {"total_matched": total, "returned": returned, "groups": groups, "unknown_buckets": unknown,
               "rows": rows, "next_cursor": next_cursor, "receipt": receipt}
        if "facts" in p["scope"]:
            out["total_matched_before_dedup"] = {"facts": receipt["before_dedup"]}
        return out
    finally:
        conn.rollback()
        conn.close()
