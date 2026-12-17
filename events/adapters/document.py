"""Document-original-text translator. Reads public.documents only (SELECT)."""
import json
import os
import re
from datetime import datetime

from adapters._common import clean_user_text, count, new_stats
from adapters.codex import CODEX_GENERATED_PREFIXES, CODEX_GENERATED_TAGS
from adapters.ep_transcript import classify_line

BANK = os.environ.get("EVOLVING_PROFILE_BANK_ID", "default")
_PREFIX = re.compile(r"^(user|assistant)\s*[:：]", re.IGNORECASE | re.MULTILINE)
_ID_TAIL = re.compile(r"[-_:][0-9a-f]{6,}.*$")


def doc_prefix(doc_id, source_document_id):
    return _ID_TAIL.sub("", source_document_id or doc_id) or "unknown"


def _shape(text):
    try:
        obj = json.loads(text)
    except ValueError:
        return ("role_prefixed" if _PREFIX.search(text) else "other"), None
    if isinstance(obj, list):
        return "json_list", obj
    if isinstance(obj, dict):
        return "json_obj", obj
    return "other", None


def _split_prefixed(text):
    matches = list(_PREFIX.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        yield m.group(1).lower(), text[m.end():end].strip()


def _keys(x):
    return ",".join(sorted(x.keys())) if isinstance(x, dict) else type(x).__name__


def _expand(obj):
    """Return ([(outer, inner|None, dict)], n_outer, problem|None)."""
    if not obj:
        return [], 0, None
    lists = [isinstance(e, list) for e in obj]
    if any(lists) and not all(lists):
        return None, 0, "outer_mixed_list_and_other(types=%s)" % ",".join(sorted({type(e).__name__ for e in obj}))
    items = []
    if all(lists):
        for o, inner in enumerate(obj):
            for i, el in enumerate(inner):
                if isinstance(el, list):
                    return None, 0, "nested_deeper_than_one"
                if not isinstance(el, dict):
                    return None, 0, "inner_not_dict(type=%s)" % type(el).__name__
                items.append((o, i, el))
        return items, len(obj), None
    for o, el in enumerate(obj):
        if not isinstance(el, dict):
            return None, 0, "element_not_dict(type=%s)" % type(el).__name__
        items.append((o, None, el))
    return items, 1, None


def _content_events(role, content):
    """Yield (event_type, row_role, body, tool) for one message; content may be a block list."""
    if isinstance(content, list):
        texts, results, unknown = [], [], set()
        for b in content:
            bt = b.get("type") if isinstance(b, dict) else None
            if bt == "text" and isinstance(b.get("text"), str):
                texts.append(b["text"])
            elif bt == "tool_result":
                results.append(len(json.dumps(b, ensure_ascii=False)))
            else:
                unknown.add(str(bt))
        if unknown:
            raise ValueError("block=" + ",".join(sorted(unknown)))
        if texts:
            res = classify_line(role, "".join(texts))
            if res is None:
                raise ValueError("role=%s" % role)
            yield res
        if results:
            yield "tool_result", "tool", None, {"output_chars": sum(results), "ok": None}
        return
    res = classify_line(role, content)
    if res is None:
        raise ValueError("role=%s" % role)
    yield res


def _ts(el):
    t = el.get("timestamp")
    if isinstance(t, str):
        try:
            return datetime.fromisoformat(t.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def parse(conn, since_id=None, stats=None):
    stats = new_stats(stats)
    sql = ("SELECT id, original_text, created_at, "
           "retain_params->'metadata'->'session_ids'->>0, "
           "retain_params->'metadata'->>'origin_agent', "
           "retain_params->'metadata'->>'project', "
           "retain_params->'metadata'->>'source_document_id' "
           "FROM public.documents WHERE bank_id=%s")
    args = [BANK]
    if since_id:
        sql += " AND id > %s"
        args.append(since_id)
    sql += " ORDER BY id"
    cur = conn.cursor(name="wp204_docs", withhold=True)
    cur.itersize = 50
    cur.execute(sql, args)
    for doc_id, text, created_at, sid, host, project, src_id in cur:
        stats["lines_read"] += 1
        text = text or ""
        prefix = doc_prefix(doc_id, src_id)
        shape, obj = _shape(text)
        # items: (outer, inner, role, content, ts, tool_override)
        items = []
        n_outer = 1
        problem = None
        if shape == "json_list":
            exp, n_outer, problem = _expand(obj)
            if problem is None:
                for o, i, el in exp:
                    if "role" not in el or "content" not in el:
                        problem = "missing_role_or_content(keys=%s)" % _keys(el)
                        break
                    items.append((o, i, el["role"], el["content"], _ts(el), None))
        elif shape == "role_prefixed":
            items = [(0, None, r, c, None, None) for r, c in _split_prefixed(text)]
        else:
            items = [(0, None, "user", text, None, {"unsplit": True})]
        events = []
        if problem is None:
            for o, i, role, content, ts, tool in items:
                if tool is not None:
                    events.append((o, i, ts, ("user_message", "user", text, tool)))
                    continue
                try:
                    for ev in _content_events(role, content):
                        events.append((o, i, ts, ev))
                except ValueError as exc:
                    problem = str(exc)
                    break
        if problem is not None:
            count(stats["unmapped"], "document/%s:%s" % (prefix, problem))
            continue
        seq = 0
        seen_keys = set()
        for o, i, ts, (et, rrole, body, tool) in events:
            seq += 1
            key = "%s:%s" % (doc_id, o if i is None else "%s.%s" % (o, i))
            if i is None:
                key = "%s:%s" % (doc_id, seq)
            if key in seen_keys:
                key = "%s:%s" % (key, seq)
            seen_keys.add(key)
            # seq and key are fixed above on purpose: dropping a row must not shift the ids of the later rows.
            automated = False
            if et == "user_message":
                if isinstance(tool, dict) and tool.get("unsplit") is True:
                    automated = True      # whole document text, role unknown: nobody can say the user wrote it
                else:
                    body, generated = clean_user_text(body, "document", stats, CODEX_GENERATED_TAGS, CODEX_GENERATED_PREFIXES)
                    if body is None:
                        continue
                    automated = bool(generated)
            if n_outer > 1:
                session = "%s#%s" % (doc_id, o)
            else:
                session = sid or doc_id
            row = {
                "host": host or "unknown", "source_kind": "document_replay",
                "time_quality": "native" if ts else "doc_created",
                "session_id": session, "seq": seq, "turn_key": None,
                "event_type": et, "role": rrole, "occurred_at": ts or created_at,
                "project_path": project, "body": body or None, "tool": tool,
                "is_sidechain": False, "source_uri": "documents:" + doc_id, "source_locator": key,
                "native_key": key,
            }
            if automated:
                row["is_automated"] = True
            yield row
    cur.close()
