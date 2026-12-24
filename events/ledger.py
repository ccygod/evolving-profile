"""Deterministic work-ledger generator (WP-206). No LLM calls, never writes ep_events.events."""
import argparse
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":  # EP 自有开关文件（<状态根>/config/switches.env）：环境里没有的开关从这里补
    try:
        import ep_switch_loader
        ep_switch_loader.apply()
    except Exception:
        pass

from adapters._common import origin, outcome  # noqa: E402  (host-adapter/lib/message_origin.py, tool_outcome.py)
from ordering import EVENT_ORDER_SQL, sort_events  # noqa: E402

LEDGER_VERSION = 5
BANK = os.environ.get("EVOLVING_PROFILE_BANK_ID", "default")
HERE = os.path.dirname(os.path.abspath(__file__))
SHELL_TOOLS = {"Bash", "shell", "exec_command", "local_shell"}
QUALITY_RANK = {"native": 0, "hook": 1, "doc_created": 2, "unknown": 3}
OPEN_WINDOW = timedelta(minutes=20)
LEDGER_TABLES = ["work_ledger", "ledger_actions", "ledger_artifacts", "ledger_entities",
                 "ledger_fix_episodes", "memory_turn_link"]


class Unclassified(Exception):
    """A turn matches none of the five status rules (rule gap -> BLOCKED, do not guess)."""


def load_write_tools(path=None):
    path = path or os.path.join(HERE, "write_tools.txt")
    out = {}
    with open(path) as fh:
        for line in fh:
            parts = line.split()
            if len(parts) == 2:
                out[parts[0]] = parts[1]
    return out


def _is_user_msg(e):
    return e.get("event_type") == "user_message" and e.get("role") == "user" and not e.get("is_sidechain")


def _nonempty(e):
    return bool((e.get("body") or "").strip())


NATIVE_SOURCES = {"native_file", "hook_live", "ep_transcript"}
PREFIX_FILE = os.path.join(HERE, "request_prefixes.txt")
NEW_MSG_PREFIX = "The user sent a new message while you were working:"
IMPORTANT_PREFIX = "IMPORTANT: After completing your current task"
SURFACES_PREFIX = "This is how Claude Code surfaces messages the user sends mid-turn"
REQUEST_LINE = "## My request for Codex:"
CLASSES = ("human", "wrapped", "agent", "injected", "tagged")


