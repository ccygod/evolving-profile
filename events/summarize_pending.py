"""纪要生成的定时调度入口：选出"已结束且还没有纪要（或纪要之后又有新事件）"的会话，按词元预算与会话数上限逐个生成。

用法（由 LaunchAgent 或手动调用）：
  python summarize_pending.py --budget-tokens 150000 --max-sessions 40            # 真跑
  python summarize_pending.py --dry-run [--since 2026-12-10] [--backlog-table]    # 只读：列出将处理的会话与估算词元
选取规则：最后事件距今超过静默阈值（--quiet-hours，默认 2）；没有纪要，或纪要生成之后又有新事件；
  事件数 >= --min-events（默认 6）；合成会话（评测/探针，见 audit/synthetic-sessions.jsonl 与 probe-workspace）跳过并计数；
  被用户标为 rejected 的不再生成。顺序：最近活动的优先（新的优先），每次受预算与上限限制。
模型调用：走 summarize.call_llm -> guidance.llm_budget_guard.call_model（background 优先级，受每日预算护栏）。
  护栏暂停（BudgetPaused）时干净退出（退出码 75），已写出的纪要保留，下次从库里重新选取即续跑（断点就是 summaries 表本身）。
失败分类：可重试（超时、网络、429、5xx）与不可重试（400/401/403/404 等）。连续 3 次不可重试失败停下并报状态码类别（退出码 3），
  连续 5 次可重试失败也停下（退出码 75）。从不打印地址与凭据。
  非模型异常（输出校验、本地错误等）也计入连续不可重试失败，连续 3 次同样停下（exit 3），不会每个会话都白调一次模型直到预算用完。
  失败计数按"同一批事件"累计：同一会话、同一个最后事件时间连续失败 3 次后，24 小时内不再选取；
  会话有了新事件就重新计数并可立即再选（不是失败一次就冷却一天）。
并发：整次运行有进程锁（重叠的调度直接退出）；每个会话另有文件锁，避免同一会话被两个进程同时生成。
六栏格式由 EP_EPISODE_SIX_COLUMN 决定，两种格式都能跑；day/week/project 汇总见 chain_rollup（EP_EPISODE_ROLLUP）。
状态目录：<EVOLVING_PROFILE_STATE_ROOT 或 ~/.evolving-profile>/state/summarize-schedule/（可用 EP_SCHEDULE_STATE_DIR 覆盖）。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if __name__ == "__main__":  # EP 自有开关文件（<状态根>/config/switches.env）：环境里没有的开关从这里补
    try:
        import ep_switch_loader
        ep_switch_loader.apply()
    except Exception:
        pass
import summarize as sm  # noqa: E402
try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

CHARS_PER_TOKEN = 1.5      # 中文为主的材料，与既有估算口径一致
OUTPUT_TOKENS = 700        # 每次调用的输出估算
RETRY_MARGIN = 1.3         # 六栏校验重试余量
EX_TEMPFAIL = 75
EX_BLOCKED = 3
MAX_CONSEC_BLOCKING, MAX_CONSEC_RETRYABLE = 3, 5
FAIL_COOLDOWN = timedelta(hours=24)
MAX_FAILS = 3
PROBE_MARK = "probe-workspace"
# 召回质量评测在一次性目录里作答/判分（与 context_incremental.DIAGNOSTIC_CWD_PREFIXES 一致）；早期的评测没登记合成标记
EVAL_DIR_PREFIXES = ("ep-recall-eval-", "ep-recall-grade-")


def is_test_workspace(project_path) -> bool:
    path = str(project_path or "")
    return PROBE_MARK in path or os.path.basename(path.rstrip("/")).startswith(EVAL_DIR_PREFIXES)


# ------------------------------------------------------------------ 路径与状态
def state_root() -> str:
    return os.path.expanduser(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or "~/.evolving-profile")


def sched_dir(create: bool = True) -> str:
    d = os.environ.get("EP_SCHEDULE_STATE_DIR") or os.path.join(state_root(), "state", "summarize-schedule")
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


def append_run_log(row: dict) -> None:
    with open(os.path.join(sched_dir(), "runs.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def synthetic_session_ids(path: str | None = None) -> set:
    """评测/探针会话 id（启动器声明过 EP_SYNTHETIC_TYPE 的会话，由提示钩子登记）。"""
    path = path or os.path.join(state_root(), "audit", "synthetic-sessions.jsonl")
    ids = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    sid = (json.loads(line) or {}).get("session_id")
                except ValueError:
                    continue
                if sid:
                    ids.add(str(sid))
    except OSError:
        pass
    return ids


class FileLock:
    """flock 文件锁；blocking=False 抢不到返回 False。"""

    def __init__(self, path):
        self.path, self.fd = path, None

    def acquire(self) -> bool:
        import platform_lock as fcntl
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            os.close(self.fd)
            self.fd = None
            return False

    def release(self):
        if self.fd is not None:
            import platform_lock as fcntl
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def session_lock(key: str) -> FileLock:
    d = os.path.join(sched_dir(), "locks")
    os.makedirs(d, exist_ok=True)
    return FileLock(os.path.join(d, hashlib.sha1(key.encode()).hexdigest()[:16] + ".lock"))


# ------------------------------------------------------------------ 估算
def six_column() -> bool:
    return os.environ.get("EP_EPISODE_SIX_COLUMN", "0").strip().lower() in ("1", "true", "on", "yes")


def prompt_chars(six: bool | None = None) -> int:
    six = six_column() if six is None else six
    name = "session_six" if six else "session"
    try:
        with open(os.path.join(sm.PROMPT_DIR, name + ".txt"), encoding="utf-8") as fh:
            return len(fh.read())
    except OSError:
        return 2000


def est_tokens(chars: int, six: bool | None = None) -> int:
    """估算一个会话的词元：每次调用 = 提示词 + 该批材料；加输出；乘重试余量。材料超限时按批多次调用。"""
    calls = sm.estimate_calls(int(chars or 0))
    inp = (prompt_chars(six) * calls + int(chars or 0)) / CHARS_PER_TOKEN
    return int(math.ceil((inp + OUTPUT_TOKENS * calls) * RETRY_MARGIN))


class CountingLlm:
    """包一层模型调用，累计估算词元（请求+应答字符 / 1.5）。线程安全。"""

    def __init__(self, inner, counter):
        self.inner, self.counter = inner, counter

    def __call__(self, system, user):
        out = self.inner(system, user)
        self.counter.add((len(system) + len(user) + len(out or "")) / CHARS_PER_TOKEN)
        return out


class TokenCounter:
    def __init__(self):
        self.total, self._lock = 0.0, threading.Lock()

    def add(self, n):
        with self._lock:
            self.total += n


# ------------------------------------------------------------------ 候选
SQL_CANDIDATES = (
    "WITH t AS (SELECT w.host, w.session_id, count(*) AS turns, "
    "sum(least(coalesce(length(w.user_request),0), %s) + least(coalesce(length(w.final_answer),0), %s) + %s) AS chars, "
    "max(w.project_path) AS project_path FROM ep_events.work_ledger w WHERE NOT w.is_automated GROUP BY 1, 2) "
    "SELECT s.host, s.session_id, s.event_count, s.last_at, t.turns, t.chars, t.project_path, m.status, m.generated_at "
    "FROM ep_events.sessions s LEFT JOIN t ON t.host = s.host AND t.session_id = s.session_id "
    "LEFT JOIN ep_events.summaries m ON m.level = 'session' AND m.key = s.host || ':' || s.session_id "
    "WHERE s.last_at IS NOT NULL AND s.event_count >= %s")


def fetch_candidates(conn, min_events: int) -> list[dict]:
    cur = conn.cursor()
    cur.execute(SQL_CANDIDATES, (sm.REQUEST_CHARS, sm.ANSWER_CHARS, sm.PER_TURN_OVERHEAD, min_events))
    cols = ("host", "session_id", "events", "last_at", "turns", "chars", "project_path", "summary_status", "summary_at")
    out = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        d["key"] = "%s:%s" % (d["host"], d["session_id"])
        out.append(d)
    return out


def classify(cands: list[dict], *, now: datetime, quiet: timedelta, min_events: int, synthetic: set, state: dict,
             since: datetime | None = None, until: datetime | None = None) -> dict:
    """把候选分成待处理与各类跳过（计数）。纯函数。待处理按最近活动倒序（新的优先）。"""
    skipped = {"synthetic": 0, "too_few_events": 0, "no_turns": 0, "still_active": 0, "rejected": 0, "up_to_date": 0,
               "cooling_down": 0, "out_of_range": 0}
    pending, total_real = [], 0
    for c in cands:
        if c["session_id"] in synthetic or is_test_workspace(c.get("project_path")):
            skipped["synthetic"] += 1
            continue
        if (c.get("events") or 0) < min_events:
            skipped["too_few_events"] += 1
            continue
        if not c.get("turns"):
            skipped["no_turns"] += 1
            continue
        total_real += 1
        if (since and c["last_at"] < since) or (until and c["last_at"] >= until):
            skipped["out_of_range"] += 1
            continue
        if c["summary_status"] == "rejected":
            skipped["rejected"] += 1
            continue
        if c["summary_at"] is not None and c["summary_at"] >= c["last_at"]:
            skipped["up_to_date"] += 1
            continue
        if now - c["last_at"] < quiet:
            skipped["still_active"] += 1
            continue
        st = state.get(c["key"]) or {}
        if st.get("last_at") == c["last_at"].isoformat():
            if st.get("result") in ("skipped", "written"):
                skipped["up_to_date"] += 1  # 上次检查过且输入哈希未变，无需重复比较
                continue
            if st.get("fails", 0) >= MAX_FAILS and st.get("next_try") and now < datetime.fromisoformat(st["next_try"]):
                skipped["cooling_down"] += 1
                continue
        c["est_tokens"] = est_tokens(c["chars"])
        pending.append(c)
    pending.sort(key=lambda c: c["last_at"], reverse=True)
    return {"pending": pending, "skipped": skipped, "eligible_total": total_real}


def plan(pending: list[dict], budget_tokens: int, max_sessions: int, max_session_tokens: int | None = None) -> tuple[list[dict], list[dict]]:
    """按顺序（新的优先）装入预算与会话数上限；放不下的单个大会话跳过去看后面的，不阻塞队列。
    max_session_tokens：单个会话估算超过它的不进本次（超长会话一个就吃掉大半夜预算，留给单独手动跑）。"""
    chosen, rest, used = [], [], 0
    for c in pending:
        if max_session_tokens and c["est_tokens"] > max_session_tokens:
            rest.append(c)
            continue
        if len(chosen) < max_sessions and used + c["est_tokens"] <= budget_tokens:
            chosen.append(c)
            used += c["est_tokens"]
        else:
            rest.append(c)
    return chosen, rest


def backlog_table(pending: list[dict], cands_all: list[dict], now: datetime, nightly: tuple = (10, 20, 30, 50, 80, 120)) -> list[dict]:
    """每晚限额 N 个会话时消化积压要几天。新会话以近 14 天日均到达率计入（到达率 >= N 则永远消化不完）。"""
    n = len(pending)
    tokens = sum(c["est_tokens"] for c in pending)
    recent = [c for c in cands_all if c["last_at"] >= now - timedelta(days=14)]
    rate = len(recent) / 14.0
    avg = tokens / n if n else 0
    rows = []
    for k in nightly:
        net = k - rate
        rows.append({"nightly_sessions": k, "nightly_tokens": int(k * avg),
                     "days": math.ceil(n / net) if net > 0 and n else (0 if not n else None)})
    return [{"backlog": n, "backlog_tokens": tokens, "arrivals_per_day": round(rate, 1)}] + rows


# ------------------------------------------------------------------ 运行
def _record(state, c, result, now, err=None):
    st = state.get(c["key"], {})
    same_batch = st.get("last_at") == c["last_at"].isoformat()   # 必须在覆盖 last_at 之前比较：换了新事件，失败次数清零
    st["last_at"] = c["last_at"].isoformat()
    if err is None:
        st.update(result=result, fails=0, next_try=None, err=None)
    else:
        st["fails"] = (st.get("fails", 0) if same_batch else 0) + 1
        st.update(result="error", err=err, next_try=(now + FAIL_COOLDOWN).isoformat())
    state[c["key"]] = st


def run_pending(chosen, *, runner, now, workers=2, budget_tokens=None, counter=None, state=None, ensure_allowed=None) -> dict:
    """逐块执行。runner(c) -> dict（可能抛 BudgetPaused / LlmCallError）。返回汇总与停止原因。"""
    state = state if state is not None else {}
    counter = counter or TokenCounter()
    res = {"written": 0, "skipped": 0, "errors": 0, "locked": 0, "calls": 0, "stopped": None, "error_categories": {}, "processed": [],
           "written_keys": []}
    consec_block = consec_retry = 0
    i = 0
    while i < len(chosen) and not res["stopped"]:
        if budget_tokens is not None and counter.total >= budget_tokens:
            res["stopped"] = "budget_reached"
            break
        if ensure_allowed is not None:
            try:
                ensure_allowed()
            except sm.BudgetPaused as e:
                res["stopped"] = "paused:" + e.tier
                break
        batch = chosen[i:i + workers]
        i += len(batch)
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [(c, ex.submit(runner, c)) for c in batch]
            for c, f in futs:
                try:
                    r = f.result()
                except sm.BudgetPaused as e:
                    res["stopped"] = res["stopped"] or "paused:" + e.tier
                    continue
                except sm.LlmCallError as e:
                    res["errors"] += 1
                    res["error_categories"][e.category] = res["error_categories"].get(e.category, 0) + 1
                    _record(state, c, None, now, err=e.category)
                    if e.retryable:
                        consec_retry, consec_block = consec_retry + 1, 0
                    else:
                        consec_block, consec_retry = consec_block + 1, 0
                    if consec_block >= MAX_CONSEC_BLOCKING:
                        res["stopped"] = "blocked:" + e.category
                    elif consec_retry >= MAX_CONSEC_RETRYABLE:
                        res["stopped"] = "unstable:" + e.category
                    continue
                except Exception as e:  # noqa: BLE001
                    res["errors"] += 1
                    cat = "error_" + type(e).__name__
                    res["error_categories"][cat] = res["error_categories"].get(cat, 0) + 1
                    _record(state, c, None, now, err=cat)
                    # 非模型异常（输出校验、本地错误）按不可重试计入连续失败，否则每个会话都会照常调一次模型
                    consec_block, consec_retry = consec_block + 1, 0
                    if consec_block >= MAX_CONSEC_BLOCKING:
                        res["stopped"] = "blocked:" + cat
                    continue
                consec_block = consec_retry = 0
                if r.get("action") == "locked":
                    res["locked"] += 1
                    continue
                res["calls"] += r.get("calls", 0)
                res["processed"].append(c["key"])
                if r.get("action") == "written":
                    res["written"] += 1
                    res["written_keys"].append(c["key"])
                else:
                    res["skipped"] += 1
                _record(state, c, r.get("action"), now)
    if res["stopped"] is None and i < len(chosen):
        res["stopped"] = "incomplete"
    res["tokens_est_spent"] = int(counter.total)
    return res


def chain_rollup(written_keys, *, now, conn_factory, enabled=None) -> dict:
    """session 层写出后，按 EP_EPISODE_ROLLUP 重算受影响的 day / week / project（确定性，幂等；只重算受影响的键）。"""
    import episode_rollup as er
    if not (er.enabled() if enabled is None else enabled):
        return {"skipped": "disabled"}
    if not written_keys:
        return {"skipped": "nothing_written"}
    conn = conn_factory()
    try:
        cur = conn.cursor()
        days, projects = set(), set()
        for key in written_keys:
            cur.execute("SELECT period_start, period_end, project_keys FROM ep_events.summaries WHERE level='session' AND key=%s", (key,))
            row = cur.fetchone()
            if not row:
                continue
            d0, d1 = str(row[0])[:10], str(row[1])[:10]
            if d0 and d1:
                a, b = datetime.fromisoformat(d0), datetime.fromisoformat(d1)
                for n in range((b - a).days + 1):
                    days.add((a + timedelta(days=n)).date().isoformat())
            projects.update(row[2] or [])
        weeks = set()
        for d in days:
            y, w, _ = datetime.fromisoformat(d).isocalendar()
            weeks.add("%d-W%02d" % (y, w))
        store = sm.DbStore(conn)
        out = {"day": 0, "week": 0, "project": 0, "errors": 0}
        for level, keys in (("day", sorted(days)), ("week", sorted(weeks)), ("project", sorted(projects))):  # 先 day 再 week
            for k in keys:
                try:
                    r = sm.run_rollup(conn, store, level, k, now)
                    if r.get("action") == "written":
                        out[level] += 1
                except Exception:  # noqa: BLE001 - 汇总失败不影响已写出的会话纪要
                    out["errors"] += 1
        out["affected"] = {"day": len(days), "week": len(weeks), "project": len(projects)}
        _fire("episode_rollup", bool(out["day"] or out["week"] or out["project"]), host="background")
        return out
    finally:
        conn.close()


def make_runner(cfg, counter, now, hook_factory=None):
    import envelope

    def runner(c):
        lock = session_lock(c["key"])
        if not lock.acquire():
            return {"action": "locked", "calls": 0}
        conn = envelope.connect()
        try:
            llm = CountingLlm(lambda s, u: sm.call_llm(cfg, s, u), counter)
            hook = hook_factory(conn, sm.release_before_call(conn, llm)) if hook_factory else None
            return sm.run_session(conn, cfg, sm.DbStore(conn), c["host"], c["session_id"], now, llm=llm, hook=hook)
        finally:
            conn.close()
            lock.release()
    return runner


def format_dry_run(info, chosen, rest, budget, max_sessions, cfg_ok, table=None, show=20, big=10 ** 12) -> str:
    sk = info["skipped"]
    lines = ["调度干跑（只读，不调模型、不写任何文件）",
             "格式: %s" % ("六栏 (EP_EPISODE_SIX_COLUMN=1)" if six_column() else "旧格式 (EP_EPISODE_SIX_COLUMN=0)"),
             "可生成纪要的真实会话总数: %d" % info["eligible_total"],
             "待处理（无纪要或纪要后有新事件，且已静默）: %d，估算词元 %d" % (len(info["pending"]), sum(c["est_tokens"] for c in info["pending"])),
             "本次将处理: %d 个会话，估算词元 %d（预算 %d，上限 %d 个会话）" % (len(chosen), sum(c["est_tokens"] for c in chosen), budget, max_sessions),
             "留待后续: %d 个（其中单会话估算超过上限的 %d 个）" % (len(rest), sum(1 for c in rest if c["est_tokens"] > big)),
             "跳过计数: " + ", ".join("%s=%d" % kv for kv in sk.items()),
             "模型配置: %s" % ("齐全" if cfg_ok else "缺失或提供方不兼容")]
    for c in chosen[:show]:
        lines.append("  - %s 事件%d 回合%d 估算%d词元 最近活动%s" % (c["key"], c["events"], c["turns"], c["est_tokens"],
                                                               c["last_at"].astimezone(sm.TZ).strftime("%m-%d %H:%M")))
    if len(chosen) > show:
        lines.append("  …另 %d 个" % (len(chosen) - show))
    if table:
        h = table[0]
        lines.append("积压消化表（积压 %d 个、约 %d 词元；近 14 天新增 %s 个/天）：" % (h["backlog"], h["backlog_tokens"], h["arrivals_per_day"]))
        for r in table[1:]:
            lines.append("  每晚 %3d 个（约 %7d 词元）→ %s" % (r["nightly_sessions"], r["nightly_tokens"],
                                                              "%d 天" % r["days"] if r["days"] is not None else "新增快于消化，永远追不上"))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="纪要生成调度入口")
    ap.add_argument("--budget-tokens", type=int, default=150000)
    ap.add_argument("--max-sessions", type=int, default=40)
    ap.add_argument("--max-session-tokens", type=int, default=40000, help="单个会话估算超过它的不进本次（0=不限）")
    ap.add_argument("--quiet-hours", type=float, default=2.0)
    ap.add_argument("--min-events", type=int, default=6)
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backlog-table", action="store_true")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    since, until = sm._bounds(a.since, a.until) if (a.since or a.until) else (None, None)
    import envelope
    conn = envelope.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
        cands = fetch_candidates(conn, 0)  # 事件数过滤在 classify 里计数
    finally:
        conn.rollback()
        conn.close()
    state_path = os.path.join(sched_dir(create=False), "seen.json")
    state = _load_json(state_path, {})
    info = classify(cands, now=now, quiet=timedelta(hours=a.quiet_hours), min_events=a.min_events, synthetic=synthetic_session_ids(),
                    state=state, since=since, until=until)
    chosen, rest = plan(info["pending"], a.budget_tokens, a.max_sessions, a.max_session_tokens or None)
    try:
        cfg = sm.load_llm_config()
    except OSError:
        cfg = {}
    cfg_ok = bool(cfg) and all(cfg.get(k) for k in ("base_url", "token", "model")) and (cfg.get("provider") or "").lower() == "openai"
    if a.dry_run:
        table = backlog_table(info["pending"], [c for c in cands if c["turns"] and c["session_id"] not in synthetic_session_ids()
                                                and (c["events"] or 0) >= a.min_events], now) if a.backlog_table else None
        print(format_dry_run(info, chosen, rest, a.budget_tokens, a.max_sessions, cfg_ok, table, big=a.max_session_tokens or 10 ** 12))
        return 0
    if not cfg_ok:
        print("BLOCKED: 模型配置缺失或提供方不兼容")
        return 2
    run_lock = FileLock(os.path.join(sched_dir(), "run.lock"))
    if not run_lock.acquire():
        print("另一次调度正在运行，本次退出")
        return 0
    try:
        sm.git_init(sm.SUMMARY_ROOT)
        counter = TokenCounter()
        hook_factory = _hook_factory(now)
        append_run_log({"at": now.isoformat(), "event": "start", "chosen": len(chosen), "pending": len(info["pending"])})
        from llm_budget_guard import ensure_background_allowed
        res = run_pending(chosen, runner=make_runner(cfg, counter, now, hook_factory), now=now, workers=max(1, a.workers),
                          budget_tokens=a.budget_tokens, counter=counter, state=state, ensure_allowed=ensure_background_allowed)
        _save_json(state_path, state)
        res["rollup"] = chain_rollup(res["written_keys"], now=now, conn_factory=envelope.connect)
        append_run_log({"at": datetime.now(timezone.utc).isoformat(), "event": "end",
                        **{k: v for k, v in res.items() if k not in ("processed", "written_keys")}})
        print(json.dumps({k: v for k, v in res.items() if k != "processed"}, ensure_ascii=False, sort_keys=True))
        stopped = res["stopped"] or ""
        if stopped.startswith("blocked:"):
            print("BLOCKED: 连续不可重试的模型调用失败，类别 %s（常见：http_403 网关拒绝、http_401 凭据失效）" % stopped.split(":", 1)[1])
            return EX_BLOCKED
        if stopped.startswith(("paused:", "unstable:")):
            return EX_TEMPFAIL
        return 0
    finally:
        run_lock.release()


def _hook_factory(now):
    """会话纪要写出后的钩子：EP_FORWARD_INTENTS 开启时做意图抽取（确定性为主；EP_FORWARD_INTENTS_LLM=1 再加一次模型步骤，
    走同一个计数的模型入口，计入本次预算）。关闭时返回 None，不增加任何开销。"""
    import intents
    if not intents.enabled():
        return None

    def factory(conn, llm):
        if os.environ.get("EP_FORWARD_INTENTS_STORE", "file").strip().lower() == "db":
            store = intents.DbStore(conn)
        else:
            store = intents.FileStore()
        return lambda ctx: intents.after_session(ctx, store, llm)
    return factory


if __name__ == "__main__":
    sys.exit(main())
