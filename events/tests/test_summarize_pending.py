"""调度入口测试：无库、无模型、无网络。"""
import json, os, sys
from datetime import datetime, timedelta, timezone
import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import summarize as sm  # noqa: E402
import summarize_pending as sp  # noqa: E402

NOW = datetime(2026, 12, 18, 0, 30, tzinfo=timezone.utc)


def cand(n, hours_ago=5, events=20, turns=3, chars=6000, summary_at=None, status=None, project_path="/x/proj", sid=None):
    last = NOW - timedelta(hours=hours_ago)
    sid = sid or "sess%04d" % n
    return {"host": "codex", "session_id": sid, "key": "codex:" + sid, "events": events, "last_at": last, "turns": turns,
            "chars": chars, "project_path": project_path, "summary_status": status, "summary_at": summary_at}


def run_classify(cands, **kw):
    kw.setdefault("state", {})
    return sp.classify(cands, now=NOW, quiet=timedelta(hours=2), min_events=6, synthetic=kw.pop("synthetic", set()), **kw)


def test_classify_filters_and_counts():
    c = [cand(1), cand(2, events=3), cand(3, hours_ago=1), cand(4, sid="probe1"), cand(5, project_path="/a/probe-workspace/x"),
         cand(6, status="rejected", summary_at=NOW - timedelta(days=9)), cand(7, turns=None),
         cand(8, hours_ago=10, summary_at=NOW - timedelta(hours=1)),     # 纪要之后没有新事件
         cand(9, hours_ago=3, summary_at=NOW - timedelta(hours=9))]      # 纪要之后又有新事件
    r = run_classify(c, synthetic={"probe1"})
    assert [x["key"] for x in r["pending"]] == ["codex:sess0001", "codex:sess0009"] or [x["key"] for x in r["pending"]] == ["codex:sess0009", "codex:sess0001"]
    sk = r["skipped"]
    assert (sk["too_few_events"], sk["still_active"], sk["synthetic"], sk["rejected"], sk["no_turns"], sk["up_to_date"]) == (1, 1, 2, 1, 1, 1)


def test_newest_first_and_plan_limits():
    c = [cand(i, hours_ago=5 + i) for i in range(10)]
    r = run_classify(c)
    assert r["pending"][0]["key"] == "codex:sess0000"
    per = r["pending"][0]["est_tokens"]
    chosen, rest = sp.plan(r["pending"], per * 3 + 1, 40)
    assert len(chosen) == 3 and len(rest) == 7
    chosen, rest = sp.plan(r["pending"], 10 ** 9, 4)
    assert len(chosen) == 4
    # 一个超大会话放不下时跳过它，后面的照常入队
    big = cand(99, hours_ago=1.5 + 0.6, chars=900000)
    r = run_classify([big, cand(1)])
    chosen, rest = sp.plan(r["pending"], 50000, 10)
    assert [x["key"] for x in chosen] == ["codex:sess0001"] and rest[0]["key"] == big["key"]


def test_since_range_and_cooldown_state():
    c = [cand(1, hours_ago=100), cand(2)]
    r = run_classify(c, since=NOW - timedelta(days=1))
    assert [x["key"] for x in r["pending"]] == ["codex:sess0002"] and r["skipped"]["out_of_range"] == 1
    st = {"codex:sess0002": {"last_at": c[1]["last_at"].isoformat(), "fails": 3, "result": "error", "next_try": (NOW + timedelta(hours=5)).isoformat()}}
    r = run_classify([c[1]], state=st)
    assert not r["pending"] and r["skipped"]["cooling_down"] == 1
    st["codex:sess0002"]["next_try"] = (NOW - timedelta(hours=1)).isoformat()
    assert run_classify([c[1]], state=st)["pending"]
    st = {"codex:sess0002": {"last_at": c[1]["last_at"].isoformat(), "result": "skipped"}}
    assert not run_classify([c[1]], state=st)["pending"]