def load_prefixes(path=None):
    """WP-221: request_prefixes.txt -> {"agent": [...], "wrapped": [...], "injected": [...]} (case-sensitive, from body start)."""
    out = {"agent": [], "wrapped": [], "injected": []}
    with open(path or PREFIX_FILE, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#") or "\t" not in line:
                continue
            cls_, pre = line.split("\t", 1)
            if cls_ in out and pre:
                out[cls_].append(pre)
    return out


PREFIXES = load_prefixes()


def _unwrap(body, prefix):
    """WP-221 3.3: strip the framework wrapper from a `wrapped` message; '' when nothing is left."""
    if prefix == NEW_MSG_PREFIX:
        lines = body.split("\n")[1:]
        for i, ln in enumerate(lines):
            if ln.lstrip().startswith((IMPORTANT_PREFIX, SURFACES_PREFIX)):
                lines = lines[:i]
                break
        return "\n".join(lines).strip()
    lines = body.split("\n")
    for i, ln in enumerate(lines):
        if ln.strip() == REQUEST_LINE:
            return "\n".join(lines[i + 1:]).strip()
    return body


def classify(e, prefixes=None):
    """WP-221 3.1: (class, request_text) for a user message event, (None, None) for anything else.
    Order: agent, injected (or unsplit), wrapped, tagged (`<`), human. Empty body -> tagged (old behaviour kept)."""
    if not _is_user_msg(e):
        return None, None
    pf = prefixes or PREFIXES
    raw = e.get("body") or ""
    body = raw.strip()
    if body:
        if body.startswith(tuple(pf["agent"])):
            return "agent", raw
        if (e.get("tool") or {}).get("unsplit") is True or body.startswith(tuple(pf["injected"])):
            return "injected", None
        for pre in pf["wrapped"]:
            if body.startswith(pre):
                text = _unwrap(body, pre)
                return ("wrapped", text) if text else ("tagged", None)
        if body.startswith("<pasted_content"):
            body = raw = origin.without_paste_tags(raw)
        if body and not body.startswith("<"):
            # Flagged when nobody typed it (a test runner's prompt, a subagent's assignment) or another agent did.
            return ("agent" if e.get("is_automated") is True else "human"), raw
    return "tagged", None


def user_class(e):
    return classify(e)[0]


def is_real_request(e):
    """WP-221: a real request is a human, wrapped or agent message (used for user_request and session eligibility)."""
    return user_class(e) in ("human", "wrapped", "agent")


def _is_anchor_msg(e):
    c = user_class(e)
    return c is not None and c != "injected"


def count_classes(events):
    cnt = Counter(user_class(e) for e in events if _is_user_msg(e))
    return {c: cnt.get(c, 0) for c in CLASSES}


def session_eligible(host, authoritative_source, events, dup_other_host=False):
    """WP-220/221: does this session enter the ledger? Returns (bool, reason)."""
    if authoritative_source in NATIVE_SOURCES:
        return True, None
    if authoritative_source != "document_replay":
        raise ValueError("unknown authoritative_source: %r" % (authoritative_source,))
    if dup_other_host:
        return False, "dup_other_host"
    if host == "unknown" or "," in (host or ""):
        return False, "host_unknown"
    if not any(is_real_request(e) for e in events):
        return False, "no_real_request"
    if not any(e.get("event_type") in ("assistant_message", "assistant_final") and _nonempty(e) for e in events):
        return False, "no_assistant"
    return True, None


def assign_turns(events):
    """Fable round-6 rule. events in canonical order with _pos set (ordering.sort_events). Returns {turn_seq: (all_events, own_events)}."""
    group_of, last_main, n_user = [], None, 0
    for i, e in enumerate(events):
        k = e.get("turn_key")
        if e.get("is_sidechain"):
            g = last_main if last_main is not None else ("head",)
        elif k is not None:
            g = ("k", k)
        elif _is_anchor_msg(e):
            n_user += 1
            g = ("u", n_user)
        else:
            g = group_of[-1] if group_of else ("head",)
        group_of.append(g)
        if not e.get("is_sidechain"):
            last_main = g
    members = {}
    for e, g in zip(events, group_of):
        members.setdefault(g, []).append(e)
    anchors = {g: min(x["_pos"] for x in members[g] if _is_anchor_msg(x)) for g in members
               if any(_is_anchor_msg(x) for x in members[g])}
    turn_of_group, own = {}, {}
    if anchors:
        order = sorted(anchors, key=lambda g: anchors[g])
        for i, g in enumerate(order):
            turn_of_group[g] = i + 1
        user_seqs = sorted((x["_pos"], g) for g in anchors for x in members[g] if _is_anchor_msg(x))
        for g, ev in members.items():
            if g in turn_of_group:
                continue
            first = ev[0]["_pos"]
            prev = [grp for sq, grp in user_seqs if sq < first]
            turn_of_group[g] = turn_of_group[prev[-1]] if prev else 0
        own_groups = set(anchors)
    else:
        keyed = sorted((g for g in members if g[0] == "k"), key=lambda g: members[g][0]["_pos"])
        for i, g in enumerate(keyed):
            turn_of_group[g] = i + 1
        for g in members:
            turn_of_group.setdefault(g, 0)
        own_groups = set(members)
    out = {}
    for g, ev in members.items():
        t = turn_of_group[g]
        allv, ownv = out.setdefault(t, ([], []))
        allv.extend(ev)
        if g in own_groups:
            ownv.extend(ev)
    for t in out:
        out[t] = (sorted(out[t][0], key=lambda e: e["_pos"]), sorted(out[t][1], key=lambda e: e["_pos"]))
    return out


def _pair_results(events):
    res, by_call = {}, {}
    for i, e in enumerate(events):
        if e.get("event_type") == "tool_result":
            cid = (e.get("tool") or {}).get("call_id")
            if cid and cid not in res:
                res[cid] = e
    # Events without ids: a run of calls, then its results in the same order. Paired in order when every call has its
    # result; otherwise only a result right behind its call is certain. A call that carries its own verdict waits for none.
    calls, results, last = [], [], None

    def flush():
        if len(calls) == len(results):
            by_call.update((c["event_id"], r) for c, r in zip(calls, results))
        elif len(results) == 1 and adjacent:
            by_call[calls[-1]["event_id"]] = results[0]
        calls.clear()
        results.clear()

    adjacent = False
    for e in events:
        kind = e.get("event_type")
        tool = e.get("tool") or {}
        if kind in ("tool_call", "tool_result") and not tool.get("call_id") and not (kind == "tool_call" and "ok" in tool):
            if kind == "tool_call":
                if results:
                    flush()
                calls.append(e)
            elif calls:
                adjacent = last is calls[-1] if not results else adjacent
                results.append(e)
        elif kind == "user_message":
            flush()
        last = e
    flush()
    return res, by_call


def _status(own, actions, final, is_last, last_event_at, as_of):
    types = [e["event_type"] for e in own]
    if "turn_abort" in types:
        return "aborted"
    if not final:
        return "no_answer"
    if actions and actions[-1]["ok"] is False:
        last_seq = actions[-1]["_seq"]
        if not any(e["event_type"] in ("assistant_message", "assistant_final") and e["_pos"] > last_seq
                   for e in own):
            return "failed"
    if is_last and last_event_at is not None and as_of - last_event_at <= OPEN_WINDOW:
        return "open"
    if not final:
        raise Unclassified("completed without final_answer")
    return "completed"


_HOST_NOTICE = re.compile(r"\s*(You've hit your .{0,40}limit|API Error\b)")


def build_turn(host, sid, turn_seq, evs, own, results, by_adj, is_last, last_event_at, as_of, write_tools):
    row = {"host": host, "session_id": sid, "turn_seq": turn_seq, "ledger_version": LEDGER_VERSION,
           "turn_key": next((e["turn_key"] for e in evs if e.get("turn_key") is not None), None)}
    # Claude marks sub-threads explicitly, so an unanchored main-line group is the same turn resumed after
    # a background task (the notification itself is not an event): its text can be the real final answer.
    if own and host.startswith("claude"):
        own = [e for e in evs if not e.get("is_sidechain")]
    kinds = [(classify(e), e) for e in own if _is_user_msg(e)]
    pick = (next((x for x in kinds if x[0][0] in ("human", "wrapped")), None)
            or next((x for x in kinds if x[0][0] == "agent"), None))
    row["user_request"] = pick[0][1] if pick else None
    row["user_request_event_id"] = pick[1]["event_id"] if pick else None
    finals = [e for e in own if e["event_type"] == "assistant_final" and _nonempty(e)]
    msgs = [e for e in own if e["event_type"] == "assistant_message" and _nonempty(e)]
    # A usage-limit or API-error notice from the host is not an answer unless there is nothing else.
    msgs = [e for e in msgs if not _HOST_NOTICE.match(e["body"])] or msgs
    # Files of one session are read one after another, so the order can be off; an answer never precedes its request.
    asked = pick[1].get("occurred_at") if pick else None
    finals, msgs = ([e for e in group if not (asked and e.get("occurred_at") and e["occurred_at"] < asked)] or group
                    for group in (finals, msgs))
    fin = finals[-1] if finals else (msgs[-1] if msgs else None)
    row["final_answer"] = fin.get("body") if fin else None
    row["final_answer_event_id"] = fin["event_id"] if fin else None
    if fin is None:     # files handed over without a word are an answer
        handed = [e for e in own if e["event_type"] == "tool_call" and (e.get("tool") or {}).get("files")]
        text = outcome.delivery_text([e["tool"] for e in handed])
        if text:
            fin = handed[-1]
            row["final_answer"], row["final_answer_event_id"] = text, fin["event_id"]
    times = [e["occurred_at"] for e in evs if e.get("occurred_at") is not None]
    row["started_at"] = min(times) if times else None
    row["ended_at"] = max(times) if times else None
    quals = [e.get("time_quality") or "unknown" for e in evs]
    row["time_quality"] = max(quals, key=lambda q: QUALITY_RANK.get(q, 3)) if quals else "unknown"
    paths = Counter(e["project_path"] for e in evs if e.get("project_path"))
    if paths:
        top = paths.most_common(1)[0][0]
        row["project_path"] = top
        row["project_key"] = next(e.get("project_key") for e in evs if e.get("project_path") == top)
        row["other_paths"] = sorted(p for p in paths if p != top)
    else:
        row["project_path"], row["project_key"], row["other_paths"] = None, None, []
    actions, artifacts = [], []
    for e in evs:
        if e["event_type"] != "tool_call":
            continue
        t = e.get("tool") or {}
        r = results.get(t.get("call_id")) if t.get("call_id") else by_adj.get(e["event_id"])
        rt = (r.get("tool") or {}) if r else {}
        # Codex's own search and image calls carry their verdict themselves.
        ok = rt.get("ok") if r else t.get("ok")
        a = {"action_seq": len(actions) + 1, "tool_name": t.get("name"), "target": t.get("target"),
             "ok": ok, "exit_code": rt.get("exit_code"), "error_class": rt.get("error_class"),
             "error_head": rt.get("error_head") if ok is False else None,
             "input_chars": t.get("input_chars"), "output_chars": rt.get("output_chars"),
             "duration_ms": None, "call_event_id": e["event_id"],
             "result_event_id": r["event_id"] if r else None, "_seq": e["_pos"]}
        actions.append(a)
        if a["tool_name"] in write_tools and a["target"]:
            artifacts.append({"action_seq": a["action_seq"], "path": a["target"],
                              "op": write_tools[a["tool_name"]]})
        for path in dict.fromkeys(t.get("files") or []):
            if path.startswith("/"):
                artifacts.append({"action_seq": a["action_seq"], "path": path, "op": "create"})
    row["action_count"] = len(actions)
    row["error_count"] = sum(1 for a in actions if a["ok"] is False)
    row["tools_used"] = list(dict.fromkeys(a["tool_name"] for a in actions if a["tool_name"]))
    row["is_automated"] = not any(k[0][0] in ("human", "wrapped") for k in kinds)
    row["first_event_id"] = evs[0]["event_id"]
    row["last_event_id"] = evs[-1]["event_id"]
    row["event_count"] = len(evs)
    row["summary_line"] = None
    row["status"] = _status(own, actions, fin, is_last, last_event_at, as_of)
    return row, actions, artifacts


def build_session(host, sid, events, as_of, write_tools):
    """events: already limited to ingested_at <= as_of. Returns turns/actions/artifacts/fix_episodes."""
    events = sort_events(events)
    results, by_adj = _pair_results(events)
    turns = assign_turns(events)
    times = [e["occurred_at"] for e in events if e.get("occurred_at") is not None]
    last_event_at = max(times) if times else None
    keys = sorted(turns)
    if 0 in turns and all(e["event_type"] == "session_start" for e in turns[0][0]):
        keys.remove(0)
    out = {"turns": [], "actions": [], "artifacts": [], "fix_episodes": []}
    for ts in keys:
        evs, own = turns[ts]
        row, acts, arts = build_turn(host, sid, ts, evs, own, results, by_adj, ts == keys[-1],
                                     last_event_at, as_of, write_tools)
        out["turns"].append(row)
        for a in acts:
            a2 = {k: v for k, v in a.items() if k != "_seq"}
            a2.update(host=host, session_id=sid, turn_seq=ts)
            out["actions"].append(a2)
        for a in arts:
            a.update(host=host, session_id=sid, turn_seq=ts)
            out["artifacts"].append(a)
    out["fix_episodes"] = fix_episodes(host, sid, out["turns"], out["actions"], out["artifacts"])
    return out


def fix_episodes(host, sid, turns, actions, artifacts):
    final_by_turn = {t["turn_seq"]: t["final_answer_event_id"] for t in turns}
    arts = sorted(artifacts, key=lambda a: (a["turn_seq"], a["action_seq"]))
    delivered = {(a["turn_seq"], a["action_seq"]) for a in actions if a["tool_name"] in outcome.DELIVERY_TOOLS}
    arts = [a for a in arts if (a["turn_seq"], a["action_seq"]) not in delivered]      # handing over is not editing
    pending, eps = {}, []
    for a in sorted(actions, key=lambda x: (x["turn_seq"], x["action_seq"])):
        if a["tool_name"] not in SHELL_TOOLS or not a["target"]:
            continue
        sig = " ".join(a["target"].split()[:2])
        if not sig:
            continue
        key = (a["turn_seq"], a["action_seq"])
        if a["ok"] is False:
            pending.setdefault(sig, a)
        elif a["ok"] is True and sig in pending:
            f = pending.pop(sig)
            fk = (f["turn_seq"], f["action_seq"])
            paths = list(dict.fromkeys(x["path"] for x in arts if fk < (x["turn_seq"], x["action_seq"]) < key))
            if paths:
                eps.append({"host": host, "session_id": sid, "cmd_signature": sig,
                            "fail_turn_seq": f["turn_seq"], "fail_action_seq": f["action_seq"],
                            "fix_turn_seq": a["turn_seq"], "fix_action_seq": a["action_seq"],
                            "edited_paths": paths, "error_class": f["error_class"],
                            "narrative_event_id": final_by_turn.get(a["turn_seq"])})
    return eps


class EntityIndex:
    """Exact, case-sensitive literal substring search over canonical names (len >= 4)."""

    def __init__(self, rows):
        self.by_prefix = {}
        for eid, name in rows:
            if name and len(name) >= 4:
                self.by_prefix.setdefault(name[:2], []).append((eid, name))

    def find(self, text):
        hits = {}
        for i in range(len(text) - 3):
            for eid, name in self.by_prefix.get(text[i:i + 2], ()):
                if eid not in hits and text.startswith(name, i):
                    hits[eid] = name
        return hits


def entity_rows(host, sid, turns, artifacts, index):
    paths = {}
    for a in artifacts:
        paths.setdefault(a["turn_seq"], []).append(a["path"])
    rows = []
    for t in turns:
        text = "\n".join(x for x in [t["user_request"], t["final_answer"], *paths.get(t["turn_seq"], [])] if x)
        for eid, name in index.find(text).items():
            rows.append({"host": host, "session_id": sid, "turn_seq": t["turn_seq"], "entity_id": eid,
                         "matched_text": name, "match": "literal"})
    return rows


# ---------------------------------------------------------------- database layer
TURN_COLS = ["host", "session_id", "turn_seq", "ledger_version", "turn_key", "user_request",
             "user_request_event_id", "final_answer", "final_answer_event_id", "started_at", "ended_at",
             "time_quality", "project_path", "project_key", "other_paths", "status", "action_count",
             "error_count", "tools_used", "is_automated", "first_event_id", "last_event_id",
             "event_count", "summary_line"]
ACTION_COLS = ["host", "session_id", "turn_seq", "action_seq", "tool_name", "target", "ok", "exit_code",
               "error_class", "error_head", "input_chars", "output_chars", "duration_ms",
               "call_event_id", "result_event_id"]
ART_COLS = ["host", "session_id", "turn_seq", "action_seq", "path", "op"]
ENT_COLS = ["host", "session_id", "turn_seq", "entity_id", "matched_text", "match"]
FIX_COLS = ["host", "session_id", "cmd_signature", "fail_turn_seq", "fail_action_seq", "fix_turn_seq",
            "fix_action_seq", "edited_paths", "error_class", "narrative_event_id"]
SEL = ("select event_id, seq, source_kind, source_uri, turn_key, event_type, role, occurred_at, time_quality, project_path, "
       "project_key, case when event_type in ('user_message','assistant_message','assistant_final') "
       "then body end as body, tool, is_sidechain, is_automated from ep_events.events "
       "where host=%s and session_id=%s and source_kind=%s and ingested_at <= %s order by " + EVENT_ORDER_SQL)


def _insert(cur, table, cols, rows, schema="ep_events."):
    if not rows:
        return
    from envelope import clean_row
    from psycopg2.extras import execute_values
    cleaned = [clean_row(r)[0] for r in rows]
    execute_values(cur, "insert into %s%s (%s) values %%s" % (schema, table, ",".join(cols)),
                   [tuple(r[c] for c in cols) for r in cleaned], page_size=500)


# Tables written by difference, with the key columns that follow (host, session_id).
KEYED = (("ledger_entities", ENT_COLS, ("turn_seq", "entity_id")),
         ("ledger_artifacts", ART_COLS, ("turn_seq", "action_seq", "path")),
         ("ledger_actions", ACTION_COLS, ("turn_seq", "action_seq")),
         ("work_ledger", TURN_COLS, ("turn_seq",)))


def _replace(cur, table, cols, key, rows, host, sid):
    """Make the session's rows equal to `rows`, touching only those that differ.

    An active session is rebuilt after every turn; deleting and re-inserting all of it was
    the largest source of database writes. The new rows wait in a temporary table, which
    is not write-ahead logged.
    """
    new, names = "new_" + table, ",".join(cols)
    cur.execute("create temp table if not exists %s on commit delete rows as "
                "select %s from ep_events.%s with no data" % (new, names, table))
    cur.execute("delete from %s" % new)
    _insert(cur, new, cols, rows, schema="pg_temp.")
    same = "%s and (%s) is not distinct from (%s)" % (
        " and ".join("n.%s = o.%s" % (k, k) for k in key),
        ",".join("n." + c for c in cols), ",".join("o." + c for c in cols))
    cur.execute("delete from ep_events.%s o where host=%%s and session_id=%%s and not exists "
                "(select 1 from pg_temp.%s n where %s)" % (table, new, same), (host, sid))
    cur.execute("insert into ep_events.%s (%s) select %s from pg_temp.%s n where not exists "
                "(select 1 from ep_events.%s o where o.host=%%s and o.session_id=%%s and %s)"
                % (table, names, names, new, table, same), (host, sid))


def write_session(conn, host, sid, built, ent_rows):
    rows = {"ledger_entities": ent_rows, "ledger_artifacts": built["artifacts"],
            "ledger_actions": built["actions"], "work_ledger": built["turns"]}
    with conn.cursor() as cur:
        for table, cols, key in KEYED:
            _replace(cur, table, cols, key, rows[table], host, sid)
        cur.execute("delete from ep_events.ledger_fix_episodes where host=%s and session_id=%s", (host, sid))
        _insert(cur, "ledger_fix_episodes", FIX_COLS, built["fix_episodes"])
        cur.execute("delete from ep_events.memory_turn_link where host=%s and session_id=%s", (host, sid))
    conn.commit()


def select_sessions(conn, a, as_of):
    with conn.cursor() as cur:
        if a.session:
            host, sid = a.session.split(":", 1)
            cur.execute("select host, session_id, authoritative_source from ep_events.sessions "
                        "where host=%s and session_id=%s", (host, sid))
        elif a.since:
            cur.execute("select s.host, s.session_id, s.authoritative_source from ep_events.sessions s "
                        "where exists (select 1 from ep_events.events e where e.host=s.host and "
                        "e.session_id=s.session_id and e.ingested_at > %s and e.ingested_at <= %s) "
                        "order by 1,2", (a.since, as_of))
        else:
            cur.execute("select host, session_id, authoritative_source from ep_events.sessions order by 1,2")
        return cur.fetchall()


def run_sessions(conn, sessions, as_of):
    import psycopg2.extras
    wt = load_write_tools()
    with conn.cursor() as cur:
        cur.execute("select id, canonical_name from public.entities where bank_id=%s order by id", (BANK,))
        index = EntityIndex(cur.fetchall())
    bad, n = [], 0
    excluded, included, msg_classes = Counter(), 0, Counter()
    with conn.cursor() as cur:
        cur.execute("select session_id, host from ep_events.sessions where authoritative_source <> 'document_replay'")
        native_hosts = {}
        for s_id, h in cur.fetchall():
            native_hosts.setdefault(s_id, set()).add(h)
    # Retention guard (2026-11-24, bin/ep-events-retention.py): a session whose
    # tool rows were archived must not be rebuilt from incomplete events, or the
    # delete-then-insert in write_session would wipe its ledger_actions.
    pruned = {}
    with conn.cursor() as cur:
        cur.execute("select to_regclass('ep_events.pruned_tool_sessions') is not null")
        if cur.fetchone()[0]:
            cur.execute("select host, session_id, tool_events from ep_events.pruned_tool_sessions")
            pruned = {(h, s): n for h, s, n in cur.fetchall()}
    for host, sid, src in sessions:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(SEL, (host, sid, src, as_of))
            events = [dict(r) for r in cur.fetchall()]
        if (host, sid) in pruned and sum(e["event_type"] in ("tool_call", "tool_result") for e in events) < pruned[(host, sid)]:
            excluded["tool_rows_archived"] += 1
            continue
        dup = bool(native_hosts.get(sid, set()) - {host})
        ok, why = session_eligible(host, src, events, dup_other_host=dup)
        if not ok:
            excluded[why] += 1
            continue
        included += 1
        msg_classes.update(count_classes(events))
        try:
            built = build_session(host, sid, events, as_of, wt)
        except Unclassified as ex:
            from collections import Counter as C
            bad.append((host, sid, str(ex), dict(C(e["event_type"] for e in events))))
            continue
        ents = entity_rows(host, sid, built["turns"], built["artifacts"], index)
        write_session(conn, host, sid, built, ents)
        n += 1
    print("sessions written: %d, not written because Unclassified: %d" % (n, len(bad)))
    for b in bad[:20]:
        print("UNCLASSIFIED", *b)
    run_sessions.stats = {"excluded_sessions": {k: excluded.get(k, 0) for k in
                                                ("host_unknown", "no_real_request", "no_assistant",
                                                 "dup_other_host")},
                          "included_sessions": included,
                          "user_msg_classes": {c: msg_classes.get(c, 0) for c in CLASSES}}
    return bad


SOURCE_RANK = {"native_file": 0, "hook_live": 1, "ep_transcript": 2, "document_replay": 3}


def pick_session(cands):
    """cands: list of (host, session_id, authoritative_source, ledger_rows). Fable round-6 order."""
    pool = [c for c in cands if "," not in c[0] and c[0] != "unknown"] or list(cands)
    best = min(SOURCE_RANK.get(c[2], 9) for c in pool)
    pool = [c for c in pool if SOURCE_RANK.get(c[2], 9) == best]
    top = max(c[3] for c in pool)
    pool = [c for c in pool if c[3] == top]
    return min(pool, key=lambda c: c[0])


def link_memories(conn, as_of=None):
    as_of = as_of or datetime.now(timezone.utc)
    with conn.cursor() as cur:
        cur.execute("truncate ep_events.memory_turn_link")
        cur.execute("select l.host, l.session_id, s.authoritative_source, l.n from "
                    "(select host, session_id, count(*) n from ep_events.work_ledger group by 1,2) l "
                    "join ep_events.sessions s on s.host=l.host and s.session_id=l.session_id order by 1,2,3")
        by_sid = {}
        for h, sid, src, n in cur.fetchall():
            by_sid.setdefault(sid, []).append((h, sid, src, n))
        cur.execute(
            "select m.id, m.document_id, d.retain_params->'metadata'->'session_ids', m.metadata->>'source_quote' "
            "from public.memory_units m join public.documents d on d.id=m.document_id and d.bank_id=m.bank_id "
            "where m.bank_id=%s and m.document_id is not null and m.created_at <= %s and d.created_at <= %s "
            "order by m.id", (BANK, as_of, as_of))
        mems = cur.fetchall()
    groups, picked, missing = {}, 0, 0
    for mid, doc, sids, quote in mems:
        if sids is None:
            continue
        ids = sids if isinstance(sids, list) else [sids]
        cands = next((by_sid[x] for x in ids if x in by_sid), None)
        if not cands:
            missing += 1
            continue
        if len(cands) > 1:
            picked += 1
        c = pick_session(cands)
        groups.setdefault((c[0], c[1]), []).append((mid, doc, quote))
    rows = []
    for (h, s), items in groups.items():
        with conn.cursor() as cur:
            cur.execute("select turn_seq, user_request, final_answer from ep_events.work_ledger "
                        "where host=%s and session_id=%s order by turn_seq", (h, s))
            turns = cur.fetchall()
        for mid, doc, quote in items:
            seq = None
            if quote:
                seq = next((t for t, u, f in turns if (u and quote in u) or (f and quote in f)), None)
            rows.append({"memory_id": mid, "document_id": doc, "host": h, "session_id": s, "turn_seq": seq,
                         "link_quality": "turn" if seq is not None else "session"})
    with conn.cursor() as cur:
        _insert(cur, "memory_turn_link", ["memory_id", "document_id", "host", "session_id", "turn_seq",
                                          "link_quality"], rows)
    conn.commit()
    print("memory links written: %d, picked among multi-host session ids: %d, no session found (not written): %d"
          % (len(rows), picked, missing))


def parse_as_of(text):
    if not text:
        return datetime.now(timezone.utc)
    d = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild-all", action="store_true")
    ap.add_argument("--session")
    ap.add_argument("--since")
    ap.add_argument("--link-memories", action="store_true")
    ap.add_argument("--as-of")
    a = ap.parse_args(argv)
    as_of = parse_as_of(a.as_of)
    import envelope
    conn = envelope.connect()
    if a.link_memories and not (a.rebuild_all or a.session or a.since):
        link_memories(conn, as_of)
        return 0
    if not (a.rebuild_all or a.session or a.since):
        ap.error("choose --rebuild-all, --session, --since or --link-memories")
    if a.rebuild_all:
        with conn.cursor() as cur:
            cur.execute("truncate " + ",".join("ep_events." + t for t in LEDGER_TABLES))
        conn.commit()
    bad = run_sessions(conn, select_sessions(conn, a, as_of), as_of)
    if a.rebuild_all:
        import json
        print(json.dumps(run_sessions.stats))
    if a.rebuild_all or a.link_memories:
        link_memories(conn, as_of)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
