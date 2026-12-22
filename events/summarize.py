"""WP-211 layered summary generator (session -> day -> week -> project).

Inputs are read only from ep_events.work_ledger / ledger_actions / ledger_artifacts / sessions / summaries.
The only table this program writes is ep_events.summaries; bodies are Markdown files under summaries/ (own git repo).
`--dry-run` never calls the model and never writes anything. The fix-episode table is not used (not yet accepted).
"""
import argparse
import dataclasses  # noqa: F401  (kept for readers; LlmConfig is a dict subclass)
import hashlib
import json
import math
import os
import re
import concurrent.futures as cf
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":  # EP 自有开关文件（<状态根>/config/switches.env）：环境里没有的开关从这里补
    try:
        import ep_switch_loader
        ep_switch_loader.apply()
    except Exception:
        pass
_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# In the source tree guidance/ is a sibling; in an installed state root events/ sits beside runtime/.
_GUIDANCE_SRC = os.environ.get("EVOLVING_PROFILE_GUIDANCE_SRC") or next(
    (path for path in (os.path.join(_PARENT, "guidance"), os.path.join(_PARENT, "runtime", "guidance")) if os.path.isdir(path)),
    os.path.join(_PARENT, "guidance"))
if _GUIDANCE_SRC not in sys.path:
    sys.path.insert(0, _GUIDANCE_SRC)
from llm_budget_guard import BudgetPaused, call_model, chat_completions_url  # noqa: E402

TZ = ZoneInfo("Asia/Shanghai")
ENV_FILE = os.path.expanduser("~/.evolving-profile/profiles/evolving-profile-api.env")
SUMMARY_ROOT = os.path.expanduser("~/.evolving-profile/summaries")
PROMPT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts")
PROMPT_VERSION = "WP-211-v2"  # v2: session summaries name the project (W4)
LEVELS = ["session", "day", "week", "project"]
INPUT_LIMIT = 24000
REQUEST_CHARS, ANSWER_CHARS, MAX_PATHS = 800, 1500, 10
QUIET_MINUTES = 20
MIN_RATIO = 0.9
REBUILD_MERGES, REBUILD_DAYS = 20, 30
USER_SECTION = "## 用户确认"
LOW_FIDELITY = ("ep_transcript", "document_replay")
QUALITY_RANK = {"native": 0, "hook": 1, "doc_created": 2, "unknown": 3}
PER_TURN_OVERHEAD = 200  # estimate only: id line, status line, counters
# WP-212A: model calls run in parallel, but the write-to-disk / git commit / upsert step is serialized,
# because all summaries share one git repository (concurrent `git add`/`commit` fail on index.lock).
_WRITE_LOCK = threading.Lock()
SESSION_WORKERS = 4
THROTTLE_MARKERS = ("HTTPError", "TimeoutError", "URLError", "timed out")  # call_llm masks the status code


class Blocked(Exception):
    """Spec cannot be followed as written (provider or config); stop instead of guessing."""


# ------------------------------------------------------------------ LLM config (values never printed)
class LlmConfig(dict):
    def __repr__(self):
        return "LlmConfig(model=%r, provider=%r, base_url=<hidden>, token=<hidden>)" % (self.get("model"), self.get("provider"))

    __str__ = __repr__


_ENV_KEYS = {"EVOLVING_PROFILE_API_LLM_BASE_URL": "base_url", "EVOLVING_PROFILE_API_LLM_" + "API_" + "KEY": "token",
             "EVOLVING_PROFILE_API_LLM_MODEL": "model", "EVOLVING_PROFILE_API_LLM_PROVIDER": "provider"}


def load_llm_config(path=ENV_FILE):
    cfg = LlmConfig()
    with open(path) as fh:
        for line in fh:
            name, sep, val = line.rstrip("\n").partition("=")
            if sep and name in _ENV_KEYS:
                cfg[_ENV_KEYS[name]] = val.strip().strip("'\"")
    return cfg


def check_provider(cfg):
    if (cfg.get("provider") or "").lower() != "openai":
        raise Blocked("FACT-4 provider is not OpenAI-compatible")


def require_config(cfg):
    missing = [k for k in ("base_url", "token", "model") if not cfg.get(k)]
    if missing:
        raise Blocked("missing config items: " + ",".join(missing))
    check_provider(cfg)