def test_estimate_scales_and_six_column_costs_more():
    assert sp.est_tokens(30000, six=False) > sp.est_tokens(3000, six=False)
    assert sp.est_tokens(3000, six=True) > sp.est_tokens(3000, six=False)


def test_backlog_table():
    pend = [dict(cand(i), est_tokens=5000) for i in range(100)]
    allc = [cand(i, hours_ago=24 * (i % 14) + 3) for i in range(140)]   # 10/天
    t = sp.backlog_table(pend, allc, NOW, nightly=(5, 20, 50))
    assert t[0]["backlog"] == 100 and t[0]["arrivals_per_day"] == 10.0
    assert t[1]["days"] is None and t[2]["days"] == 10 and t[3]["days"] == 3


def test_synthetic_registry_reader(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(json.dumps({"session_id": "a1"}) + "\nnot json\n" + json.dumps({"session_id": "b2"}) + "\n")
    assert sp.synthetic_session_ids(str(p)) == {"a1", "b2"}
    assert sp.synthetic_session_ids(str(tmp_path / "none")) == set()


def mk(n=6):
    return run_classify([cand(i, hours_ago=5 + i) for i in range(n)])["pending"]


def test_run_pending_budget_pause_stops_cleanly(tmp_path):
    chosen = mk(6)
    seen = []

    def runner(c):
        seen.append(c["key"])
        if len(seen) == 3:
            raise sm.BudgetPaused("downgrade", "t")
        return {"action": "written", "calls": 1}
    res = sp.run_pending(chosen, runner=runner, now=NOW, workers=1, state={})
    assert res["written"] == 2 and res["stopped"] == "paused:downgrade" and res["errors"] == 0 and len(seen) == 3


def test_run_pending_ensure_allowed_blocks_before_start():
    def deny():
        raise sm.BudgetPaused("hard_cap")
    res = sp.run_pending(mk(3), runner=lambda c: pytest.fail("must not run"), now=NOW, ensure_allowed=deny)
    assert res["stopped"] == "paused:hard_cap" and res["written"] == 0


def test_consecutive_nonretryable_failures_stop_with_category():
    def runner(c):
        raise sm.LlmCallError("http_403", False, 403)
    st = {}
    res = sp.run_pending(mk(8), runner=runner, now=NOW, workers=1, state=st)
    assert res["stopped"] == "blocked:http_403" and res["errors"] == 3 and res["error_categories"] == {"http_403": 3}
    assert all(v["err"] == "http_403" for v in st.values())


def test_retryable_failures_stop_later_and_success_resets():
    n = {"i": 0}

    def runner(c):
        n["i"] += 1
        if n["i"] % 3:
            raise sm.LlmCallError("http_429", True, 429)
        return {"action": "written", "calls": 1}
    res = sp.run_pending(mk(9), runner=runner, now=NOW, workers=1)
    assert res["stopped"] is None and res["written"] == 3 and res["errors"] == 6
    res = sp.run_pending(mk(9), runner=lambda c: (_ for _ in ()).throw(sm.LlmCallError("timeout", True)), now=NOW, workers=1)
    assert res["stopped"] == "unstable:timeout" and res["errors"] == 5


def test_token_budget_stop():
    counter = sp.TokenCounter()

    def runner(c):
        counter.add(1000)
        return {"action": "written", "calls": 1}
    res = sp.run_pending(mk(6), runner=runner, now=NOW, workers=1, budget_tokens=2500, counter=counter)
    assert res["written"] == 3 and res["stopped"] == "budget_reached"


def test_session_lock_prevents_concurrent_run(tmp_path, monkeypatch):
    monkeypatch.setenv("EP_SCHEDULE_STATE_DIR", str(tmp_path))
    a, b = sp.session_lock("codex:x"), sp.session_lock("codex:x")
    assert a.acquire() and not b.acquire()
    a.release()
    assert b.acquire()
    b.release()
    r1, r2 = sp.FileLock(str(tmp_path / "run.lock")), sp.FileLock(str(tmp_path / "run.lock"))
    assert r1.acquire() and not r2.acquire()
    r1.release()


def test_llm_error_classification_hides_url_and_marks_retryable():
    class H(Exception):
        code = 403
    assert sm.classify_llm_error(H()) == ("http_403", False, 403)
    H.code = 429
    assert sm.classify_llm_error(H())[1] is True
    H.code = 503
    assert sm.classify_llm_error(H())[:2] == ("http_503", True)
    assert sm.classify_llm_error(TimeoutError("timed out"))[:2] == ("timeout", True)
    assert str(sm.LlmCallError("http_403", False, 403)) == "llm call failed: http_403"


def test_call_llm_budget_paused_is_not_wrapped(monkeypatch):
    def boom(*a, **k):
        raise sm.BudgetPaused("hard_cap")
    monkeypatch.setattr(sm, "call_model", boom)
    with pytest.raises(sm.BudgetPaused):
        sm.call_llm({"base_url": "https://x.invalid/v1", "token": "t", "model": "m"}, "s", "u")


def test_counting_llm_counts_chars():
    c = sp.TokenCounter()
    out = sp.CountingLlm(lambda s, u: "x" * 30, c)("a" * 30, "b" * 30)
    assert out == "x" * 30 and c.total == pytest.approx(60.0)


def test_chain_rollup_disabled_by_default(monkeypatch):
    monkeypatch.delenv("EP_EPISODE_ROLLUP", raising=False)
    assert sp.chain_rollup(["codex:a"], now=NOW, conn_factory=lambda: pytest.fail("no db")) == {"skipped": "disabled"}


# ---------------------------------------------------------------- 分层汇总衔接
class _Cur:
    def __init__(self, rows): self.rows, self.q = rows, None
    def execute(self, q, p=None): self.q, self.p = q, p
    def fetchone(self): return self.rows.get(self.p[0])


class _Conn:
    def __init__(self, rows): self.rows, self.closed = rows, False
    def cursor(self): return _Cur(self.rows)
    def close(self): self.closed = True


def test_chain_rollup_recomputes_only_affected_keys_in_order(monkeypatch):
    monkeypatch.setenv("EP_EPISODE_ROLLUP", "1")
    rows = {"codex:a": ("2026-12-14", "2026-12-15", ["P1"]),        # 跨两天，同一 ISO 周（W51）
            "codex:b": ("2026-12-21", "2026-12-21", [])}            # 下一周
    calls = []
    monkeypatch.setattr(sm, "DbStore", lambda conn: "store")
    monkeypatch.setattr(sm, "run_rollup", lambda conn, store, level, key, now: calls.append((level, key)) or {"action": "written"})
    conn = _Conn(rows)
    out = sp.chain_rollup(["codex:a", "codex:b", "codex:gone"], now=NOW, conn_factory=lambda: conn)
    assert calls == [("day", "2026-12-14"), ("day", "2026-12-15"), ("day", "2026-12-21"),
                     ("week", "2026-W51"), ("week", "2026-W52"), ("project", "P1")]
    assert out["affected"] == {"day": 3, "week": 2, "project": 1} and out["day"] == 3 and out["errors"] == 0 and conn.closed


def test_chain_rollup_error_does_not_raise_and_nothing_written(monkeypatch):
    monkeypatch.setenv("EP_EPISODE_ROLLUP", "1")
    assert sp.chain_rollup([], now=NOW, conn_factory=lambda: pytest.fail("no db")) == {"skipped": "nothing_written"}
    monkeypatch.setattr(sm, "DbStore", lambda conn: "store")
    monkeypatch.setattr(sm, "run_rollup", lambda *a: 1 / 0)
    out = sp.chain_rollup(["codex:a"], now=NOW, conn_factory=lambda: _Conn({"codex:a": ("2026-12-14", "2026-12-14", [])}))
    assert out["errors"] == 2 and out["day"] == 0   # day 与 week 各失败一次，project 无


def test_plan_defers_oversized_sessions():
    r = run_classify([cand(1, hours_ago=5, chars=900000), cand(2, hours_ago=6)])
    chosen, rest = sp.plan(r["pending"], 10 ** 9, 10, max_session_tokens=40000)
    assert [c["key"] for c in chosen] == ["codex:sess0002"] and rest[0]["key"] == "codex:sess0001"


# ---- C2 / C3 ----
def test_failure_count_resets_when_the_session_has_new_events():
    """C2：失败次数按"同一批事件"累计；换了新事件就从 1 开始（旧实现先覆盖 last_at 再比较，永远不清零）。"""
    st = {}
    old, new = cand(1, hours_ago=8), cand(1, hours_ago=4)
    for _ in range(2):
        sp._record(st, old, None, NOW, err="timeout")
    assert st[old["key"]]["fails"] == 2
    sp._record(st, new, None, NOW, err="timeout")        # 新事件：重新计数
    assert st[old["key"]]["fails"] == 1
    sp._record(st, new, None, NOW, err="timeout")
    sp._record(st, new, None, NOW, err="timeout")
    assert st[old["key"]]["fails"] == 3


def test_three_failures_on_the_same_events_cool_down_24h_and_new_events_lift_it():
    st = {}
    c = cand(1, hours_ago=8)
    for _ in range(3):
        sp._record(st, c, None, NOW, err="timeout")
    assert run_classify([c], state=st)["skipped"]["cooling_down"] == 1
    newer = cand(1, hours_ago=4)                           # 会话又有了新事件：立即可选
    assert [x["key"] for x in run_classify([newer], state=st)["pending"]] == [newer["key"]]


def test_non_model_exceptions_count_toward_consecutive_failures():
    """C3：输出校验类异常也要停下，不能每个会话都白调一次模型。"""
    calls = []

    def runner(c):
        calls.append(c["key"])
        raise ValueError("bad output")
    res = sp.run_pending(mk(8), runner=runner, now=NOW, workers=1, state={})
    assert res["stopped"] == "blocked:error_ValueError" and len(calls) == 3 and res["errors"] == 3


def test_a_success_resets_the_non_model_failure_streak():
    n = {"i": 0}

    def runner(c):
        n["i"] += 1
        if n["i"] % 3 == 0:
            return {"action": "written", "calls": 1}
        raise ValueError("bad output")
    res = sp.run_pending(mk(9), runner=runner, now=NOW, workers=1, state={})
    assert res["stopped"] is None and res["errors"] == 6 and res["written"] == 3


def test_recall_eval_workspaces_are_not_summarized():
    c = [cand(1), cand(2, project_path="/private/var/folders/T/ep-recall-eval-ab12"), cand(3, project_path="/tmp/ep-recall-grade-x/")]
    r = run_classify(c)
    assert [x["key"] for x in r["pending"]] == ["codex:sess0001"] and r["skipped"]["synthetic"] == 2


def test_hourly_summaries_extract_intents_only_when_enabled(monkeypatch):
    monkeypatch.setenv("EP_FORWARD_INTENTS", "0")
    assert sm.intent_hook() is None
    monkeypatch.setenv("EP_FORWARD_INTENTS", "1")
    monkeypatch.delenv("EP_FORWARD_INTENTS_STORE", raising=False)
    assert callable(sm.intent_hook())


def test_every_candidate_query_leaves_out_eval_and_probe_workspaces(monkeypatch):
    seen = []

    class Cur:
        def execute(self, sql, _args): seen.append(sql)
        def fetchall(self): return []

    class Conn:
        def cursor(self): return Cur()
        def rollback(self): pass
        def close(self): pass
    monkeypatch.setattr(sm, "_open_readonly", lambda: Conn())
    for level in ("session", "day", "week", "project"):
        assert sm.dry_run_candidates(level, "2026-12-10", None, None, NOW) == []
    assert seen and all(sm.REAL_WORK_SQL in sql for sql in seen)
