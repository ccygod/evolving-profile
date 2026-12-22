"""新修订生效后的自动盯梢与回滚（R7 第 2 节第 3 条）。

每条自动生效的修订进入“观察期”（默认 50 轮相关对话或 14 天，先到为准）。同一类（同一篇目标文档，
与 J9 按领域攒批 / 冷却的“领域”一致）同一时间只观察一条，其余排队，前一条结束后再开始。

两级检测：
* 一级 · 确定性熔断（命中即回滚）：
    scope     这次生效的提交改了目标文档以外的正文（越权），或改进了只读目录；
    empty     目标文档被改空、或按条编号的文档现行条目变成 0（静默空输出）；
    golden    观察期内知识库黄金题集比生效前变差（前 3 命中数或 MRR 下降，题集不变时才比）；
    errors    观察期内知识平面报错 / 被拦记录的日均数暴涨（≥ errors_ratio 倍基线且 ≥ errors_min 条）。
* 二级 · 负面反馈累积：伯努利 CUSUM（Page 1954 的序贯检验）。每一轮相关对话记 x=1（之后出现了纠正、明确否定、重问，
  或点名这篇文档的纠正 / 冲突信号）或 x=0；
    S_n = max(0, S_{n-1} + x·ln(p1/p0) + (1−x)·ln((1−p1)/(1−p0)))，S_n ≥ cusum_h 且负面数 ≥ min_negatives 时报警。
  p0（基线负面率）= 修订前 baseline_days 天内同一文档相关对话的负面率，用全局负面率作先验平滑（prior_weight 轮）；
  p1 = min(0.9, max(p0·cusum_ratio, p0 + cusum_min_delta))，即“要盯住的变差幅度”。
  参数含义与默认值下的误回滚率 / 发现速度见 scripts/revision-watch-sim.py 与报告。

触发回滚：走 revision_lineage 的撤销与后代处理，写一条记录（什么修订、为什么、证据计数），同一改动（指纹相同）
suppress_days 天内不再重提（自动复盘起草出同一改动时直接跳过）。全程自动；记录里可一键恢复（restore）。
观察期平安度过且相关对话 ≥ verify_min_turns → “已验证”，last_verified() 给别处取“上一个验证过的版本”；
对话太少就到期的记 lapsed（证据不足），不冒充已验证。

开关 ``revisions.revision_watch``：off（默认）/ shadow（照常判定，只记录“会不会回滚”，不撤销、不抑制、不排队）/ on。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Callable

try:
    from .quiet_failures import note as _note_quiet
except ImportError:  # some command-line tools import this directory's modules without the package
    from quiet_failures import note as _note_quiet  # type: ignore

try:
    from . import revision_lineage as rl
except ImportError:  # 直接以脚本目录导入
    import revision_lineage as rl  # type: ignore

WDEFAULTS: dict[str, Any] = {
    "watch_turns": 50,             # 观察期：相关对话轮数
    "watch_days": 14,              # 观察期：天数（与轮数先到为准）
    "watch_kinds": ["kb_auto_reflect", "kb_rule_revision", "kb_doc_merge"],  # 进入观察的修订类别
    "baseline_days": 30,           # 基线窗口：修订前多少天
    "prior_weight": 20,            # 基线平滑：全局负面率当作多少轮先验
    "global_floor": 0.02,          # 基线负面率下限（防 p0 过小导致一次负面就报警）
    "cusum_ratio": 3.0,            # 要盯住的变差：负面率升到基线的几倍
    "cusum_min_delta": 0.15,       # ……或至少高出基线多少（取两者较大）
    "cusum_h": 5.0,                # 报警阈值（越大越不容易误回滚、发现越慢）
    "min_negatives": 4,            # 报警还要求观察期内至少这么多条负面
    "errors_ratio": 3.0,           # 熔断：报错日均数是基线的几倍
    "errors_min": 5,               # 熔断：观察期内报错至少这么多条
    "verify_min_turns": 10,        # 观察期满时相关对话少于这个数：记“证据不足、到期结束”（lapsed），不算已验证
    "suppress_days": 30,           # 回滚后同一改动多少天内不再重提
    "tick_minutes": 30,            # 巡检最短间隔（挂在知识平面的自动生效检查上）
}
NEG_TYPES = ("correction", "explicit_negative", "reask")
LOG = "watch-log.jsonl"
SUPPRESS = "suppressed.jsonl"
TICK_STATE = "watch-tick.json"
WATCHING, QUEUED, VERIFIED, ROLLED_BACK, SHADOW_FLAG, FAILED, RESTORED, LAPSED = (
    "watching", "queued", "verified", "rolled_back", "shadow_would_rollback", "rollback_failed", "restored", "lapsed")
TERMINAL = (VERIFIED, ROLLED_BACK, FAILED, RESTORED, LAPSED, "shadow_ended")


def wcfg(cfg: dict | None) -> dict:
    out = json.loads(json.dumps(WDEFAULTS))
    for k, v in ((cfg or {}).get("revisions") or {}).items():
        if k in out:
            out[k] = v
    return out


def watch_status(rev: dict) -> str | None:
    return rev.get("last_status")


def _watch_started(rev: dict) -> _dt.datetime | None:
    for h in reversed(rev.get("history") or []):
        if h.get("status") == WATCHING:
            return rl.parse(h.get("at"))
    return None


def busy(revs: dict, cls: str, exclude: str = "") -> dict | None:
    for r in revs.values():
        if r.get("cls") == cls and r.get("rev") != exclude and r.get("status") == "active" and watch_status(r) == WATCHING:
            return r
    return None


def on_register(kp, rev: dict, cfg: dict | None = None, at: _dt.datetime | None = None) -> str | None:
    """新修订登记后：按开关与类别决定观察 / 排队。返回写下的状态。"""
    cfg = cfg if cfg is not None else kp.load_config()
    mode = rl.watch_mode(cfg)
    w = wcfg(cfg)
    if mode == "off" or rev.get("kind") not in w["watch_kinds"]:
        return None
    revs = rl.load(kp)
    other = busy(revs, rev.get("cls") or rev.get("target"), exclude=rev["rev"])
    status = QUEUED if (other and mode == "on") else WATCHING
    rl.set_status(kp, rev["rev"], status, at=at, mode=mode, behind=(other or {}).get("rev"))
    return status


# --------------------------------------------------------------------------- 二级：伯努利 CUSUM（纯函数）

def p1_for(p0: float, w: dict) -> float:
    return min(0.9, max(p0 * float(w["cusum_ratio"]), p0 + float(w["cusum_min_delta"])))


def cusum(xs: list[int], p0: float, p1: float, h: float, min_neg: int = 0) -> dict:
    """逐轮累积；返回 {stat, peak, alarm_at（第几轮报警，1 起；没报警为 None）, negatives}。"""
    p0 = min(max(p0, 1e-4), 0.99)
    p1 = min(max(p1, p0 + 1e-4), 0.999)
    up, down = math.log(p1 / p0), math.log((1 - p1) / (1 - p0))
    s, peak, neg, alarm = 0.0, 0.0, 0, None
    for i, x in enumerate(xs, 1):
        neg += 1 if x else 0
        s = max(0.0, s + (up if x else down))
        peak = max(peak, s)
        if alarm is None and s >= h and neg >= min_neg:
            alarm = i
    return {"stat": round(s, 3), "peak": round(peak, 3), "alarm_at": alarm, "negatives": neg}


# --------------------------------------------------------------------------- 数据来源（可注入，测试用假数据）

class DefaultProvider:
    """真实数据：相关对话 = 知识平面审计里检索命中 / 读取 / 钩子预读了目标文档的提问（按 check_id 去重）；
    负面 = 结果信号表（B7）里同一 check_id 的纠正 / 明确否定 / 重问，加上点名这篇文档 kb_id 的元认知纠正与冲突信号。
    全局负面率 = 同期 B7 负面信号数 / 提问入口记录的提问数。全部只读。"""

    def __init__(self, kp):
        self.kp = kp
        self._audit = None

    def _audit_rows(self) -> list[dict]:
        if self._audit is None:
            self._audit = self.kp._read_jsonl(self.kp.AUDIT_PATH, 200000)
        return self._audit

    def _signals(self, since: str, until: str) -> list[dict]:
        db = Path(self.kp.STATE_ROOT) / "eval" / "outcome-signals" / "signals.sqlite"
        if not db.exists():
            return []
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = conn.execute(f"SELECT check_id, at, type FROM signals WHERE type IN ({','.join('?' * len(NEG_TYPES))}) AND at>=? AND at<?",
                                (*NEG_TYPES, since, until)).fetchall()
            conn.close()
        except sqlite3.Error:
            return []
        return [{"check_id": r[0], "at": r[1], "type": r[2]} for r in rows]

    @staticmethod
    def _utc(d: _dt.datetime) -> str:
        return d.astimezone(_dt.timezone.utc).isoformat(timespec="seconds")

    def related_turns(self, target: str, kb_ids: list[str], since: _dt.datetime, until: _dt.datetime) -> list[dict]:
        _, _, doc = target.partition(":")  # kb:<mount>:<rel> → <mount>:<rel>
        rel = doc.partition(":")[2]
        turns: dict[str, dict] = {}
        for r in self._audit_rows():
            at = rl.parse(r.get("at"))
            cid = r.get("check_id")
            if not at or not cid or not (since <= at < until):
                continue
            a = r.get("action")
            hit = False
            if a == "kb_search":
                hit = any(h.get("doc") == doc for h in (r.get("hits") or [])) or doc in (r.get("top") or [])
            elif a == "kb_read":
                hit = f"{r.get('mount')}:{r.get('path')}" == doc or (r.get("kb_id") and r.get("kb_id") in kb_ids)
            elif a == "hook_probe":
                hit = any(rel in (s.get("paths") or []) and doc.startswith(f"{s.get('mount')}:") for s in (r.get("starts") or []))
            if hit and cid not in turns:
                turns[cid] = {"at": rl.iso(at), "check_id": cid, "negative": False}
        neg = {s["check_id"] for s in self._signals(self._utc(since), self._utc(until)) if s.get("check_id")}
        for t in turns.values():
            t["negative"] = t["check_id"] in neg
        try:
            cfg = self.kp.load_config()
            root = Path(self.kp._primary(cfg)["path"]).expanduser()
            notes = self.kp._meta_signals(root, rl.iso(since)).get("notes") or []
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("revision_watch.related_turns", quiet_exc)
            notes = []
        for n in notes:
            at = rl.parse(n.get("at"))
            if not at or not (since <= at < until) or n.get("kind") not in ("correction", "conflict"):
                continue
            if set(str(x) for x in (n.get("rules") or [])) & set(kb_ids):
                key = n.get("check_id") or f"note:{n.get('id')}"
                turns.setdefault(key, {"at": rl.iso(at), "check_id": key, "negative": True})["negative"] = True
        return sorted(turns.values(), key=lambda t: t["at"])

    def global_rate(self, since: _dt.datetime, until: _dt.datetime) -> tuple[int, int]:
        neg = len(self._signals(self._utc(since), self._utc(until)))
        turns = 0
        for r in self.kp._read_jsonl(Path(self.kp.STATE_ROOT) / "audit" / "prompt-ingress.jsonl", 200000):
            at = rl.parse(r.get("at"))
            if at and since <= at < until:
                turns += 1
        return neg, turns


# --------------------------------------------------------------------------- 一级：确定性熔断

def _rel(rev: dict) -> tuple[str, str]:
    _, _, doc = str(rev.get("target") or "").partition(":")
    mount, _, rel = doc.partition(":")
    return mount, rel


def breaker_scope(kp, rev: dict, cfg: dict, since: _dt.datetime, now: _dt.datetime) -> dict | None:
    commit = rev.get("commit")
    if not commit:
        return None
    m = kp._primary(cfg)
    _, rel = _rel(rev)
    try:
        files = kp._git(m["path"], "show", "--no-renames", "--name-only", "--format=", commit).stdout.split()
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("revision_watch.breaker_scope", quiet_exc)
        return None
    inbox = ((cfg.get("write") or {}).get("inbox_dir") or "inbox/").rstrip("/") + "/"
    extra = [f for f in files if f != rel and not f.startswith(inbox) and not f.startswith("meta/提案档案/")]
    ro = [f for f in files if any(f.startswith(d) for d in (m.get("readonly_dirs") or []))]
    if extra or ro:
        return {"check": "scope", "detail": f"这次生效还改了目标以外的正文：{', '.join((extra + ro)[:5])}", "count": len(extra) + len(ro)}
    return None


def breaker_empty(kp, rev: dict, cfg: dict, since: _dt.datetime, now: _dt.datetime) -> dict | None:
    m = kp._primary(cfg)
    _, rel = _rel(rev)
    p = Path(m["path"]).expanduser() / rel
    try:
        text = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {"check": "empty", "detail": f"目标文档 {rel} 已不存在", "count": 1}
    body = kp.parse_frontmatter(text)[1]
    if not body.strip():
        return {"check": "empty", "detail": f"目标文档 {rel} 正文为空", "count": 1}
    if rev.get("kind") == "kb_rule_revision" and not kp._entry_blocks(body.split(rl.HISTORY_HEAD, 1)[0].splitlines()):
        return {"check": "empty", "detail": f"按条编号的文档 {rel} 现行条目变成 0", "count": 1}
    return None


def _golden_num(v: Any) -> float:
    s = str(v or "0").split("/", 1)[0]
    try:
        return float(s)
    except ValueError:
        return 0.0


def breaker_golden(kp, rev: dict, cfg: dict, since: _dt.datetime, now: _dt.datetime) -> dict | None:
    rows = kp._read_jsonl(kp.GOLDEN_RESULTS_PATH, 2000)
    before = [r for r in rows if (rl.parse(r.get("at")) or now) < since]
    after = [r for r in rows if since <= (rl.parse(r.get("at")) or since - _dt.timedelta(1)) <= now]
    if not before or not after:
        return None
    b, a = before[-1], after[-1]
    if b.get("cases") != a.get("cases"):
        return None
    if _golden_num(a.get("hit_at_3_count")) < _golden_num(b.get("hit_at_3_count")) or (a.get("mrr") or 0) < (b.get("mrr") or 0) - 1e-9:
        return {"check": "golden", "detail": f"黄金题集变差：前3命中 {b.get('hit_at_3_count')}→{a.get('hit_at_3_count')}，MRR {b.get('mrr')}→{a.get('mrr')}",
                "count": 1}
    return None


def _is_error(r: dict) -> bool:
    a = str(r.get("action") or "")
    return a.endswith("_error") or a.endswith("_refused") or r.get("ok") is False


def breaker_errors(kp, rev: dict, cfg: dict, since: _dt.datetime, now: _dt.datetime) -> dict | None:
    w = wcfg(cfg)
    days = float(w["baseline_days"])
    base_from = since - _dt.timedelta(days=days)
    win, base = 0, 0
    for r in kp._read_jsonl(kp.AUDIT_PATH, 200000):
        at = rl.parse(r.get("at"))
        if not at or not _is_error(r):
            continue
        if since <= at < now:
            win += 1
        elif base_from <= at < since:
            base += 1
    span = max((now - since).total_seconds() / 86400, 1 / 24)
    rate_w, rate_b = win / span, max(base / days, 1 / days)
    if win >= int(w["errors_min"]) and rate_w >= float(w["errors_ratio"]) * rate_b:
        return {"check": "errors", "detail": f"观察期报错 {win} 条（日均 {rate_w:.1f}），基线日均 {base / days:.2f}", "count": win}
    return None


BREAKERS: list[Callable] = [breaker_scope, breaker_empty, breaker_golden, breaker_errors]


# --------------------------------------------------------------------------- 判定

def evaluate(kp, rev: dict, cfg: dict, provider, breakers: list[Callable] | None = None, now: _dt.datetime | None = None) -> dict:
    w = wcfg(cfg)
    now = now or rl.now_dt()
    start = _watch_started(rev) or rl.parse(rev.get("effective_from")) or now
    kb_ids = list(rev.get("refs") or [])
    turns = provider.related_turns(rev["target"], kb_ids, start, now)
    base_from = start - _dt.timedelta(days=float(w["baseline_days"]))
    base = provider.related_turns(rev["target"], kb_ids, base_from, start)
    gneg, gturns = provider.global_rate(base_from, start)
    g = max(float(w["global_floor"]), (gneg / gturns) if gturns else float(w["global_floor"]))
    k = float(w["prior_weight"])
    bneg = sum(1 for t in base if t.get("negative"))
    p0 = max(float(w["global_floor"]), (bneg + k * g) / (len(base) + k))
    p1 = p1_for(p0, w)
    xs = [1 if t.get("negative") else 0 for t in turns]
    c = cusum(xs, p0, p1, float(w["cusum_h"]), int(w["min_negatives"]))
    hits = []
    for b in (breakers if breakers is not None else BREAKERS):
        try:
            h = b(kp, rev, cfg, start, now)
        except Exception as error:  # noqa: BLE001  单个熔断检查坏了不拖垮巡检
            h = None
            kp.audit("write", "revision_watch_breaker_error", rev=rev["rev"], check=getattr(b, "__name__", "?"), error=str(error)[:200])
        if h:
            hits.append(h)
    elapsed = (now - start).total_seconds() / 86400
    return {"rev": rev["rev"], "started": rl.iso(start), "turns": len(xs), "negatives": c["negatives"],
            "baseline": {"turns": len(base), "negatives": bneg, "global_rate": round(g, 4), "p0": round(p0, 4), "p1": round(p1, 4)},
            "cusum": c, "breakers": hits, "elapsed_days": round(elapsed, 2),
            "trigger": "breaker" if hits else ("cusum" if c["alarm_at"] else None),
            "done": len(xs) >= int(w["watch_turns"]) or elapsed >= float(w["watch_days"])}


# --------------------------------------------------------------------------- 回滚、抑制、恢复

def _log(kp, row: dict) -> None:
    rl._append(kp, LOG, row)


def suppress(kp, rev: dict, days: float, at: _dt.datetime) -> None:
    if rev.get("fingerprint"):
        rl._append(kp, SUPPRESS, {"at": rl.iso(at), "event": "suppress", "fingerprint": rev["fingerprint"], "target": rev.get("target"),
                                  "rev": rev["rev"], "until": rl.iso(at + _dt.timedelta(days=days))})


def suppressed(kp, fingerprint: str, now: _dt.datetime | None = None) -> dict | None:
    """同一改动是否在“近期不再重提”期内。返回那条抑制记录或 None。"""
    if not fingerprint:
        return None
    now = now or rl.now_dt()
    cur: dict | None = None
    for r in rl._rows(kp, SUPPRESS):
        if r.get("fingerprint") != fingerprint:
            continue
        cur = r if r.get("event") == "suppress" else None
    if cur and (rl.parse(cur.get("until")) or now) > now:
        return cur
    return None


def _undo(kp, rev: dict) -> dict:
    u = rev.get("undo") or {}
    m = kp._primary(kp.load_config())
    head0 = kp._git(m["path"], "rev-parse", "HEAD").stdout.strip()
    try:
        if u.get("type") == "review_undo":
            res = kp.review_undo(u["commit"], host="revision_watch")
        elif u.get("type") == "git_revert":
            r = kp._git(m["path"], "revert", "--no-edit", u["commit"], timeout=180, env_extra=kp._unlock_env("revision_watch"))
            res = {"ok": r.returncode == 0, "log": (r.stdout + r.stderr)[-800:]}
            if not res["ok"]:
                kp._git(m["path"], "revert", "--abort")
            else:
                rl.on_undone(kp, [u["commit"]], host="revision_watch")
        else:
            return {"ok": False, "log": f"unknown_undo:{u.get('type')}"}
    except ValueError as error:
        return {"ok": False, "log": str(error)}
    if not res.get("ok"):
        return res
    lines = kp._git(m["path"], "rev-list", f"{head0}..HEAD").stdout.split()
    return {**res, "revert_commits": lines}


def rollback(kp, rev: dict, ev: dict, cfg: dict, now: _dt.datetime | None = None) -> dict:
    now = now or rl.now_dt()
    why = ev["trigger"]
    preview = rl.preview(kp, rev["rev"], cfg)
    rl._UNDO_REASON[rev["rev"]] = f"revision_watch:{why}"
    try:
        res = _undo(kp, rev)
    finally:
        rl._UNDO_REASON.pop(rev["rev"], None)
    rec = {"at": rl.iso(now), "event": "rollback" if res.get("ok") else "rollback_failed", "rev": rev["rev"], "kind": rev.get("kind"),
           "target": rev.get("target"), "commit": rev.get("commit"), "trigger": why, "evidence": _evidence(ev),
           "descendants": {"rebuild": preview.get("would", {}).get("rebuild"), "review": preview.get("would", {}).get("review")},
           "revert_commits": res.get("revert_commits") or [], "log": None if res.get("ok") else str(res.get("log") or "")[-300:],
           "restorable": bool(res.get("ok"))}
    _log(kp, rec)
    if res.get("ok"):
        rl.on_undone(kp, [rev["commit"]], host="revision_watch", cfg=cfg)  # 幂等：review_undo 的钩子已关过就跳过
        suppress(kp, rev, float(wcfg(cfg)["suppress_days"]), now)
        rl.set_status(kp, rev["rev"], ROLLED_BACK, at=now, trigger=why)
    else:
        rl.set_status(kp, rev["rev"], FAILED, at=now, trigger=why)
    kp.audit("write", "revision_watch_rollback", rev=rev["rev"], ok=bool(res.get("ok")), trigger=why)
    return rec


def _evidence(ev: dict) -> dict:
    return {"turns": ev["turns"], "negatives": ev["negatives"], "baseline": ev["baseline"], "cusum": ev["cusum"],
            "breakers": ev["breakers"], "elapsed_days": ev["elapsed_days"]}


def restore(kp, rev_id: str, host: str = "console") -> dict:
    """手动恢复一次自动回滚：倒序 revert 回滚产生的提交，解除抑制，清掉这次回滚打的后代标记。恢复后的改动重新登记、不再观察。"""
    rec = next((r for r in reversed(rl._rows(kp, LOG)) if r.get("rev") == rev_id and r.get("event") == "rollback"), None)
    if not rec or not rec.get("revert_commits"):
        return {"ok": False, "error": "no_restorable_rollback"}
    cfg = kp.load_config()
    m = kp._primary(cfg)
    head0 = kp._git(m["path"], "rev-parse", "HEAD").stdout.strip()
    for c in rec["revert_commits"]:  # rev-list 是新→旧，依次 revert 即倒序还原
        r = kp._git(m["path"], "revert", "--no-edit", c, timeout=180, env_extra=kp._unlock_env(host))
        if r.returncode != 0:
            kp._git(m["path"], "revert", "--abort")
            kp._git(m["path"], "reset", "--hard", head0)
            return {"ok": False, "error": "revert_conflict", "log": (r.stdout + r.stderr)[-600:]}
    now = rl.now_dt()
    head = kp._git(m["path"], "rev-parse", "HEAD").stdout.strip()
    rl._append(kp, SUPPRESS, {"at": rl.iso(now), "event": "unsuppress", "fingerprint": (rl.load(kp).get(rev_id) or {}).get("fingerprint"), "rev": rev_id})
    for key, mk in rl.marks(kp).items():
        if mk.get("rev") == rev_id:
            rl._append(kp, rl.MARKS, {"at": rl.iso(now), "event": "clear", "artifact": key, "rev": rev_id, "reason": "restored"})
    old = rl.load(kp).get(rev_id) or {}
    new = rl.register(kp, kind=old.get("kind") or "restored", module=f"restore:{host}", target=old.get("target") or "", commit=head,
                      undo={"type": "git_revert", "commit": head}, affects=old.get("affects"), cls=old.get("cls"),
                      fingerprint=old.get("fingerprint") or "", refs=old.get("refs"), title=f"恢复 {rev_id}", host=host, at=now)
    rl.set_status(kp, new["rev"], RESTORED, at=now, restored_from=rev_id)
    _log(kp, {"at": rl.iso(now), "event": "restore", "rev": rev_id, "new_rev": new["rev"], "host": host, "commit": head})
    try:
        kp.index_build(m["id"], vectors=True)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("revision_watch.restore", quiet_exc)
    kp.audit("write", "revision_watch_restore", rev=rev_id, host=host, commit=head)
    return {"ok": True, "rev": rev_id, "new_rev": new["rev"], "commit": head}


def proposal_fingerprint(kp, cfg: dict, target_kb_id: str, ops: list | None = None, content_body: str | None = None) -> str:
    """还没提交的修订的指纹（与 revision_lineage.change_fingerprint 同一算法），供“近期不再重提”在起草后、提交前比对。"""
    m = kp._primary(cfg)
    rel = kp._target_rel(m, target_kb_id)
    if not rel:
        return ""
    try:
        old = (Path(m["path"]).expanduser() / rel).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    if content_body is not None:
        new = content_body
    elif ops:
        new, _ = kp.apply_rule_patch(kp.parse_frontmatter(old)[1], ops, core_locked=kp._human_gate(cfg))
    else:
        return ""
    return rl.change_fingerprint(old, new)


def busy_targets(kp, cfg: dict | None = None) -> set[str]:
    """有修订正在观察的文档（“kb:<mount>:<rel>”）。只有 on 模式才用来让自动复盘暂缓同一篇的新修订。"""
    revs = rl.load(kp)
    return {r.get("cls") for r in revs.values() if r.get("status") == "active" and watch_status(r) == WATCHING}


# --------------------------------------------------------------------------- 巡检

def tick(kp, cfg: dict | None = None, now: _dt.datetime | None = None, provider=None, breakers: list[Callable] | None = None) -> dict:
    """巡检所有观察中的修订。off 时什么都不做；shadow 只记录“会回滚”；on 真回滚。"""
    cfg = cfg if cfg is not None else kp.load_config()
    mode = rl.watch_mode(cfg)
    if mode == "off":
        return {"mode": "off"}
    now = now or rl.now_dt()
    provider = provider or DefaultProvider(kp)
    revs = rl.load(kp)
    out = {"mode": mode, "checked": [], "rolled_back": [], "shadow": [], "verified": [], "started": []}
    for rev in list(revs.values()):
        st = watch_status(rev)
        if st not in (WATCHING, SHADOW_FLAG):
            continue
        if rev.get("status") == "closed":  # 观察期间被手动撤销
            rl.set_status(kp, rev["rev"], "closed_during_watch", at=now)
            continue
        ev = evaluate(kp, rev, cfg, provider, breakers, now)
        out["checked"].append({k: ev[k] for k in ("rev", "turns", "negatives", "trigger", "done")})
        if ev["trigger"] and st == WATCHING:
            if mode == "on":
                out["rolled_back"].append(rollback(kp, rev, ev, cfg, now))
                continue
            _log(kp, {"at": rl.iso(now), "event": "shadow_would_rollback", "rev": rev["rev"], "kind": rev.get("kind"),
                      "target": rev.get("target"), "trigger": ev["trigger"], "evidence": _evidence(ev),
                      "descendants": rl.preview(kp, rev["rev"], cfg).get("would")})
            rl.set_status(kp, rev["rev"], SHADOW_FLAG, at=now, trigger=ev["trigger"])
            out["shadow"].append(rev["rev"])
            continue
        if ev["done"]:
            final = "shadow_ended" if st != WATCHING else (VERIFIED if ev["turns"] >= int(wcfg(cfg)["verify_min_turns"]) else LAPSED)
            rl.set_status(kp, rev["rev"], final, at=now, turns=ev["turns"], negatives=ev["negatives"])
            _log(kp, {"at": rl.iso(now), "event": final, "rev": rev["rev"], "target": rev.get("target"), "commit": rev.get("commit"),
                      "evidence": _evidence(ev)})
            if final == VERIFIED:
                out["verified"].append(rev["rev"])
    # 排队的：同类没有观察中的就开始
    revs = rl.load(kp)
    for rev in sorted(revs.values(), key=lambda r: r.get("effective_from") or ""):
        if watch_status(rev) == QUEUED and rev.get("status") == "active" and not busy(revs, rev.get("cls"), exclude=rev["rev"]):
            rl.set_status(kp, rev["rev"], WATCHING, at=now, mode=mode)
            out["started"].append(rev["rev"])
            revs = rl.load(kp)
    return out


def maybe_tick(kp, cfg: dict | None = None, now: _dt.datetime | None = None) -> dict | None:
    """挂在知识平面自动生效检查上的节流入口（tick_minutes 内至多一次）。off 时直接返回、不写任何文件。"""
    cfg = cfg if cfg is not None else kp.load_config()
    if rl.watch_mode(cfg) == "off":
        return None
    now = now or rl.now_dt()
    p = rl._dir(kp) / TICK_STATE
    try:
        last = rl.parse(json.loads(p.read_text(encoding="utf-8")).get("at"))
    except (OSError, ValueError):
        last = None
    if last and (now - last).total_seconds() < float(wcfg(cfg)["tick_minutes"]) * 60:
        return None
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"at": rl.iso(now)}), encoding="utf-8")
    return tick(kp, cfg, now)


# --------------------------------------------------------------------------- 查询

def verified_versions(kp, target: str) -> list[dict]:
    out = []
    for r in rl.load(kp).values():
        if r.get("target") == target and any(h.get("status") == VERIFIED for h in r.get("history") or []):
            at = next((h.get("at") for h in r["history"] if h.get("status") == VERIFIED), None)
            out.append({"rev": r["rev"], "commit": r.get("commit"), "verified_at": at, "still_active": r.get("status") == "active",
                        "effective_from": r.get("effective_from")})
    return sorted(out, key=lambda x: x.get("effective_from") or "")


def last_verified(kp, target: str) -> dict | None:
    """“上一个验证过的版本”：这篇文档最近一条观察期平安度过、且仍在生效的修订（含提交号）。没有则 None。"""
    live = [v for v in verified_versions(kp, target) if v["still_active"]]
    return live[-1] if live else None


def status_summary(kp, limit: int = 20) -> dict:
    cfg = kp.load_config()
    revs = rl.load(kp)
    by: dict[str, int] = {}
    for r in revs.values():
        s = watch_status(r) or "not_watched"
        by[s] = by.get(s, 0) + 1
    return {"mode": rl.watch_mode(cfg), "lineage_cleanup": rl.cleanup_enabled(cfg), "by_status": by,
            "recent": rl._rows(kp, LOG)[-limit:], "rebuild_queue": len(rl.rebuild_queue(kp))}
