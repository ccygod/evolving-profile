"""K1 夜间配对重放的调度外壳：时间窗、一晚一次、预算、探活、执行、入账，结果落状态文件。

只在 Asia/Shanghai 的 nightly.window_start–window_end（默认 00:10–05:00）之间跑；机器本地时区不参与判断。
“今晚”= 上海日期。开跑前先把这一晚记为 running 写盘，所以守护进程重启、子进程被杀都不会同一晚再跑。

跳过（不算失败，不重试）：
  skipped: disabled                 总开关 EP_UTILITY_NIGHTLY=0
  skipped: no_executor              没有任何已配置的模型
  skipped: no_cross_family_judge    找不到与执行模型不同家族的裁判（不用同家族硬跑）
  skipped: budget_paused            每日 token 护栏要求后台暂停
  skipped: probe_failed             执行或裁判端点探活失败（欠费、401、地址不对）
  skipped: no_eligible_turns        没有可重放的新轮次

上限：每晚轮数 min(replay.nightly_max_turns, EP_UTILITY_NIGHTLY_MAX_TURNS)；词元（执行+裁判+探活合计）
min(replay.nightly_max_tokens, EP_UTILITY_NIGHTLY_MAX_TOKENS)；墙钟 nightly.max_runtime_s 且不越过时间窗末尾。

状态文件（<状态根>/eval/utility/nightly/）：state.json（最近一晚），runs.jsonl（每晚一行）。
不写密钥、不写地址；模型只记槽位、名字、模型名与家族。降级（K6 demotion.apply_enabled）不在这里执行。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import utility_config as C
from . import utility_endpoints as E

SCHEMA = "ep.utility.nightly.v1"
SWITCH_ENV = "EP_UTILITY_NIGHTLY"
MAX_TURNS_ENV = "EP_UTILITY_NIGHTLY_MAX_TURNS"
MAX_TOKENS_ENV = "EP_UTILITY_NIGHTLY_MAX_TOKENS"
HARD_MAX_TURNS = 12
HARD_MAX_TOKENS = 400_000

NIGHTLY_DEFAULTS = {"timezone": "Asia/Shanghai", "window_start": "00:10", "window_end": "05:00",
                    "max_runtime_s": 4800, "probe_timeout_s": 30, "probe_max_tokens": 16, "evidence_target_pairs": 200,
                    "followup_rounds": 1}


def nightly_cfg(cfg: dict) -> dict:
    return {**NIGHTLY_DEFAULTS, **(cfg.get("nightly") or {})}


def state_dir(root: Path | str | None = None) -> Path:
    return Path(root or C.state_root()) / "eval" / "utility" / "nightly"


# ---------------------------------------------------------------- 开关与上限

def enabled(environ=None) -> bool:
    environ = os.environ if environ is None else environ
    return str(environ.get(SWITCH_ENV, "1")).strip().lower() not in ("0", "false", "off", "no")


def _int_env(environ, name: str) -> int | None:
    try:
        value = int(str(environ.get(name, "")).strip())
    except ValueError:
        return None
    return value if value >= 0 else None


def limits(cfg: dict, environ=None) -> dict:
    """配置值与环境开关只能把上限调小，不能越过 12 轮 / 40 万词元。"""
    environ = os.environ if environ is None else environ
    turns = min(HARD_MAX_TURNS, int(cfg["replay"]["nightly_max_turns"]))
    tokens = min(HARD_MAX_TOKENS, int(cfg["replay"]["nightly_max_tokens"]))
    t_env, k_env = _int_env(environ, MAX_TURNS_ENV), _int_env(environ, MAX_TOKENS_ENV)
    if t_env is not None:
        turns = min(turns, t_env)
    if k_env is not None:
        tokens = min(tokens, k_env)
    return {"max_turns": turns, "max_tokens": tokens}


# ---------------------------------------------------------------- 时间窗

def _hm(text: str) -> _dt.time:
    h, m = str(text).split(":", 1)
    return _dt.time(int(h), int(m))


def local_now(now_utc: _dt.datetime, ncfg: dict) -> _dt.datetime:
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    return now_utc.astimezone(ZoneInfo(ncfg["timezone"]))


def in_window(now_utc: _dt.datetime, ncfg: dict) -> bool:
    t = local_now(now_utc, ncfg).time()
    return _hm(ncfg["window_start"]) <= t < _hm(ncfg["window_end"])


def night_key(now_utc: _dt.datetime, ncfg: dict) -> str:
    """窗口在午夜之后，所以“这一晚”就是窗口所在的上海日期。"""
    return local_now(now_utc, ncfg).date().isoformat()


def window_end_utc(now_utc: _dt.datetime, ncfg: dict) -> _dt.datetime:
    loc = local_now(now_utc, ncfg)
    end = _dt.datetime.combine(loc.date(), _hm(ncfg["window_end"]), tzinfo=loc.tzinfo)
    return end.astimezone(_dt.timezone.utc)


# ---------------------------------------------------------------- 状态文件

def load_state(root=None) -> dict:
    try:
        data = json.loads((state_dir(root) / "state.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save_state(record: dict, root=None) -> None:
    _atomic_write(state_dir(root) / "state.json", {"schema": SCHEMA, "last_night": record.get("night"), "last_run": record})


def append_run(record: dict, root=None) -> None:
    path = state_dir(root) / "runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_runs(root=None, limit: int = 400) -> list[dict]:
    path = state_dir(root) / "runs.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


# ---------------------------------------------------------------- 词元与墙钟上限

class NightlyLimit(Exception):
    """词元或墙钟到顶。由 _Metered 抛出，转换成 run_pack 认识的 BudgetPaused 由 _as_budget_pause 处理。"""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class Meter:
    """合计词元与墙钟。生成回答只能用到 run_share 的额度，余下留给裁判，免得答完了却没钱判。

    check() 不留粘滞状态：每次按当时的合计与时钟判断；hits 记下每种到顶原因出现过没有。"""

    def __init__(self, cap: int, deadline: float, clock: Callable[[], float], *, run_share: float = 0.7):
        self.cap, self.deadline, self.clock = int(cap), float(deadline), clock
        self.run_cap = int(self.cap * float(run_share))
        self.tokens = {"probe": 0, "run": 0, "judge": 0}
        self.hits: list[str] = []

    @property
    def total(self) -> int:
        return sum(self.tokens.values())

    def check(self, phase: str = "judge") -> None:
        reason = None
        if self.total >= (self.run_cap if phase == "run" else self.cap):
            reason = "token_cap"
        elif self.clock() >= self.deadline:
            reason = "deadline"
        if reason:
            if reason not in self.hits:
                self.hits.append(reason)
            raise NightlyLimit(reason)

    @property
    def stopped(self) -> str | None:
        return self.hits[-1] if self.hits else None


def affordable_followups(follow: list[dict], result_of: Callable[[dict], dict | None], meter: Meter, *, run_calls: int,
                         judged: int) -> tuple[list[dict], int]:
    """跟进轮只接剩余额度判得完的任务：先把全部单删臂答完再判，额度会在判到一半时用光，答完没判的全作废。
    单价取本晚前几轮的实际均值；没有可用均值时不裁。至少保留一个任务。返回 (留下的任务, 放下的任务数)。"""
    if not run_calls or not judged:
        return follow, 0
    per_run, per_pair = meter.tokens["run"] / run_calls, meter.tokens["judge"] / judged
    left, kept = float(meter.cap - meter.total), []
    for task in follow:
        result = result_of(task) or {}
        drops = len(result.get("extra_arms") or [])
        runs = int(task["runs_max"] if result.get("escalate") else task["runs_initial"])
        extra = runs - int(task["runs_initial"])  # 整体对照补跑的次数（两臂各一份，合一次裁判）
        cost = drops * runs * (per_run + per_pair) + extra * (2 * per_run + per_pair)
        if kept and cost > left:
            continue
        kept.append(task)
        left -= cost
    return kept, len(follow) - len(kept)


def _budget_pause_type():
    from .utility_model import BudgetPaused
    return BudgetPaused


class MeteredExecutor:
    """给 run_pack 用：调用前查上限，到顶时抛 BudgetPaused 的子类，run_pack 会写断点、按 paused 返回。"""

    def __init__(self, inner, meter: Meter):
        self.inner, self.meter, self.model = inner, meter, getattr(inner, "model", "")
        self.limit_hit: str | None = None

    def complete(self, prompt: str) -> dict:
        try:
            self.meter.check("run")
        except NightlyLimit as stop:
            self.limit_hit = stop.kind
            raise _limit_pause(stop.kind) from None
        out = self.inner.complete(prompt)
        self.meter.tokens["run"] += int(out.get("tokens") or 0)
        return out


def _limit_pause(kind: str):
    BudgetPaused = _budget_pause_type()

    class _Limit(BudgetPaused):
        pass

    err = _Limit(kind, "utility_nightly")
    err.nightly_limit = kind
    return err


class MeteredJudge:
    """给 BlindJudge 的 judge_fn：调用失败（超时、4xx/5xx）当作这一轮作废（返回空串），不中断整批入账。"""

    def __init__(self, inner, meter: Meter):
        self.inner, self.meter, self.model = inner, meter, getattr(inner, "model", "")
        self.errors = 0

    def __call__(self, prompt: str) -> str:
        self.meter.check()  # NightlyLimit 向上抛，由入账外层接住
        try:
            out = self.inner.complete(prompt)
        except (OSError, ValueError):
            self.errors += 1
            return ""
        self.meter.tokens["judge"] += int(out.get("tokens") or 0)
        return str(out.get("text") or "")


# ---------------------------------------------------------------- 默认依赖（真实调用；测试全部注入替身）

def default_executor(spec: dict, *, caller: str, timeout: float):
    from .utility_model import ChatExecutor
    return ChatExecutor(spec["base_url"], spec["api_key"], spec["model"], caller=caller, timeout=timeout)


def default_probe(spec: dict, *, caller: str, timeout: float, max_tokens: int) -> dict:
    """一次极小的调用：只问一个字。失败时只记异常类型与 HTTP 状态码，不记地址、不记返回体。"""
    from . import http_identity  # noqa: F401
    from .llm_entry import BACKGROUND, call_model, chat_completions_url
    body = json.dumps({"model": spec["model"], "messages": [{"role": "user", "content": "ping"}],
                       "max_tokens": int(max_tokens), "temperature": 0}).encode()
    req = urllib.request.Request(chat_completions_url(spec["base_url"]), data=body, method="POST",
                                 headers={"Authorization": "Bearer " + spec["api_key"], "Content-Type": "application/json"})
    with call_model(req, timeout=timeout, caller=caller, priority=BACKGROUND, max_attempts=2, retry_timeouts=False) as resp:
        data = json.loads(resp.read())
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
        raise ValueError("probe_response_without_choices")
    return {"tokens": int((data.get("usage") or {}).get("total_tokens") or 0)}


def default_budget_check() -> None:
    from .llm_entry import BudgetPaused  # noqa: F401
    from llm_budget_guard import ensure_background_allowed  # 已由 llm_entry 放进 sys.path
    ensure_background_allowed(caller="utility_nightly")


def default_inputs(cfg: dict, root: Path) -> tuple[dict, dict, set]:
    """(turns, signals_by_check, 已重放 check_id)。只读。"""
    from . import utility_data as D
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=int(cfg["data"]["window_days"]))
    turns = D.load_turns(ingress=D.load_ingress(), since=since)
    by_check = D.signals_by_check(D.load_signals())
    from .utility_credits import replayed_check_ids_ro
    # 两个队列的已重放轮都算（排错队列表不存在时与只读 pair_results 相同）
    replayed: set = replayed_check_ids_ro(C.resolve_path(cfg, "credits_db"))
    return turns, by_check, replayed


def _error_label(error: BaseException) -> str:
    code = getattr(error, "code", None)
    return f"{type(error).__name__}" + (f":{code}" if isinstance(code, int) else "")


def _scrub(text: str) -> str:
    import re
    return re.sub(r"https?://\S+", "<url>", re.sub(r"(?i)(bearer\s+|sk-)[A-Za-z0-9._-]+", "<redacted>", text))


def count_pairs(db: Path) -> int:
    import sqlite3
    if not Path(db).exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return int(conn.execute("SELECT count(*) FROM pair_results WHERE revoked_at IS NULL").fetchone()[0])
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


# ---------------------------------------------------------------- 一晚

def tick(*, root: Path | str | None = None, cfg: dict | None = None, now_utc: _dt.datetime | None = None, environ=None,
         clock: Callable[[], float] = time.monotonic, budget_check: Callable[[], None] | None = None,
         probe: Callable[..., dict] | None = None, make_executor: Callable[..., Any] | None = None,
         load_inputs: Callable[[dict, Path], tuple] | None = None, log: Callable[[str], None] = lambda _m: None) -> dict:
    """守护进程每次轮询调用一次。不在窗口或今晚已跑过时立即返回 status=idle（不写盘）。"""
    environ = os.environ if environ is None else environ
    root = Path(root or C.state_root())
    cfg = cfg or C.load_config()
    ncfg = nightly_cfg(cfg)
    now_utc = now_utc or _dt.datetime.now(_dt.timezone.utc)
    if not enabled(environ):
        return {"status": "idle", "reason": "disabled", "switch": SWITCH_ENV}
    if not in_window(now_utc, ncfg):
        return {"status": "idle", "reason": "outside_window"}
    night = night_key(now_utc, ncfg)
    state = load_state(root)
    if state.get("last_night") == night:
        return {"status": "idle", "reason": "already_ran_tonight", "night": night,
                "last_status": (state.get("last_run") or {}).get("status")}

    lim = limits(cfg, environ)
    record: dict = {"schema": SCHEMA, "night": night, "timezone": ncfg["timezone"],
                    "started_at": now_utc.isoformat(timespec="seconds"), "status": "running", "skip_reason": None,
                    "limits": lim, "pairs_ingested": 0, "tokens": {"probe": 0, "run": 0, "judge": 0, "total": 0}}
    save_state(record, root)  # 先占住今晚：之后任何退出都不会让同一晚再跑

    def finish(status: str, skip_reason: str | None = None, **extra) -> dict:
        record.update(status=status, skip_reason=skip_reason,
                      finished_at=_dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), **extra)
        save_state(record, root)
        append_run(record, root)
        out = {"status": status, "night": night}
        if skip_reason:
            out["skip_reason"] = skip_reason
        for key in ("pairs_ingested", "tokens", "detail"):
            if key in record:
                out[key] = record[key]
        return out

    BudgetPaused = _budget_pause_type()
    held: dict = {}
    try:
        ends = E.resolve(cfg, root, environ)
        record["executor"], record["judge"] = E.public(ends["executor"]), E.public(ends["judge"])
        if ends.get("notes"):
            record["notes"] = ends["notes"]
        if ends["reason"]:
            return finish("skipped", ends["reason"], detail={"families_seen": ends.get("families_seen")})

        try:
            (budget_check or default_budget_check)()
        except BudgetPaused as paused:
            return finish("skipped", "budget_paused", detail={"tier": getattr(paused, "tier", None)})

        turns, by_check, replayed = (load_inputs or default_inputs)(cfg, root)
        from . import utility_run as R
        p = R.plan(cfg, turns, by_check, replayed=replayed, max_turns=lim["max_turns"], max_tokens=lim["max_tokens"],
                   environ=environ)
        record["planned"] = {"turns": len(p["tasks"]), "pool": p["selection"]["pool_size"],
                             "estimated_tokens": p["estimate"]["expected_tokens"],
                             "by_stratum": {s: sum(1 for t in p["tasks"] if t["stratum"] == s) for s in ("high_leverage", "control")},
                             "sandbox_needed": p["sandbox_needed"]}
        if p["selection"].get("split"):
            record["planned"]["by_queue"] = {q: sum(1 for t in p["tasks"] if t.get("queue") == q) for q in ("overall", "debug")}
        runnable = [t for t in p["tasks"] if not t.get("needs_sandbox")]
        if not runnable:
            return finish("skipped", "no_eligible_turns", detail={"max_turns": lim["max_turns"]})

        timeout = float(cfg["replay"]["request_timeout_s"])
        meter = held["meter"] = Meter(lim["max_tokens"],
                      clock() + min(float(ncfg["max_runtime_s"]), max(0.0, (window_end_utc(now_utc, ncfg) - now_utc).total_seconds())),
                      clock)
        probe_fn = probe or (lambda spec, caller: default_probe(spec, caller=caller, timeout=float(ncfg["probe_timeout_s"]),
                                                               max_tokens=int(ncfg["probe_max_tokens"])))
        for role, spec in (("executor", ends["executor"]), ("judge", ends["judge"])):
            try:
                res = probe_fn(spec, f"utility_nightly_probe_{role}") or {}
            except BudgetPaused as paused:
                return finish("skipped", "budget_paused", detail={"tier": getattr(paused, "tier", None), "at": f"probe_{role}"})
            except Exception as error:  # noqa: BLE001  欠费、401、地址不对：整晚跳过
                record["tokens"] = {**meter.tokens, "total": meter.total}
                return finish("skipped", "probe_failed", detail={"role": role, "error": _error_label(error)})
            meter.tokens["probe"] += int(res.get("tokens") or 0)

        factory = make_executor or (lambda spec, caller: default_executor(spec, caller=caller, timeout=timeout))
        ex = MeteredExecutor(factory(ends["executor"], "utility_replay"), meter)
        jx = MeteredJudge(factory(ends["judge"], "utility_judge"), meter)
        from . import utility_judge as J
        from . import utility_select as S
        from .utility_credits import CreditStore
        if C.feature_enabled(cfg, "judge_scale_v2", environ):
            judge = J.ScaleJudge(jx, judge_model=ends["judge"]["model"], exec_model=ends["executor"]["model"],
                                 require_different_family=cfg["judge"]["require_different_family"],
                                 swap_positions=cfg["judge"]["swap_positions"],
                                 tie_band=float(cfg["judge_scale_v2"]["tie_band"]))
            record["judge_scale"] = "v2"
        else:
            judge = J.BlindJudge(jx, judge_model=ends["judge"]["model"], exec_model=ends["executor"]["model"],
                                 require_different_family=cfg["judge"]["require_different_family"],
                                 swap_positions=cfg["judge"]["swap_positions"])
        pack = C.resolve_path(cfg, "replay_dir") / f"nightly-{night}"
        S.write_pack(runnable, pack, {"at": now_utc.isoformat(), "night": night, "source": "utility_nightly"})
        db = C.resolve_path(cfg, "credits_db")
        before = count_pairs(db)
        store = CreditStore(db)
        batch = f"nightly-{night}"
        rounds: list[dict] = []
        stop: str | None = None
        tasks_this_round = runnable
        try:
            for _rnd in range(1 + max(0, int(ncfg["followup_rounds"]))):
                ex.limit_hit = None
                res = R.run_pack(pack, ex, cfg, token_cap=lim["max_tokens"], log=log)
                rnd_rec: dict = {"tasks": len(tasks_this_round), "run": {k: res[k] for k in ("status", "tokens", "calls")},
                                 "failed_tasks": len(res["failed_tasks"])}
                if res["status"] == "paused" and not ex.limit_hit:
                    rounds.append(rnd_rec)
                    stop = "budget_paused"  # 护栏要求后台暂停：裁判也会被拒，不再入账
                    break
                try:
                    summary = R.ingest_pack(pack, store, cfg, judge=judge, batch_id=batch)
                    rnd_rec["ingest"] = {k: summary[k] for k in ("ingested", "pending", "events", "followups", "escalations", "outcomes")}
                    if "by_queue" in summary:
                        rnd_rec["ingest"]["by_queue"] = summary["by_queue"]
                except NightlyLimit as hit:
                    rnd_rec["ingest"] = {"interrupted": hit.kind}
                    stop = hit.kind
                except BudgetPaused:
                    rnd_rec["ingest"] = {"interrupted": "budget_paused"}
                    stop = "budget_paused"
                rounds.append(rnd_rec)
                if stop or ex.limit_hit:
                    stop = stop or ex.limit_hit
                    break
                # 跟进轮：只对整体有差异、需要单删臂或补跑的任务。把任务包清单缩到这些任务，
                # 已入账的配对不会重复计数（INSERT OR IGNORE），裁判也只重判这几项。
                follow = [t for t in tasks_this_round
                          if (lambda r: bool(r and (r.get("extra_arms") or r.get("escalate"))))(S.load_result(pack, t["task_id"]))]
                if not follow:
                    break
                follow, deferred = affordable_followups(follow, lambda t: S.load_result(pack, t["task_id"]), meter,
                                                        run_calls=sum(r["run"]["calls"] for r in rounds),
                                                        judged=sum(r["ingest"]["ingested"] for r in rounds))
                if deferred:
                    rnd_rec["followups_deferred"] = deferred
                S.write_pack(follow, pack, {"at": now_utc.isoformat(), "night": night, "source": "utility_nightly", "followup": True})
                tasks_this_round = follow
        finally:
            store.close()
        pairs = count_pairs(db) - before
        record["tokens"] = {**meter.tokens, "total": meter.total}
        record["pairs_ingested"] = pairs
        record["rounds"] = rounds
        record["judge_call_errors"] = jx.errors
        record["batch_id"] = batch
        if stop == "budget_paused":
            return finish("partial", None, stopped_by="budget_paused")
        if stop:
            return finish("partial", None, stopped_by=stop)
        return finish("ok")
    except Exception as error:  # noqa: BLE001  记下就结束这一晚；不抛给守护进程，也不让它退避重试
        if held.get("meter"):
            record["tokens"] = {**held["meter"].tokens, "total": held["meter"].total}
        return finish("failed", None, detail={"error": _error_label(error), "message": _scrub(str(error))[:160]})


# ---------------------------------------------------------------- 状态投影（只读；状态服务 /api/ep7/utility 用）

_LAST_FIELDS = ("night", "status", "skip_reason", "stopped_by", "pairs_ingested", "started_at", "finished_at",
                "executor", "judge", "detail", "limits")


def progress_view(root=None, cfg: dict | None = None, *, pairs_total: int | None = None,
                  now_utc: _dt.datetime | None = None, pace_nights: int = 7) -> dict:
    """最近一晚的结果 + 离 evidence_target_pairs 还差多少、按近 pace_nights 晚的速度哪天到。读不到文件时给空值，不抛错。"""
    cfg = cfg or C.load_config()
    ncfg = nightly_cfg(cfg)
    now_utc = now_utc or _dt.datetime.now(_dt.timezone.utc)
    state = load_state(root)
    last = state.get("last_run") if isinstance(state.get("last_run"), dict) else None
    last_view = None
    if last:
        last_view = {k: last.get(k) for k in _LAST_FIELDS}
        tokens = last.get("tokens") if isinstance(last.get("tokens"), dict) else {}
        last_view["tokens"] = {k: int(tokens.get(k) or 0) for k in ("probe", "run", "judge", "total")}
        last_view["planned_turns"] = (last.get("planned") or {}).get("turns") if isinstance(last.get("planned"), dict) else None
        if last.get("status") == "running":
            try:
                started = _dt.datetime.fromisoformat(str(last.get("started_at")))
                if (now_utc - started).total_seconds() > float(ncfg["max_runtime_s"]) + 3600:
                    last_view["status"] = "interrupted"  # 占住了那一晚但没写完：子进程被杀或机器休眠
            except (TypeError, ValueError):
                pass
    if pairs_total is None:
        pairs_total = count_pairs(C.resolve_path(cfg, "credits_db"))
    target = int(ncfg["evidence_target_pairs"])
    today = local_now(now_utc, ncfg).date()
    first = today - _dt.timedelta(days=pace_nights - 1)
    recent = {}
    for row in read_runs(root):
        try:
            night = _dt.date.fromisoformat(str(row.get("night")))
        except ValueError:
            continue
        if first <= night <= today:
            recent[night] = row  # 同一晚只算最后一条
    pairs_recent = sum(int(r.get("pairs_ingested") or 0) for r in recent.values())
    pace = pairs_recent / float(pace_nights)
    remaining = max(0, target - int(pairs_total))
    import math
    eta_nights, eta_date = None, None
    if remaining == 0:
        eta_nights = 0
    elif pace > 0:
        eta_nights = math.ceil(remaining / pace)
        eta_date = (today + _dt.timedelta(days=eta_nights)).isoformat()
    return {
        "switch_env": SWITCH_ENV,
        "window": {"timezone": ncfg["timezone"], "start": ncfg["window_start"], "end": ncfg["window_end"]},
        "state_present": bool(state),
        "last_night": last_view,
        "progress": {"pairs_total": int(pairs_total), "target_pairs": target, "pairs_remaining": remaining,
                     "reached": remaining == 0, "pace_window_nights": pace_nights,
                     "nights_recorded_in_window": len(recent), "pairs_in_window": pairs_recent,
                     "pace_pairs_per_night": round(pace, 2), "eta_nights": eta_nights, "eta_date": eta_date},
    }