def build_request(cfg, system, user):
    url = chat_completions_url(cfg["base_url"])
    body = json.dumps({"model": cfg["model"], "temperature": 0,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
                      ensure_ascii=False).encode()
    # CDN-fronted LLM gateways reject urllib's default User-Agent (403/1010).
    return url, {"Content-Type": "application/json", "Authorization": "Bearer " + cfg["token"],
                 "User-Agent": "evolving-profile/1.0"}, body


class LlmCallError(RuntimeError):
    """Model call failed. `category` is one of budget/timeout/network/http_<code>; `retryable` says whether a later run may succeed.
    The message never contains the URL, headers or credentials."""

    def __init__(self, category, retryable, status=None):
        super().__init__("llm call failed: %s" % category)
        self.category, self.retryable, self.status = category, retryable, status


def classify_llm_error(exc):
    """(category, retryable, status) for an exception raised around call_model. 403/401/400/404 are not retryable
    (gateway rejection, bad credentials or request); 408/429/5xx, timeouts and network errors are."""
    status = getattr(exc, "code", None)
    if isinstance(status, int):
        return "http_%d" % status, status in (408, 425, 429) or status >= 500, status
    name = type(exc).__name__
    if "Timeout" in name or "timed out" in str(exc):
        return "timeout", True, None
    if name in ("URLError", "ConnectionError", "ConnectionResetError", "RemoteDisconnected", "OSError"):
        return "network", True, None
    return "error_" + name, False, None


def call_llm(cfg, system, user, timeout=300):
    url, headers, body = build_request(cfg, system, user)
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with call_model(req, timeout=timeout, caller="events.summarize", priority="background") as resp:
            return json.loads(resp.read())["choices"][0]["message"]["content"]
    except BudgetPaused:
        raise  # a paused budget is not a failure: callers stop cleanly and resume next run
    except Exception as e:  # never echo request headers or url
        raise LlmCallError(*classify_llm_error(e)) from None


# ------------------------------------------------------------------ pure helpers
def trunc(s, n):
    return (s or "")[:n]


def sid8(session_id):
    return (session_id or "")[:8]


def turn_marker(host, session_id, seq):
    return "T:%s/%s/%s" % (host, sid8(session_id), seq)


def turn_block(host, session_id, row):
    """Return (marker id, text) for one turn of a session input."""
    mk = turn_marker(host, session_id, row["turn_seq"])
    lines = ["[%s] 回合 %s | status=%s | actions=%s | errors=%s" % (
        mk, row["turn_seq"], row.get("status"), row.get("action_count", 0), row.get("error_count", 0))]
    if row.get("source") in LOW_FIDELITY:
        lines.append("来源不完整（低保真来源 %s，请求或回答可能缺失或被工具输出冒充）" % row["source"])
    lines.append("请求: " + trunc(row.get("user_request"), REQUEST_CHARS))
    lines.append("最终回答: " + trunc(row.get("final_answer"), ANSWER_CHARS))
    paths = (row.get("paths") or [])[:MAX_PATHS]
    if paths:
        lines.append("产物: " + "; ".join(paths))
    return mk, "\n".join(lines)


def input_hash(items):
    parts = sorted("%s:%s" % (it[0], hashlib.sha256(it[1].encode()).hexdigest()) for it in items)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def plan_batches(items, limit=INPUT_LIMIT, group_key=None):
    """Greedy packing under `limit` chars. With group_key, each group is batched on its own (e.g. per ISO week)."""
    def pack(seq):
        out, cur, size = [], [], 0
        for it in seq:
            n = len(it[1])
            if cur and size + n > limit:
                out.append(cur)
                cur, size = [], 0
            cur.append(it)
            size += n
        if cur:
            out.append(cur)
        return out
    if group_key is None:
        return pack(items)
    groups, order = {}, []
    for it in items:
        g = group_key(it)
        if g not in groups:
            groups[g] = []
            order.append(g)
        groups[g].append(it)
    return [b for g in order for b in pack(groups[g])]


def estimate_calls(chars, limit=INPUT_LIMIT):
    if chars <= limit:
        return 1
    return math.ceil(chars / limit) + 1


def worst_quality(quals):
    return max(quals, key=lambda q: QUALITY_RANK.get(q, 3)) if quals else "unknown"


def needs_rebuild(fm, now):
    """True when a full rebuild is due: 20 merges or 30 days since the last full build."""
    if not fm:
        return False
    try:
        if int(fm.get("merges_since_rebuild", 0)) >= REBUILD_MERGES:
            return True
        last = datetime.fromisoformat(str(fm["last_rebuild"])[:10]).replace(tzinfo=timezone.utc)
        return (now - last).days >= REBUILD_DAYS
    except (KeyError, ValueError):
        return False


def render_front_matter(d):
    lines = ["---"]
    for k, v in d.items():
        if isinstance(v, dict):
            v = ",".join("%s=%s" % kv for kv in sorted(v.items()))
        elif isinstance(v, (list, tuple)):
            v = ",".join(str(x) for x in v)
        lines.append("%s: %s" % (k, v))
    lines.append("---")
    return "\n".join(lines) + "\n"


def split_front_matter(text):
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end >= 0:
            return text[4:end], text[end + 5:]
    return "", text


def read_front_matter(text):
    head, _ = split_front_matter(text)
    out = {}
    for line in head.splitlines():
        k, sep, v = line.partition(": ")
        if sep:
            out[k] = v
    return out


# ------------------------------------------------------------------ marker validation
_MARK = re.compile(r"\[([TS]):([^\[\]]+)\]")
_TAIL = re.compile(r"(?:\[[TS]:[^\[\]]+\])+\s*$")
_TLINE = re.compile(r"^\s*(?:(?:[-*\u2022]|\d+[.)])\s+)?T:(\d+)\|")


def extract_markers(line):
    return {"%s:%s" % m for m in _MARK.findall(line)}


def validate(text, allowed):
    """Drop bullets without a trailing source marker that exists in `allowed`. T:n|... lines are checked on n."""
    kept, total, ok = [], 0, 0
    turn_nums = {i.rsplit("/", 1)[-1] for i in allowed if i.startswith("T:")}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            kept.append(line)
            continue
        m = _TLINE.match(line)
        if m:
            if m.group(1) in turn_nums:
                kept.append(line)
            continue
        if re.fullmatch(r"[-*]\s*无", s):
            kept.append(line)
            continue
        total += 1
        marks = extract_markers(line)
        if _TAIL.search(s) and marks and marks <= allowed:
            ok += 1
            kept.append(line)
    return {"text": "\n".join(kept), "total": total, "ok": ok, "dropped": total - ok,
            "ratio": (ok / total) if total else 0.0}


# ------------------------------------------------------------------ git (summaries/ only)
def _git(root, *a, check=True):
    r = subprocess.run(["git", "-C", root, "-c", "user.name=ep-summarize", "-c", "user.email=ep-summarize@localhost",
                        "-c", "commit.gpgsign=false", *a], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("git " + a[0] + " failed")
    return r.stdout


def git_init(root):
    os.makedirs(root, exist_ok=True)
    if not os.path.isdir(os.path.join(root, ".git")):
        _git(root, "init", "-q")


def user_edited_lines(root, rel_path):
    """Lines in the current file that the program did not write: differ from the last `summary:` commit,
    plus everything already under the 用户确认 section. Front matter is ignored."""
    full = os.path.join(root, rel_path)
    if not os.path.exists(full):
        return []
    _, body = split_front_matter(open(full, encoding="utf-8").read())
    lines = [l for l in body.splitlines()]
    in_user, user_section = False, []
    for l in lines:
        if l.strip() == USER_SECTION:
            in_user = True
            continue
        if in_user and l.startswith("#"):
            in_user = False
        if in_user and l.strip():
            user_section.append(l)
    prog_lines = None
    for row in _git(root, "log", "--format=%H%x09%s", "--", rel_path, check=False).splitlines():
        h, _, subj = row.partition("\t")
        if subj.startswith("summary:"):
            prog_lines = set(split_front_matter(_git(root, "show", "%s:%s" % (h, rel_path), check=False))[1].splitlines())
            break
    extra = []
    if prog_lines is not None:
        extra = [l for l in lines if l.strip() and l not in prog_lines and not l.startswith("#") and l not in user_section]
    seen, out = set(), []
    for l in user_section + extra:
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out


# ------------------------------------------------------------------ generation core (model injected)
def _marker_ids(items):
    ids = {i for i, _ in items if i.startswith(("T:", "S:"))}
    for i, t in items:
        if i.startswith(("I:", "P:")):
            ids |= extract_markers(t)
    return ids


def _user_msg(items, user_lines):
    parts = ["### %s\n%s" % (i, t) for i, t in items]
    if user_lines:
        parts.append(USER_SECTION + "（以下行必须原样保留）\n" + "\n".join(user_lines))
    return "材料：\n\n" + "\n\n".join(parts)


def _reduce(items, llm, system, user_lines, group_key, stats):
    batches = plan_batches(items, INPUT_LIMIT, group_key)
    if len(batches) == 1:
        stats["calls"] += 1
        return llm(system, _user_msg(items, user_lines))
    inter = []
    for b in batches:
        stats["calls"] += 1
        inter.append(validate(llm(system, _user_msg(b, [])), _marker_ids(b))["text"])
    stats["layers"] += 1
    new_items = [("I:%d" % n, t) for n, t in enumerate(inter)]
    if len(new_items) >= len(items):  # cannot shrink further: force one call
        stats["calls"] += 1
        return llm(system, _user_msg(new_items, user_lines))
    return _reduce(new_items, llm, system, user_lines, None, stats)


_PROJECT_LINE = re.compile(r"^##\s*项目\s*[:：]\s*(.+?)\s*$", re.M)


def _summary_project(text):
    m = _PROJECT_LINE.search(text or "")
    if not m:
        return []
    name = m.group(1).strip().strip("「」\"'")
    if not name or "未归属" in name or len(name) > 60:
        return []
    return [name]


def generate(level, key, items, *, llm, store, root, rel_path, prompt, prompt_version, model, header,
             period, project_keys, now, all_items=None, group_key=None, prev_text=None):
    row = store.get(level, key)
    full = os.path.join(root, rel_path)
    prev_fm = read_front_matter(open(full, encoding="utf-8").read()) if os.path.exists(full) else {}
    rebuild = level == "project" and bool(prev_fm) and needs_rebuild(prev_fm, now) and all_items is not None
    work_items = list(all_items) if rebuild else list(items)
    if prev_text and not rebuild:
        work_items = [("P:previous", prev_text)] + work_items
    user_lines = user_edited_lines(root, rel_path)
    hash_items = work_items + [("U:%d" % n, l) for n, l in enumerate(user_lines)]
    h = input_hash(hash_items)
    # The database keeps only path and hash: a page whose file is gone (restore, cleanup) must be written again.
    unchanged = row and row.get("status") in ("ok", "rebuilt") and row.get("input_hash") == h and os.path.exists(full)
    if unchanged or (row and row.get("status") == "rejected"):
        return {"action": "skipped", "calls": 0}  # rejected rows are never retried (user decision, WP-212B)
    stats = {"calls": 0, "layers": 1}
    out = _reduce(work_items, llm, prompt, user_lines, group_key, stats)
    v = validate(out, _marker_ids(work_items))
    source_ids = sorted(i for i, _ in work_items)
    if v["ratio"] < MIN_RATIO:
        with _WRITE_LOCK:
            store.mark_rejected(level, key, v["ratio"], rel_path, h, source_ids)
        return {"action": "rejected", "ratio": v["ratio"], "calls": stats["calls"], "layers": stats["layers"]}
    body = "\n".join(l for l in v["text"].splitlines() if l.strip() != USER_SECTION).rstrip()
    if level == "session" and not project_keys:
        # W4: sessions without a project directory (most Antigravity work) get the
        # project the summary names, so per-project queries can find them.
        project_keys = _summary_project(body)
    missing = [l for l in user_lines if l.strip() not in {b.strip() for b in body.splitlines()}]
    if user_lines:
        body += "\n\n" + USER_SECTION + "\n" + "\n".join(user_lines)
    elif missing:
        body += "\n"
    version = (row.get("version") or 0) + 1 if row else 1
    fm = {"level": level, "key": key, "version": version, "period": "%s~%s" % period if period[0] != period[1] else period[0],
          **header, "model": model, "prompt_version": prompt_version, "generated_at": now.isoformat(),
          "valid_ratio": round(v["ratio"], 4), "dropped_bullets": v["dropped"]}
    if level == "project":
        if rebuild or not prev_fm:
            fm["merges_since_rebuild"], fm["last_rebuild"] = 0, now.date().isoformat()
        else:
            fm["merges_since_rebuild"] = int(prev_fm.get("merges_since_rebuild", 0)) + 1
            fm["last_rebuild"] = prev_fm.get("last_rebuild", now.date().isoformat())
    with _WRITE_LOCK:  # serialized: disk write, git add/commit, DB upsert
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(render_front_matter(fm) + "\n" + body + "\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "summary: %s %s v%d" % (level, key, version))
        commit = _git(root, "rev-parse", "HEAD").strip()
        store.upsert(level, key, path=rel_path, version=version, input_hash=h, source_ids=source_ids,
                     period_start=period[0], period_end=period[1], project_keys=project_keys, model=model,
                     prompt_version=prompt_version, git_commit=commit, valid_ratio=v["ratio"],
                     status="rebuilt" if rebuild else "ok", generated_at=now)
    return {"action": "written", "ratio": v["ratio"], "calls": stats["calls"], "layers": stats["layers"], "version": version}


# ------------------------------------------------------------------ SQL (read-only on the ledger)
SQL_SESSION_TURNS = (
    "SELECT w.turn_seq, w.user_request, w.final_answer, w.status, w.action_count, w.error_count, w.started_at, "
    "w.project_key, ss.authoritative_source FROM ep_events.work_ledger w "
    "LEFT JOIN ep_events.sessions ss ON ss.host = w.host AND ss.session_id = w.session_id "
    "WHERE w.host = %s AND w.session_id = %s AND NOT w.is_automated ORDER BY w.turn_seq")
SQL_SESSION_ARTIFACTS = (
    "SELECT a.turn_seq, a.path FROM ep_events.ledger_artifacts a WHERE a.host = %s AND a.session_id = %s "
    "ORDER BY a.turn_seq, a.action_seq")

_SCOPE_WHERE = {"session": "w.host = %s AND w.session_id = %s",
                "range": "w.started_at >= %s AND w.started_at < %s",
                "project": "w.project_key = %s"}
_JOIN_S = " LEFT JOIN ep_events.sessions ss ON ss.host = w.host AND ss.session_id = w.session_id"


def header_sql(kind, scope):
    """Header statistics, same口径 as the inventory tool: turns/sessions exclude automated turns,
    artifacts are NOT filtered by is_automated."""
    where = _SCOPE_WHERE[scope]
    if kind == "turns":
        return ("SELECT count(*), count(DISTINCT (w.host, w.session_id)), "
                "count(*) FILTER (WHERE w.status IN ('failed','aborted')), "
                "count(DISTINCT (w.host, w.session_id)) FILTER (WHERE ss.authoritative_source IN ('ep_transcript','document_replay')) "
                "FROM ep_events.work_ledger w" + _JOIN_S + " WHERE NOT w.is_automated AND " + where)
    if kind == "by_host":
        return ("SELECT w.host, count(*) FROM ep_events.work_ledger w WHERE NOT w.is_automated AND " + where +
                " GROUP BY w.host ORDER BY w.host")
    if kind == "quality":
        return ("SELECT DISTINCT w.time_quality FROM ep_events.work_ledger w WHERE NOT w.is_automated AND " + where)
    if kind == "artifacts":
        return ("SELECT count(*) FROM ep_events.ledger_artifacts a JOIN ep_events.work_ledger w ON w.host = a.host "
                "AND w.session_id = a.session_id AND w.turn_seq = a.turn_seq WHERE " + where)
    if kind == "automated":
        return "SELECT count(*) FROM ep_events.work_ledger w WHERE w.is_automated AND " + where
    raise ValueError(kind)


def fetch_header(cur, scope, params):
    cur.execute(header_sql("turns", scope), params)
    turns, sessions, bad, incomplete = cur.fetchone()
    cur.execute(header_sql("by_host", scope), params)
    by_host = {h: n for h, n in cur.fetchall()}
    cur.execute(header_sql("quality", scope), params)
    quals = [r[0] or "unknown" for r in cur.fetchall()]
    cur.execute(header_sql("artifacts", scope), params)
    arts = cur.fetchone()[0]
    out = {"turns": turns, "sessions": sessions, "by_host": by_host, "artifacts": arts, "failed_or_aborted": bad,
           "worst_time_quality": worst_quality(quals), "source_incomplete_sessions": incomplete}
    return out


def _open_readonly():
    import envelope
    conn = envelope.connect()
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
    return conn


def _bounds(since, until):
    def p(s, default):
        if not s:
            return default
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=TZ)
    return p(since, datetime(2000, 1, 1, tzinfo=TZ)), p(until, datetime(2100, 1, 1, tzinfo=TZ))


# 评测与探针会话在一次性目录里跑，账本没有标成自动会话；写纪要只会花额度、混进历史检索（与 summarize_pending 一致）
REAL_WORK_SQL = "coalesce(w.project_path,'') !~ '(^|/)ep-recall-(eval|grade)-|probe-workspace' "


def dry_run_candidates(level, since, until, key, now):
    """Read-only: what would be generated, with input-size estimates. Never calls the model."""
    t0, t1 = _bounds(since, until)
    conn = _open_readonly()
    try:
        cur = conn.cursor()
        if level == "session":
            cur.execute(
                "SELECT w.host, w.session_id, count(*), sum(least(coalesce(length(w.user_request),0), %s) + "
                "least(coalesce(length(w.final_answer),0), %s) + %s) FROM ep_events.work_ledger w "
                "LEFT JOIN ep_events.sessions ss ON ss.host = w.host AND ss.session_id = w.session_id "
                "WHERE NOT w.is_automated AND w.started_at >= %s AND w.started_at < %s "
                "AND " + REAL_WORK_SQL +
                "AND (%s::text IS NULL OR w.host || ':' || w.session_id = %s OR w.session_id LIKE %s || '%%') "
                "GROUP BY w.host, w.session_id "
                "HAVING max(coalesce(ss.last_at, w.ended_at, w.started_at)) < %s ORDER BY min(w.started_at)",
                (REQUEST_CHARS, ANSWER_CHARS, PER_TURN_OVERHEAD, t0, t1, key, key, key,
                 now - timedelta(minutes=QUIET_MINUTES)))
            return [{"key": "%s:%s" % (h, s), "turns": n, "chars": int(c or 0)} for h, s, n, c in cur.fetchall()]
        cur.execute(
            "SELECT (w.started_at AT TIME ZONE 'Asia/Shanghai')::date, count(*), count(DISTINCT (w.host, w.session_id)), "
            "min(w.project_key) FROM ep_events.work_ledger w WHERE NOT w.is_automated AND w.started_at >= %s "
            "AND w.started_at < %s AND " + REAL_WORK_SQL + "GROUP BY 1 ORDER BY 1", (t0, t1))
        days = cur.fetchall()
        if level == "day":
            return [{"key": str(d), "turns": n, "chars": None} for d, n, _s, _p in days if not key or key == str(d)]
        if level == "week":
            weeks = {}
            for d, n, _s, _p in days:
                y, w, _ = d.isocalendar()
                k = "%d-W%02d" % (y, w)
                weeks[k] = weeks.get(k, 0) + n
            return [{"key": k, "turns": n, "chars": None} for k, n in weeks.items() if not key or key == k]
        cur.execute(
            "SELECT w.project_key, count(*) FROM ep_events.work_ledger w WHERE NOT w.is_automated AND coalesce(w.project_key,'') <> '' "
            "AND " + REAL_WORK_SQL +
            "AND w.started_at >= %s AND w.started_at < %s AND (%s::text IS NULL OR w.project_key = %s) "
            "GROUP BY 1 ORDER BY 1", (t0, t1, key, key))
        return [{"key": k, "turns": n, "chars": None} for k, n in cur.fetchall()]
    finally:
        conn.rollback()
        conn.close()


def format_dry_run(level, rows, cfg, since, until):
    noun = {"session": "会话数", "day": "日数", "week": "周数", "project": "项目数"}[level]
    known = [r["chars"] for r in rows if r["chars"] is not None]
    unknown = sum(1 for r in rows if r["chars"] is None)
    calls = sum(estimate_calls(c) for c in known) + unknown
    cfg_ok = bool(cfg) and all(cfg.get(k) for k in ("base_url", "token", "model")) and (cfg.get("provider") or "").lower() == "openai"
    lines = ["干跑 level=%s since=%s until=%s（不调用模型，不写文件）" % (level, since, until),
            "%s: %d" % (noun, len(rows)),
            "回合数: %d" % sum(r["turns"] for r in rows),
            "输入字符数: %s" % (sum(known) if not unknown else "%d（另有 %d 个对象依赖下层摘要，字符数未知）" % (sum(known), unknown)),
            "估算调用次数: %d%s" % (calls, "（下限）" if unknown else ""),
            "模型配置: %s（仅检查是否存在，不显示取值）" % ("齐全且提供方为 openai 兼容" if cfg_ok else "缺失或提供方不兼容")]
    if cfg:
        lines.append("模型名: %s" % cfg.get("model"))
    return "\n".join(lines)


# ------------------------------------------------------------------ real run (never exercised by WP-211)
class DbStore:
    def __init__(self, conn):
        self.conn = conn

    def get(self, level, key):
        cur = self.conn.cursor()
        cur.execute("SELECT version, input_hash, status, generated_at, project_keys FROM ep_events.summaries "
                    "WHERE level = %s AND key = %s", (level, key))
        r = cur.fetchone()
        return dict(zip(("version", "input_hash", "status", "generated_at", "project_keys"), r)) if r else None

    def upsert(self, level, key, **f):
        cols = list(f)
        cur = self.conn.cursor()
        cur.execute("INSERT INTO ep_events.summaries (level, key, " + ", ".join(cols) + ") VALUES (%s, %s, " +
                    ", ".join(["%s"] * len(cols)) + ") ON CONFLICT (level, key) DO UPDATE SET " +
                    ", ".join("%s = EXCLUDED.%s" % (c, c) for c in cols), [level, key] + [f[c] for c in cols])
        self.conn.commit()

    def rows(self, level):
        """某层全部纪要行（读 summaries 表；汇总层按路径取下层文档，不扫目录）。"""
        cur = self.conn.cursor()
        cur.execute("SELECT key, path, status, period_start, period_end, project_keys FROM ep_events.summaries WHERE level = %s "
                    "AND status IN ('ok', 'rebuilt', 'schema_incomplete')", (level,))
        return [dict(zip(("key", "path", "status", "period_start", "period_end", "project_keys"), r)) for r in cur.fetchall()]

    def mark_rejected(self, level, key, ratio, path, h, source_ids):
        cur = self.conn.cursor()
        cur.execute("INSERT INTO ep_events.summaries (level, key, path, version, input_hash, source_ids, valid_ratio, status) "
                    "VALUES (%s, %s, %s, 0, %s, %s, %s, 'rejected') ON CONFLICT (level, key) DO UPDATE SET "
                    "status = 'rejected', valid_ratio = EXCLUDED.valid_ratio, generated_at = now()",
                    (level, key, path, h, source_ids, ratio))
        self.conn.commit()


def _read_prompt(level):
    with open(os.path.join(PROMPT_DIR, level + ".txt"), encoding="utf-8") as fh:
        return fh.read()


def release_before_call(conn, llm):
    """Wrap llm so the connection holds no open transaction while the model is called.

    A read leaves the connection "idle in transaction"; the database ends such a connection after its
    idle-in-transaction timeout, and a model call on a long session takes longer than that. The write
    that follows then failed, every hour, for exactly the sessions that matter most. Every write in
    this module commits as it goes, so ending the transaction here only releases reads.
    """
    def call(system, user):
        try:
            conn.commit()
        except Exception:  # noqa: BLE001 - a closed or fake connection must not block the model call
            pass
        return llm(system, user)
    return call


def run_session(conn, cfg, store, host, session_id, now, llm=None, hook=None):
    """llm(system, user) -> str 可注入（调度入口用来计词元）；hook(ctx) 在写出成功后调用（如意图抽取），异常不影响纪要。"""
    llm = release_before_call(conn, llm or (lambda s, u: call_llm(cfg, s, u)))
    cur = conn.cursor()
    cur.execute(SQL_SESSION_TURNS, (host, session_id))
    turns = cur.fetchall()
    cur.execute(SQL_SESSION_ARTIFACTS, (host, session_id))
    paths = {}
    for seq, p in cur.fetchall():
        paths.setdefault(seq, []).append(p)
    items, projects, turn_times = [], set(), {}
    for seq, req, ans, status, na, ne, started, pk, src in turns:
        mk, text = turn_block(host, session_id, {"turn_seq": seq, "user_request": req, "final_answer": ans, "status": status,
                                                 "action_count": na, "error_count": ne, "paths": paths.get(seq, []), "source": src})
        items.append((mk, text))
        turn_times[mk] = started
        if pk:
            projects.add(pk)
    if not items:
        return {"action": "skipped", "calls": 0}
    header = fetch_header(cur, "session", (host, session_id))
    first = turns[0][6].astimezone(TZ)
    sid_hash = hashlib.sha1((session_id or "").encode("utf-8")).hexdigest()[:8]
    rel = "session/%s/%s-%s-%s.md" % (first.strftime("%Y-%m"), host, sid8(session_id), sid_hash)
    d0, d1 = first.date().isoformat(), turns[-1][6].astimezone(TZ).date().isoformat()
    if os.environ.get("EP_EPISODE_SIX_COLUMN", "0").strip().lower() in ("1", "true", "on", "yes"):
        import episode_six  # M4 G1/G2: 六栏纪要（默认关）
        res = episode_six.generate_six(
            key="%s:%s" % (host, session_id), items=items, llm=llm, store=store,
            root=SUMMARY_ROOT, rel_path=rel, model=cfg["model"], header=header, period=(d0, d1),
            project_keys=sorted(projects), now=now, ref=__import__("episode_schema").turn_ref(turn_times, turns[-1][6]))
        return _after_session(res, hook, host, session_id, items, rel, now, turn_times, turns[-1][6], sorted(projects))
    res = generate("session", "%s:%s" % (host, session_id), items,
                    llm=llm, store=store, root=SUMMARY_ROOT, rel_path=rel,
                    prompt=_read_prompt("session"), prompt_version=PROMPT_VERSION, model=cfg["model"], header=header,
                    period=(d0, d1), project_keys=sorted(projects), now=now)
    return _after_session(res, hook, host, session_id, items, rel, now, turn_times, turns[-1][6], sorted(projects))


def _after_session(res, hook, host, session_id, items, rel, now, turn_times, last_turn_at, projects):
    if hook is not None and isinstance(res, dict) and res.get("action") == "written":
        try:
            res["hook"] = hook({"host": host, "session_id": session_id, "items": items, "rel_path": rel, "now": now,
                                "turn_times": turn_times, "last_turn_at": last_turn_at, "projects": projects})
        except BudgetPaused:
            raise
        except Exception as e:  # noqa: BLE001 - hook failure must not lose the written summary
            res["hook"] = {"error": type(e).__name__}
    return res


def _is_throttle(exc):
    if isinstance(exc, LlmCallError):
        return exc.retryable
    s = "%s %s" % (type(exc).__name__, exc)
    return any(m in s for m in THROTTLE_MARKERS)


def run_sessions(keys, work, workers=SESSION_WORKERS):
    """Run work(key) for each key, `workers` at a time. Returns [(key, ("ok", value) | ("error", text))] in input order.
    One failing session does not stop the others. After a throttle-like failure (429 / timeout) the remaining
    keys run one at a time. Nothing is retried."""
    results, serial, i = {}, False, 0
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        while i < len(keys):
            batch = keys[i:i + (1 if serial else workers)]
            i += len(batch)
            futs = [(k, ex.submit(work, k)) for k in batch]
            for k, f in futs:
                try:
                    results[k] = ("ok", f.result())
                except Exception as e:
                    results[k] = ("error", "%s: %s" % (type(e).__name__, e))
                    if _is_throttle(e):
                        serial = True
    return [(k, results[k]) for k in keys]


def _week_days(key):
    y, w = key.split("-W")
    start = datetime.fromisocalendar(int(y), int(w), 1)
    return [(start + timedelta(days=i)).date().isoformat() for i in range(7)]


def run_rollup(conn, store, level, key, now):
    """H：day/week/project 的六栏确定性汇总。day 汇总 session，week 汇总 day，project 汇总 session。"""
    import episode_rollup as er
    safe = re.sub(r"[^\w.\-]+", "_", key)
    if level == "day":
        rows = [r for r in store.rows("session") if str(r["period_start"])[:10] <= key <= str(r["period_end"])[:10]]
        period, projects = (key, key), sorted({p for r in rows for p in (r.get("project_keys") or [])})
    elif level == "week":
        days = set(_week_days(key))
        rows = [r for r in store.rows("day") if r["key"] in days]
        period, projects = (min(days), max(days)), sorted({p for r in rows for p in (r.get("project_keys") or [])})
    else:
        rows = [r for r in store.rows("session") if key in (r.get("project_keys") or [])]
        starts = [str(r["period_start"])[:10] for r in rows] or [""]
        ends = [str(r["period_end"])[:10] for r in rows] or [""]
        period, projects = (min(starts), max(ends)), [key]
    children = er.load_child_docs(rows, SUMMARY_ROOT)
    return er.write_level(level=level, key=key, children=children, store=store, root=SUMMARY_ROOT,
                          rel_path="%s/%s.md" % (level, safe), period=period, project_keys=projects, now=now,
                          project=key if level == "project" else "")


def run_rollup_cli(a, now):
    import envelope
    git_init(SUMMARY_ROOT)
    keys = [r["key"] for r in dry_run_candidates(a.level, a.since, a.until, a.key, now)]
    conn = envelope.connect()
    try:
        store = DbStore(conn)
        for key in keys:
            print(a.level, key, run_rollup(conn, store, a.level, key, now))
    finally:
        conn.close()
    return 0


def intent_hook():
    """每小时的会话纪要也要抽取"以后要做的事"：真实会话大多由这条路径写纪要，夜间调度再看时已是最新而跳过。
    只做确定性抽取，不调模型；EP_FORWARD_INTENTS 关闭时返回 None。"""
    try:
        import intents
    except ImportError:
        return None
    if not intents.enabled():
        return None
    if os.environ.get("EP_FORWARD_INTENTS_STORE", "file").strip().lower() == "db":
        return None  # 需要会话自己的连接，仍由夜间调度处理
    return lambda ctx: intents.after_session(ctx, intents.FileStore())


def main(argv=None):
    ap = argparse.ArgumentParser(description="WP-211 layered summaries")
    ap.add_argument("--level", required=True, choices=LEVELS)
    ap.add_argument("--key")
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        cfg = load_llm_config()
        check_provider(cfg)
        if a.dry_run:
            rows = dry_run_candidates(a.level, a.since, a.until, a.key, now)
            print(format_dry_run(a.level, rows, cfg, a.since, a.until))
            return 0
        if not (a.level != "session" and os.environ.get("EP_EPISODE_ROLLUP", "0").strip().lower() in ("1", "true", "on", "yes")):
            require_config(cfg)
    except Blocked as e:
        print("BLOCKED: %s" % e)
        return 2
    if a.level != "session" and os.environ.get("EP_EPISODE_ROLLUP", "0").strip().lower() in ("1", "true", "on", "yes"):
        return run_rollup_cli(a, now)  # H 纪要分层：确定性汇总，默认关
    if a.level != "session":
        print("BLOCKED: 非干跑只实现并保留了 session 层入口；day/week/project 的真实生成待评审确认后再接")
        return 2
    git_init(SUMMARY_ROOT)
    import envelope
    keys = [r["key"] for r in dry_run_candidates("session", a.since, a.until, a.key, now)]

    hook = intent_hook()

    def work(key):
        host, sid = key.split(":", 1)
        conn = envelope.connect()  # one DB connection per session (safe across threads)
        try:
            return run_session(conn, cfg, DbStore(conn), host, sid, now, hook=hook)
        finally:
            conn.close()

    failed = 0
    for key, (status, val) in run_sessions(keys, work, workers=SESSION_WORKERS):
        print(key, val if status == "ok" else "ERROR " + val)
        failed += status != "ok"
    # A run in which sessions failed must not read as a clean success to the scheduler.
    if failed:
        print("summarize: %d of %d sessions failed" % (failed, len(keys)), file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
