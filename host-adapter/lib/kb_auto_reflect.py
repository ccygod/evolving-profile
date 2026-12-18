"""知识库自动复盘（元认知飞轮的“③ 改方法”自动化）。

用户的决定（2026-12-18）：复盘不等人开口，补丁不等人审；人只在控制台看“自动做了什么”，并保留撤销。

流程（一次运行）：
  1. 触发：摩擦信号达到控制台“该复盘了”的同一门槛（knowledge_plane.friction_summary().ripe）。
     挂在已有的两个入口上，不新装定时任务：inbox_autoapply 在 host="auto"（检索前的新鲜度检查、控制台每分钟的角标轮询）
     与 host="schedule"（主库每晚的刷新脚本）时顺带检查一次；到点就起一个脱离父进程的子进程跑本模块，不阻塞检索。
     防重入（锁文件）、每日次数上限、最短间隔、失败指数退避、每日 token 上限、信号没变不重跑。
  2. 起草：模型读 meta_review 的汇总、未处理信号与目标规则文档，按现有约束起草按条补丁
     （已编号文档只能 ADD/NARROW/MERGE/DEPRECATE，每批 ≤3 条；新增要过证据闸门；条目到上限进一退一）。
  3. 本地机械检查（零 token，先于互审）：补丁合并、证据闸门、条目预算、机械检查（这里按一票否决执行，比
     flywheel.gate_enabled 默认的“只挂结果”更严）、密钥检测、必须引用至少一条未处理信号。
  4. 互审：起草模型之外，用不同家族（至少不同供应商）的模型审，给通过或驳回及理由。只有一个家族可用时
     用同家族不同模型，并在记录里如实标 same_family。驳回的补丁不生效，信号留着下次处理；任何情况都不转人工。
  5. 生效：走 knowledge_plane._propose（与 Agent 提案同一条路：证据闸门、机械检查、密钥检测、提交前体检全部照旧），
     自动生效后重跑黄金题集；比生效前下降就自动撤销本次修订（review_undo）并把提案移入已拒档案，信号重新打开。
  6. 记录：每次运行写进状态目录的 auto-reflect-runs.jsonl；控制台据此展示，并可一键撤销（复用 review_undo，
     自动复盘这一类的撤销窗口单独放长，默认 7 天，见 undo_window_hours）。

模型调用一律经 lib/llm_entry.call_model（后台优先级，受每日预算护栏管），调用方标识
kb_auto_reflect.draft / kb_auto_reflect.review 单独归账；本模块另有自己的每日 token 上限。
开关：知识平面配置 auto_reflect.enabled（缺省 True，代码默认值生效）。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

DEFAULTS: dict[str, Any] = {
    "enabled": True,                # 用户明确要求默认开；关掉后完全不跑（不检查、不起进程、不调模型）
    "window_days": 30,              # 看近多少天的信号（与控制台、kb_reflect 一致）
    "check_interval_minutes": 10,   # 检索与控制台轮询触发的检查至少隔这么久做一次（每晚的计划任务不受此限）
    "daily_max_runs": 2,            # 每天最多正式运行几次（失败也算）
    "min_interval_hours": 6,        # 两次正式运行之间至少隔多久
    "retry_unchanged_days": 7,      # 信号与上次完全相同且上次没有生效任何修订：等这么多天或有新信号再试
    "backoff_base_hours": 1,        # 失败退避：1、2、4……小时
    "backoff_max_hours": 48,
    "daily_token_cap": 150000,      # 本机制自己的每日 token 上限（起草 + 互审合计），与全局预算护栏叠加
    "max_batches_per_run": 2,       # 每次最多改几份文档（每份一批，每批 ≤3 条）
    "undo_window_hours": 168,       # 自动复盘生效的修订可撤销多久（人不会每天看；普通提案仍是 write.undo_window_hours）
    "lock_stale_minutes": 90,       # 锁文件超过这么久或持有进程已不在，视为残留
    "draft_max_tokens": 4000,
    "review_max_tokens": 1200,
    "timeout_seconds": 180,
    "doc_chars": 30000,             # 每份目标文档送给模型的最大字数（只送现行条目区，历史区不送）
    "golden_guard": True,           # 生效后黄金题集下降就自动撤销（机器检查，不是人工闸门）
    "drafter": {},                  # 可选覆写：{"base_url", "model", "api_key_env"}；缺省从运行设置的供应商链里选
    "reviewer": {},
}

STATE_FILE = "auto-reflect-state.json"
RUNS_FILE = "auto-reflect-runs.jsonl"
LOCK_FILE = "auto-reflect.lock"
LOG_FILE = "auto-reflect.log"
CALLER_DRAFT = "kb_auto_reflect.draft"
CALLER_REVIEW = "kb_auto_reflect.review"
HOST = "ep"                         # 提案宿主：用已在允许名单里的 ep，不改用户配置
TITLE_PREFIX = "自动复盘："
APPLIED = ("applied",)

FAMILIES = (
    ("anthropic", ("claude",)), ("openai", ("gpt", "o1", "o3", "o4", "chatgpt", "codex")), ("qwen", ("qwen", "qwq")),
    ("google", ("gemini", "gemma")), ("deepseek", ("deepseek",)), ("zhipu", ("glm", "chatglm")), ("moonshot", ("kimi", "moonshot")),
    ("meta", ("llama",)), ("mistral", ("mistral", "mixtral", "codestral")), ("xai", ("grok",)), ("bytedance", ("doubao", "seed-")),
    ("minimax", ("minimax", "abab")), ("baidu", ("ernie",)), ("tencent", ("hunyuan",)),
)


class Skip(Exception):
    """本次不跑或中途停下（不是故障）。"""


# --------------------------------------------------------------------------- 配置与状态

def acfg(kp, cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else kp.load_config()
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in ((cfg or {}).get("auto_reflect") or {}).items():
        out[k] = v
    return out


def _p(kp, name: str) -> Path:
    return Path(kp.KP_ROOT) / name


def _now() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def _iso(d: _dt.datetime) -> str:
    return d.isoformat(timespec="seconds")


def _parse(v: Any) -> _dt.datetime | None:
    try:
        d = _dt.datetime.fromisoformat(str(v or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def load_state(kp) -> dict:
    try:
        return json.loads(_p(kp, STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(kp, state: dict) -> None:
    f = _p(kp, STATE_FILE)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(f)


def read_runs(kp, limit: int = 500) -> list[dict]:
    return kp._read_jsonl(_p(kp, RUNS_FILE), limit)


def _append_run(kp, run: dict) -> None:
    f = _p(kp, RUNS_FILE)
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(run, ensure_ascii=False) + "\n")


def _today_runs(kp, now: _dt.datetime) -> list[dict]:
    day = now.date().isoformat()
    return [r for r in read_runs(kp) if not r.get("dry_run") and str((_parse(r.get("at")) or now).astimezone(now.tzinfo).date()) == day]


def tokens_today(kp, now: _dt.datetime | None = None) -> int:
    now = now or _now()
    return sum(int((r.get("tokens") or {}).get("total") or 0) for r in _today_runs(kp, now))


# --------------------------------------------------------------------------- 锁

def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def lock_info(kp, a: dict, now: _dt.datetime | None = None) -> dict | None:
    """当前持有的锁；残留的（持有进程已不在或超时）返回 None。"""
    f = _p(kp, LOCK_FILE)
    try:
        info = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    started = _parse(info.get("at"))
    now = now or _now()
    stale = (not started or (now - started).total_seconds() > float(a["lock_stale_minutes"]) * 60
             or not _pid_alive(int(info.get("pid") or 0)))
    return None if stale else info


def acquire_lock(kp, a: dict, run_id: str, now: _dt.datetime | None = None) -> bool:
    f = _p(kp, LOCK_FILE)
    f.parent.mkdir(parents=True, exist_ok=True)
    if f.exists() and lock_info(kp, a, now) is None:
        f.unlink(missing_ok=True)  # 残留锁
    try:
        fd = os.open(f, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "at": _iso(now or _now()), "run": run_id}))
    return True


def release_lock(kp, run_id: str) -> None:
    f = _p(kp, LOCK_FILE)
    try:
        if json.loads(f.read_text(encoding="utf-8")).get("run") == run_id:
            f.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


# --------------------------------------------------------------------------- 模型

def model_family(model: str) -> str:
    m = str(model or "").lower().split("/")[-1]
    for fam, prefixes in FAMILIES:
        if any(m.startswith(p) for p in prefixes):
            return fam
    return "unknown:" + (re.split(r"[-_.:\d]", m, maxsplit=1)[0] or m)


def _spec(name: str, base_url: str, model: str, api_key: str, source: str) -> dict | None:
    base_url, model, api_key = str(base_url or "").strip(), str(model or "").strip(), str(api_key or "").strip()
    if not (base_url.startswith(("http://", "https://")) and model and api_key):
        return None
    return {"name": name or (urlparse(base_url).hostname or "provider"), "base_url": base_url, "model": model, "api_key": api_key,
            "family": model_family(model), "provider": (urlparse(base_url).hostname or "").lower(), "source": source}


def _explicit(a: dict, role: str) -> dict | None:
    s = a.get(role) or {}
    if not s.get("model"):
        return None
    return _spec(s.get("name") or role, s.get("base_url"), s["model"], os.environ.get(str(s.get("api_key_env") or ""), ""), f"auto_reflect.{role}")


def model_candidates(kp, a: dict) -> list[dict]:
    """可用的模型：显式覆写优先，其次是运行设置（状态目录 config/runtime-settings.json）里的供应商链。不含密钥的条目跳过。"""
    out: list[dict] = []
    for role in ("drafter", "reviewer"):
        s = _explicit(a, role)
        if s:
            s["role_hint"] = role
            out.append(s)
    try:
        settings = json.loads((Path(kp.STATE_ROOT) / "config" / "runtime-settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        settings = {}
    prov = settings.get("providers") or {}
    for i, p in enumerate([prov.get("primary") or {}] + list(prov.get("fallbacks") or [])):
        if isinstance(p, dict):
            s = _spec(p.get("name") or f"provider{i}", p.get("base_url"), p.get("model"), p.get("api_key"), "runtime-settings")
            if s:
                out.append(s)
    seen, uniq = set(), []
    for s in out:
        key = (s["base_url"].rstrip("/"), s["model"])
        if key not in seen:
            seen.add(key)
            uniq.append(s)
    return uniq


def drafter_order(cands: list[dict]) -> list[dict]:
    hinted = [c for c in cands if c.get("role_hint") == "drafter"]
    return hinted + [c for c in cands if c not in hinted and c.get("role_hint") != "reviewer"]


def reviewer_order(cands: list[dict], drafter: dict) -> list[dict]:
    """互审候选：显式指定的审查模型 > 不同家族 > 同家族但不同供应商 > 同供应商不同模型。与起草完全相同的不算。"""
    same = lambda c: c["base_url"].rstrip("/") == drafter["base_url"].rstrip("/") and c["model"] == drafter["model"]  # noqa: E731
    rest = [c for c in cands if not same(c)]
    hinted = [c for c in rest if c.get("role_hint") == "reviewer"]
    other = [c for c in rest if c not in hinted]
    ranked = sorted(other, key=lambda c: (c["family"] == drafter["family"], c["provider"] == drafter["provider"]))
    return hinted + ranked


def pairing(drafter: dict, reviewer: dict) -> dict:
    same_family = drafter["family"] == reviewer["family"]
    return {"same_family": same_family, "same_provider": drafter["provider"] == reviewer["provider"],
            "label": ("同家族互审（只有一个家族可用）" if same_family else "异家族互审")}


def public(spec: dict | None) -> dict | None:
    return None if not spec else {k: spec.get(k) for k in ("name", "model", "family", "provider", "source")}


def default_llm(spec: dict, prompt: str, *, caller: str, max_tokens: int, timeout: float, opener=None) -> dict:
    """真实调用：经统一模型入口（后台优先级，预算触线时抛 BudgetPaused）。返回 {text, tokens}。"""
    import urllib.request
    try:
        from .llm_entry import BACKGROUND, call_model, chat_completions_url
    except ImportError:
        from llm_entry import BACKGROUND, call_model, chat_completions_url  # type: ignore
    try:
        from . import http_identity  # noqa: F401  默认 User-Agent（部分网关拒绝 Python-urllib）
    except Exception:  # noqa: BLE001
        pass
    body = {"model": spec["model"], "messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": int(max_tokens)}
    req = urllib.request.Request(chat_completions_url(spec["base_url"]), data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + spec["api_key"], "Content-Type": "application/json"})
    with call_model(req, timeout=timeout, caller=caller, priority=BACKGROUND, opener=opener, max_attempts=2, retry_timeouts=False) as resp:
        data = json.loads(resp.read())
    text = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
    usage = data.get("usage") or {}
    tokens = int(usage.get("total_tokens") or 0) or (len(prompt) + len(text)) // 2
    return {"text": text, "tokens": tokens}


def parse_json(text: str) -> dict:
    t = str(text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        v = json.loads(t)
        if isinstance(v, dict):
            return v
    except ValueError:
        pass
    start, end = t.find("{"), t.rfind("}")
    if start >= 0 and end > start:
        v = json.loads(t[start:end + 1])
        if isinstance(v, dict):
            return v
    raise ValueError("model_output_not_json")


# --------------------------------------------------------------------------- 触发判定

def _note(reason: str, text: str, **extra) -> dict:
    return {"state": reason, "text": text, **extra}


def due(kp, a: dict | None = None, now: _dt.datetime | None = None, friction: dict | None = None) -> dict:
    """现在该不该自动复盘。返回 {due, state, text, ...}；text 是给控制台看的一句话。"""
    cfg = kp.load_config()
    a = a or acfg(kp, cfg)
    now = now or _now()
    if not a.get("enabled", True):
        return {"due": False, **_note("disabled", "自动复盘已关闭（知识平面配置 auto_reflect.enabled）。")}
    if not ((cfg.get("write") or {}).get("auto_accept", True)):
        return {"due": False, **_note("auto_accept_off", "提案自动生效已关闭（write.auto_accept），自动复盘随之暂停。")}
    if not cfg.get("mounts"):
        return {"due": False, **_note("no_mount", "还没有挂载主库。")}
    lk = lock_info(kp, a, now)
    if lk:
        return {"due": False, **_note("running", f"正在自动复盘（{str(lk.get('at'))[:16].replace('T', ' ')} 开始）。")}
    state = load_state(kp)
    nxt = _parse(state.get("next_allowed_at"))
    if nxt and nxt > now:
        return {"due": False, **_note("backoff", f"上次自动复盘失败（{state.get('last_error') or '未知原因'}），{_iso(nxt)[:16].replace('T', ' ')} 后重试。",
                                      at=_iso(nxt))}
    today = _today_runs(kp, now)
    if len(today) >= int(a["daily_max_runs"]):
        return {"due": False, **_note("daily_cap", f"今天已自动复盘 {len(today)} 次（上限 {a['daily_max_runs']}），明天继续。")}
    last = _parse(state.get("last_run_at"))
    if last and (now - last).total_seconds() < float(a["min_interval_hours"]) * 3600:
        at = last + _dt.timedelta(hours=float(a["min_interval_hours"]))
        return {"due": False, **_note("interval", f"距上次自动复盘不足 {a['min_interval_hours']} 小时，{_iso(at)[:16].replace('T', ' ')} 后可再跑。", at=_iso(at))}
    if tokens_today(kp, now) >= int(a["daily_token_cap"]):
        return {"due": False, **_note("token_cap", f"今天的自动复盘 token 已用到上限 {a['daily_token_cap']}，明天继续。")}
    friction = friction if friction is not None else kp.friction_summary()
    if not friction.get("ripe"):
        need = max(0, int(friction.get("threshold") or 0) - int(friction.get("count") or 0))
        return {"due": False, **_note("waiting_signals", f"未处理的摩擦信号 {friction.get('count', 0)} 条，再攒 {need} 条会自动复盘。")}
    fp = friction.get("fingerprint") or ""
    lr = state.get("last_result") or {}
    if fp and lr.get("fingerprint") == fp and lr.get("status") in ("nothing", "rejected"):
        retry = (_parse(lr.get("at")) or now) + _dt.timedelta(days=float(a["retry_unchanged_days"]))
        if retry > now:
            return {"due": False, **_note("unchanged", f"信号和上次自动复盘时一样（上次没有可生效的修订），有新信号或 {_iso(retry)[:10]} 后再试。",
                                          at=_iso(retry))}
    cands = model_candidates(kp, a)
    if len(cands) < 2:
        return {"due": False, **_note("no_model", "可用的模型不足两个（起草与互审需要不同的模型），自动复盘暂停。")}
    spawned = _parse(state.get("spawned_at"))
    if spawned and (not last or spawned > last) and (now - spawned).total_seconds() < 900:
        return {"due": False, **_note("starting", "自动复盘刚刚启动。")}
    return {"due": True, "state": "due", "text": f"已达门槛（{friction.get('count')} 条），正在启动自动复盘。", "fingerprint": fp}


def _spawn_default(kp, trigger: str) -> None:
    script = Path(__file__).resolve().parents[1] / "kb-auto-reflect.py"
    log = _p(kp, LOG_FILE)
    log.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "EVOLVING_PROFILE_STATE_ROOT": str(kp.STATE_ROOT)}
    with open(log, "a", encoding="utf-8") as out:
        subprocess.Popen([sys.executable, str(script), "run", "--trigger", trigger], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         env=env, start_new_session=True, close_fds=True)


def maybe_trigger(kp, trigger: str = "auto", spawn: Callable[[Any, str], None] | None = None, now: _dt.datetime | None = None) -> dict:
    """轻量检查（每 check_interval_minutes 至多一次，计划任务例外）；到点就起子进程跑 run()，本身不调模型、不阻塞。"""
    cfg = kp.load_config()
    a = acfg(kp, cfg)
    if not a.get("enabled", True):
        return {"triggered": False, "state": "disabled"}
    now = now or _now()
    state = load_state(kp)
    last = _parse(state.get("last_check_at"))
    if trigger != "schedule" and last and (now - last).total_seconds() < float(a["check_interval_minutes"]) * 60:
        return {"triggered": False, "state": "throttled"}
    state["last_check_at"] = _iso(now)
    save_state(kp, state)
    d = due(kp, a, now)
    state = load_state(kp)
    state["last_check"] = {"at": _iso(now), "state": d["state"], "text": d["text"], "trigger": trigger}
    if d["due"]:
        state["spawned_at"] = _iso(now)
    save_state(kp, state)
    if not d["due"]:
        return {"triggered": False, "state": d["state"]}
    (spawn or _spawn_default)(kp, trigger)
    kp.audit("write", "auto_reflect_spawn", host=trigger, fingerprint=d.get("fingerprint"))
    return {"triggered": True, "state": "spawned"}


# --------------------------------------------------------------------------- 起草上下文

def _live(body: str, kp) -> str:
    return body.split("\n" + kp.HISTORY_HEADING, 1)[0].split("\n## 历史", 1)[0]


def target_docs(kp, cfg: dict) -> dict:
    """可自动修订的文档：知识平面登记的、主库里按条编号的元认知文档（kb_id 登记的那几份）。"""
    root = Path(kp._primary(cfg)["path"]).expanduser()
    conn = kp._db()
    out = {}
    for d in kp.META_DOCS:
        kid = d.get("kb_id")
        if not kid:
            continue
        row = conn.execute("SELECT rel FROM docs WHERE kb_id=?", (kid,)).fetchone()
        if not row or not (root / row[0]).is_file():
            continue
        text = (root / row[0]).read_text(encoding="utf-8", errors="ignore")
        _, body = kp.parse_frontmatter(text)
        if not kp.rule_ids(body):
            continue
        out[kid] = {"kb_id": kid, "rel": row[0], "role": d.get("role"), "body": body,
                    "title": next((l[2:].strip() for l in body.splitlines() if l.startswith("# ")), Path(row[0]).stem),
                    "live_rules": len(kp._entry_blocks(body.splitlines()))}
    return out


def gather(kp, a: dict, cfg: dict) -> dict:
    root = Path(kp._primary(cfg)["path"]).expanduser()
    days = int(a["window_days"])
    sig = kp._meta_signals(root, kp._since(days).isoformat())
    open_notes = [n for n in sig["notes"] if not n["resolved"] and n.get("kind") != "praise"]
    mr = kp.meta_review(days)
    docs = target_docs(kp, cfg)
    rule_docs = kp._meta_doc_rules(cfg)
    friction = kp.friction_compute(days)
    recent = [b for r in read_runs(kp, 50)[-10:] for b in (r.get("batches") or []) if b.get("status") not in APPLIED]
    return {"root": root, "open_notes": open_notes, "post_edits": sig.get("post_edits") or [], "meta_review": mr,
            "docs": docs, "rule_docs": rule_docs, "friction": friction, "recent_rejected": recent[-10:],
            "budget": int(((cfg.get("write") or {}).get("rule_budget")) or 0)}


def _note_line(kp, n: dict) -> str:
    return json.dumps({"id": n.get("id"), "kind": n.get("kind"), "source": n.get("source"), "diagnosis": n.get("diagnosis") or "",
                       "rules": n.get("rules") or [], "host": n.get("host"), "day": kp.note_day(n), "weight": kp.note_weight(n),
                       "text": str(n.get("text") or "")[:400], "evidence": str(n.get("evidence") or "")[:200]}, ensure_ascii=False)


def draft_prompt(kp, a: dict, ctx: dict, cfg: dict) -> str:
    g = ((cfg.get("write") or {}).get("evidence_gate") or {})
    mr = ctx["meta_review"]
    docs_txt = []
    for d in ctx["docs"].values():
        live = _live(d["body"], kp)[: int(a["doc_chars"])]
        docs_txt.append(f"### 目标文档 {d['kb_id']}《{d['title']}》（{d['role']}；现行条目 {d['live_rules']} 条，上限 {ctx['budget'] or '不限'}）\n{live}")
    rejected = "\n".join(f"- {b.get('target_kb_id')} {b.get('summary') or ''}：{b.get('status')}，{b.get('reason') or ''}"[:300]
                         for b in ctx["recent_rejected"]) or "（无）"
    return f"""你是个人知识库“元认知文档”的修订者。系统已经自动收集了使用中的摩擦信号，现在由你据此起草按条修订。
你的补丁会先过机械检查，再交给另一家模型互审，通过后直接生效（没有人工审核，人只保留撤销）。所以宁缺毋滥：证据不足就不改。

## 规则（硬约束，违反的补丁会被机器直接拒掉）
1. 目标只能是下面列出的已编号文档，只能用按条操作 ops，每份文档一批、每批最多 3 条：
   - {{"op":"NARROW","id":"g-03","text":"改写后的完整条目正文（不带编号）"}}  收窄或改写一条
   - {{"op":"MERGE","ids":["g-03","g-05"],"text":"合并后的条目正文"}}  合并多条，保留第一个编号
   - {{"op":"DEPRECATE","id":"g-07","reason":"停用理由（≥5 字）"}}  停用
   - {{"op":"ADD","after":"g-03","text":"新条目正文"}} 或 {{"op":"ADD","section":"小节标题","text":"..."}}  新增（可加 "severity":"hard"）
   正文里不要自己写 [g-xx] 编号；核心区条目照样可以按条改。
2. 新增（ADD）要过证据闸门：引用信号折成独立证据（同一宿主同一天只算一个、取最重的一条；用户纠正或用户标记 2 分、生效后被改写 1 分、AI 自检 0.5 分），
   合计 ≥{g.get('add_min_score', 3):g} 分且跨 ≥{g.get('add_min_days', 2)} 天，或跨 ≥2 个宿主且 ≥{g.get('cross_host_min_score', 2):g} 分；
   数据破坏、编造这类硬底线可标 severity=hard，凭一条用户纠正即可。收窄、合并、停用不设门槛。
3. 诊断是 not_followed（规则对但没照做）的信号不能用来新增规则：改成 NARROW 把原条目写得更可执行，或者不改。
4. 条目到上限时新增必须在同一批里合并或停用一条（进一退一）。
5. 每个补丁的 sources 必须列出它依据的信号，写成 "note:n-xxxxxxxx"；只能引用下面“未处理信号”里的编号。
6. 不放宽任何已有门禁或底线；不为单条一次性的情况写规则；不是规则问题（diagnosis=not_rule）的信号不处理。
7. 下面“近期被驳回的自动补丁”说明了以前为什么没通过，不要原样再提。

## 未处理信号（近 {a['window_days']} 天，共 {len(ctx['open_notes'])} 条）
{chr(10).join(_note_line(kp, n) for n in ctx['open_notes'][:60]) or '（无）'}

## 生效后被大幅改写（外部摩擦）
{json.dumps(ctx['post_edits'][:10], ensure_ascii=False)}

## 复盘汇总（kb_reflect 同一份数据的摘录）
按条目累计分：{json.dumps(mr['signals'].get('open_by_rule') or {}, ensure_ascii=False)}
建议：
{chr(10).join('- ' + s for s in (mr.get('suggestions') or [])[:12])}

## 近期被驳回的自动补丁
{rejected}

{chr(10).join(docs_txt)}

## 输出
只输出一个 JSON 对象，不要别的文字：
{{"patches":[{{"target_kb_id":"kb-...","title":"一句话标题（≤30 字）","ops":[...],"sources":["note:n-..."],
  "rationale":"为什么这样改、依据哪些信号（≤400 字）",
  "explain":"采纳前讲解（≥150 字）：这是什么、为什么改、改前改后同一场景有什么不同、风险与怎么撤销"}}],
 "skipped":[{{"note":"n-...","why":"为什么这次不处理"}}]}}
最多 {a['max_batches_per_run']} 个补丁（每份文档至多一个）。没有值得改的就返回 {{"patches":[],"skipped":[...]}}。"""


def review_prompt(kp, patch: dict, check: dict, ctx: dict) -> str:
    doc = ctx["docs"][patch["target_kb_id"]]
    cited = [n for n in ctx["open_notes"] if f"note:{n.get('id')}" in (patch.get("sources") or [])]
    diff = "\n".join(json.dumps(e, ensure_ascii=False) for e in check.get("diff") or [])
    ev = {k: (check.get("evidence") or {}).get(k) for k in ("basis", "units", "days", "hosts", "score")}
    return f"""你是独立审查员。另一个模型（另一家）为个人知识库的元认知文档起草了下面的按条修订，通过后会直接生效（没有人工审核）。
请严格审查，任何一条不满足就驳回：
1. 修订确实由所引用的信号支持，不是借题发挥；新增条目有跨天或跨宿主的独立证据，不为单条一次性情况写规则；
2. 没有放宽已有门禁或底线，没有删掉仍然必要的约束；
3. 与文档里其他现行条目不矛盾、不重复；措辞具体可执行（最好是“When 情境 → Do 动作”）；
4. 诊断为“规则对但没照做”的信号，没有被用来新增规则；
5. 不含密钥、个人隐私或与知识库无关的内容。

## 目标文档 {doc['kb_id']}《{doc['title']}》现行条目（节选）
{_live(doc['body'], kp)[:12000]}

## 补丁：{patch.get('title')}
条目变化（before → after）：
{diff}

起草理由：{str(patch.get('rationale') or '')[:800]}

## 引用的信号
{chr(10).join(_note_line(kp, n) for n in cited) or '（无）'}

## 机器检查结果
证据闸门：{json.dumps(ev, ensure_ascii=False)}；机械检查：通过；条目数 {check.get('live_before')} → {check.get('live_after')}

## 输出
只输出 JSON：{{"verdict":"approve" 或 "reject","reason":"一两句理由（中文）","risks":["…"]}}"""


# --------------------------------------------------------------------------- 本地机械检查（零 token）

def _secret_hit(cfg: dict, text: str) -> bool:
    return any(re.search(p, text) for p in (cfg.get("privacy") or {}).get("secret_patterns") or [])


def local_check(kp, cfg: dict, ctx: dict, patch: dict) -> dict:
    """先在本地把补丁合并一遍、跑证据闸门、条目预算和机械检查；不过的不送互审（省 token）。
    这里的机械检查按一票否决执行（自动流程没有人兜底，比 flywheel.gate_enabled 默认的只挂结果更严，不是放宽）。"""
    kid = str(patch.get("target_kb_id") or "")
    doc = ctx["docs"].get(kid)
    if not doc:
        return {"ok": False, "reason": f"目标不是可自动修订的元认知文档：{kid or '（空）'}"}
    ops = patch.get("ops")
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "reason": "补丁没有 ops"}
    open_ids = {str(n.get("id")) for n in ctx["open_notes"]}
    sources = [s for s in (patch.get("sources") or []) if isinstance(s, str)]
    cited = sorted({m for s in sources for m in re.findall(r"note:(n-[0-9a-f]{8})", s)})
    valid = [i for i in cited if i in open_ids]
    if not valid:
        return {"ok": False, "reason": "没有引用任何未处理信号（sources 要写 note:<id>）"}
    patch["sources"] = [f"note:{i}" for i in valid]
    blob = json.dumps(ops, ensure_ascii=False) + str(patch.get("rationale") or "") + str(patch.get("explain") or "") + str(patch.get("title") or "")
    if _secret_hit(cfg, blob):
        return {"ok": False, "reason": "补丁里疑似含密钥"}
    old = doc["body"]
    try:
        new, notes = kp.apply_rule_patch(old, ops, core_locked=kp._human_gate(cfg))
    except ValueError as error:
        return {"ok": False, "reason": f"补丁不合规：{error}"}
    try:
        evidence = kp._evidence_gate(cfg, ctx["root"], ops, patch["sources"], HOST)
    except ValueError as error:
        return {"ok": False, "reason": f"证据闸门未过：{str(error)[:300]}", "gate": "evidence"}
    before, after = len(kp._entry_blocks(old.splitlines())), len(kp._entry_blocks(new.splitlines()))
    budget = ctx["budget"]
    if budget and after > budget and after > before:
        return {"ok": False, "reason": f"条目到上限（{before}/{budget}），新增必须同批合并或停用一条", "gate": "budget"}
    mech = kp._flywheel_gate(cfg, ctx["root"], old, new)
    if mech and not mech.get("ok"):
        return {"ok": False, "reason": "机械检查未通过：" + "；".join(mech.get("failures") or []), "gate": "mechanical"}
    return {"ok": True, "new_body": new, "patch_notes": notes, "diff": kp._rule_entry_diff(old, new), "evidence": evidence,
            "mechanical": {"ok": bool(mech is None or mech.get("ok")), "ran": mech is not None},
            "live_before": before, "live_after": after}


# --------------------------------------------------------------------------- 生效与黄金题守卫

def _no_note_refs(text: str) -> str:
    """理由与讲解进提案档案（复盘时会被扫描“已处理信号”）：去掉 note: 前缀，只有 sources 决定哪些信号被关闭。"""
    return re.sub(r"note:(n-[0-9a-f]{8})", r"\1", str(text or ""))


def _golden_snapshot(kp, reason: str) -> dict | None:
    try:
        if not kp._golden():
            return None
        r = kp.golden_run(reason)
        return {"hit_at_3_count": r.get("hit_at_3_count"), "mrr": r.get("mrr"), "cases": r.get("cases"), "at": r.get("at")}
    except Exception as error:  # noqa: BLE001
        return {"error": f"{type(error).__name__}:{str(error)[:160]}"}


def golden_declined(before: dict | None, after: dict | None) -> bool:
    if not before or not after or "error" in before or "error" in after:
        return False
    if before.get("cases") != after.get("cases"):
        return False  # 题集本身变了，不可比
    if (after.get("hit_at_3_count") or 0) < (before.get("hit_at_3_count") or 0):
        return True
    return (after.get("mrr") or 0) < (before.get("mrr") or 0) - 1e-9


def apply_patch(kp, a: dict, cfg: dict, run: dict, patch: dict, batch: dict) -> None:
    drafter, reviewer = run.get("drafter") or {}, run.get("reviewer") or {}
    header = (f"自动复盘 {run['id']}：起草 {drafter.get('model')}（{drafter.get('family')}），互审 {reviewer.get('model')}（{reviewer.get('family')}，"
              f"{(run.get('pairing') or {}).get('label', '')}），审查意见：{batch.get('review', {}).get('reason', '')}")
    rationale = _no_note_refs(header + "\n\n" + str(patch.get("rationale") or ""))[:3000]
    explain = _no_note_refs(str(patch.get("explain") or "")).strip()
    explain += (f"\n\n（自动复盘生效，无人工审核；{int(float(a['undo_window_hours']) // 24)} 天内可在控制台「知识库 → 飞轮与元认知 → 自动复盘记录」"
                "或「审核与撤销」一键撤销。）")
    title = (TITLE_PREFIX + str(patch.get("title") or "按条修订")).strip()[:60]
    before = _golden_snapshot(kp, f"auto-reflect:before {run['id']}") if a.get("golden_guard", True) else None
    try:
        res = kp._propose(title, rationale, host=HOST, target_kb_id=patch["target_kb_id"], sources=patch["sources"],
                          ops=patch["ops"], explain=explain)
    except ValueError as error:
        batch.update(status="gate_rejected", reason=f"提交时被拦下：{str(error)[:300]}")
        return
    if not res.get("ok"):
        batch.update(status="propose_failed", reason=str(res.get("error") or "")[:200] + (("：" + res.get("log", "")[-300:]) if res.get("log") else ""))
        return
    batch["proposal"] = res.get("path")
    batch["evidence"] = {k: (res.get("evidence") or {}).get(k) for k in ("basis", "units", "days", "hosts", "score", "live_rules", "mechanical_check")}
    if not res.get("applied"):
        # 自动生效被安全检查或提交前体检拦下：不能留在 inbox 等人，直接移入已拒档案，信号留着下次处理
        why = res.get("blocked_reason") or "unknown"
        try:
            kp.review_reject(res["path"], f"自动复盘：自动生效被拦下（{why[:120]}），已自动撤回", host=HOST)
        except Exception as error:  # noqa: BLE001
            why += f"；撤回失败：{error}"
        batch.update(status="blocked", reason=f"自动生效被拦下：{why[:300]}")
        return
    batch["commit"] = res.get("apply_commit")
    batch["status"] = "applied"
    if a.get("golden_guard", True):
        after = _golden_snapshot(kp, f"auto-reflect:after {run['id']}")
        batch["golden"] = {"before": before, "after": after}
        if golden_declined(before, after):
            undo = kp.review_undo(batch["commit"], host=HOST)
            batch["golden"]["declined"] = True
            if undo.get("ok"):
                try:
                    kp.review_reject(res["path"], "自动复盘：生效后黄金题集下降，已自动撤销", host=HOST)
                except Exception:  # noqa: BLE001
                    pass
                batch.update(status="golden_reverted", reason="生效后黄金题集下降（前3命中或 MRR 变差），已自动撤销")
                kp.audit("write", "auto_reflect_golden_revert", host=HOST, commit=batch["commit"], run=run["id"])
            else:
                batch.update(status="applied", reason="黄金题集下降，但自动撤销失败：" + str(undo.get("log") or "")[-200:])


# --------------------------------------------------------------------------- 一次运行

def _call(llm, order: list[dict], prompt: str, *, caller: str, max_tokens: int, timeout: float, budget_left: Callable[[], int],
          errors: list[str]) -> tuple[dict | None, dict | None]:
    """按顺序试候选模型，第一个成功的返回 (spec, {text,tokens})。预算暂停（BudgetPaused）直接向上抛。"""
    for spec in order:
        if budget_left() <= 0:
            raise Skip("token_cap")
        try:
            return spec, llm(spec, prompt, caller=caller, max_tokens=max_tokens, timeout=timeout)
        except Exception as error:  # noqa: BLE001
            if type(error).__name__ == "BudgetPaused":
                raise
            errors.append(f"{spec.get('name')}/{spec.get('model')}:{type(error).__name__}:{str(error)[:120]}")
    return None, None


def run(kp, trigger: str = "manual", dry_run: bool = False, force: bool = False, llm: Callable[..., dict] | None = None,
        now: _dt.datetime | None = None) -> dict:
    """跑一次自动复盘。dry_run：走完起草与互审，返回将要提交的补丁，不写知识库、不写状态。
    force：人主动要求时跳过门槛、间隔与“信号没变”的判断（仍受开关、锁、每日 token 上限约束）。"""
    cfg = kp.load_config()
    a = acfg(kp, cfg)
    now = now or _now()
    llm = llm or default_llm
    rid = now.strftime("ar-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    run_rec: dict[str, Any] = {"id": rid, "at": _iso(now), "trigger": trigger, "dry_run": bool(dry_run), "status": "started",
                               "batches": [], "tokens": {"draft": 0, "review": 0, "total": 0}, "errors": []}
    if not a.get("enabled", True) and not dry_run:
        return {**run_rec, "status": "skipped", "reason": "disabled"}
    if not dry_run:
        if not force:
            d = due(kp, a, now)
            if not d["due"] and d["state"] not in ("starting",):
                return {**run_rec, "status": "skipped", "reason": d["state"], "text": d["text"]}
        if not acquire_lock(kp, a, rid, now):
            return {**run_rec, "status": "skipped", "reason": "running"}
    started = time.time()
    used_before = tokens_today(kp, now)

    def budget_left() -> int:
        return int(a["daily_token_cap"]) - used_before - int(run_rec["tokens"]["total"])

    try:
        ctx = gather(kp, a, cfg)
        run_rec["friction"] = {k: ctx["friction"].get(k) for k in ("count", "threshold", "by_kind", "fingerprint")}
        run_rec["signals"] = [n.get("id") for n in ctx["open_notes"]]
        if not ctx["open_notes"]:
            run_rec.update(status="nothing", reason="没有未处理的信号可引用")
            return run_rec
        if not ctx["docs"]:
            run_rec.update(status="nothing", reason="主库里没有按条编号的元认知文档")
            return run_rec
        cands = model_candidates(kp, a)
        if len(cands) < 2:
            raise Skip("no_model")
        spec, out = _call(llm, drafter_order(cands), draft_prompt(kp, a, ctx, cfg), caller=CALLER_DRAFT,
                          max_tokens=int(a["draft_max_tokens"]), timeout=float(a["timeout_seconds"]), budget_left=budget_left,
                          errors=run_rec["errors"])
        if not spec:
            raise RuntimeError("draft_failed:" + "；".join(run_rec["errors"][-3:]))
        run_rec["drafter"] = public(spec)
        run_rec["tokens"]["draft"] += int(out["tokens"])
        run_rec["tokens"]["total"] += int(out["tokens"])
        try:
            draft = parse_json(out["text"])
        except ValueError:
            raise RuntimeError("draft_unparseable")
        run_rec["skipped_notes"] = [s for s in (draft.get("skipped") or []) if isinstance(s, dict)][:30]
        patches, seen = [], set()
        for p in draft.get("patches") or []:
            if isinstance(p, dict) and p.get("target_kb_id") not in seen:
                seen.add(p.get("target_kb_id"))
                patches.append(p)
        patches = patches[: int(a["max_batches_per_run"])]
        reviewers = reviewer_order(cands, spec)
        if patches and not reviewers:
            raise Skip("no_reviewer")
        for p in patches:
            ops_summary = "；".join(f"{str(o.get('op') or '').upper()} {o.get('id') or ','.join(o.get('ids') or []) or o.get('after') or o.get('section') or ''}".strip()
                                   for o in (p.get("ops") or []) if isinstance(o, dict))
            batch: dict[str, Any] = {"target_kb_id": p.get("target_kb_id"), "title": str(p.get("title") or "")[:80], "summary": ops_summary,
                                     "ops": p.get("ops"), "sources": p.get("sources")}
            run_rec["batches"].append(batch)
            chk = local_check(kp, cfg, ctx, p)
            batch["sources"] = p.get("sources")
            if not chk["ok"]:
                batch.update(status="gate_rejected", reason=chk["reason"], gate=chk.get("gate") or "patch")
                continue
            batch["target"] = ctx["docs"][p["target_kb_id"]]["rel"]
            batch["diff"] = chk["diff"]
            batch["checks"] = {"evidence": {k: chk["evidence"].get(k) for k in ("basis", "units", "days", "hosts", "score")},
                               "mechanical": chk["mechanical"], "live_rules": [chk["live_before"], chk["live_after"]]}
            rspec, rout = _call(llm, reviewers, review_prompt(kp, p, chk, ctx), caller=CALLER_REVIEW, max_tokens=int(a["review_max_tokens"]),
                                timeout=float(a["timeout_seconds"]), budget_left=budget_left, errors=run_rec["errors"])
            if not rspec:
                batch.update(status="review_failed", reason="互审模型都调用失败，补丁不生效")
                continue
            run_rec["reviewer"] = public(rspec)
            run_rec["pairing"] = pairing(spec, rspec)
            run_rec["tokens"]["review"] += int(rout["tokens"])
            run_rec["tokens"]["total"] += int(rout["tokens"])
            try:
                verdict = parse_json(rout["text"])
            except ValueError:
                verdict = {"verdict": "reject", "reason": "审查输出无法解析，按驳回处理"}
            ok = str(verdict.get("verdict") or "").lower() in ("approve", "approved", "pass", "通过")
            batch["review"] = {"verdict": "approve" if ok else "reject", "reason": str(verdict.get("reason") or "")[:500],
                               "risks": [str(x)[:200] for x in (verdict.get("risks") or [])][:5] if isinstance(verdict.get("risks"), list) else [],
                               "by": public(rspec), **pairing(spec, rspec)}
            if not ok:
                batch.update(status="review_rejected", reason="互审驳回：" + batch["review"]["reason"][:300])
                continue
            if dry_run:
                batch.update(status="would_apply")
                continue
            apply_patch(kp, a, cfg, run_rec, p, batch)
        statuses = [b.get("status") for b in run_rec["batches"]]
        if any(s in APPLIED for s in statuses):
            run_rec["status"] = "applied"
        elif dry_run and "would_apply" in statuses:
            run_rec["status"] = "would_apply"
        elif statuses:
            run_rec["status"] = "rejected"
        else:
            run_rec.update(status="nothing", reason="起草模型认为这批信号不需要改规则")
        return run_rec
    except Skip as s:
        run_rec.update(status="skipped", reason=str(s))
        return run_rec
    except Exception as error:  # noqa: BLE001  任何故障：不写知识库，记原因，退避
        run_rec.update(status="failed", reason=f"{type(error).__name__}:{str(error)[:300]}")
        return run_rec
    finally:
        run_rec["elapsed_s"] = round(time.time() - started, 1)
        if not dry_run:
            _finish(kp, a, run_rec, now)
            release_lock(kp, rid)


def _finish(kp, a: dict, run_rec: dict, now: _dt.datetime) -> None:
    _append_run(kp, run_rec)
    state = load_state(kp)
    state["last_run_at"] = run_rec["at"]
    if run_rec["status"] == "failed" or (run_rec["status"] == "skipped" and run_rec.get("reason") in ("token_cap",)):
        n = int(state.get("failures") or 0) + 1
        hours = min(float(a["backoff_max_hours"]), float(a["backoff_base_hours"]) * (2 ** (n - 1)))
        state.update(failures=n, last_error=run_rec.get("reason"), next_allowed_at=_iso(now + _dt.timedelta(hours=hours)))
    else:
        state.update(failures=0, last_error=None, next_allowed_at=None)
    state["last_result"] = {"at": run_rec["at"], "status": run_rec["status"], "fingerprint": (run_rec.get("friction") or {}).get("fingerprint"),
                            "id": run_rec["id"]}
    save_state(kp, state)
    (Path(kp.KP_ROOT) / "friction-cache.json").unlink(missing_ok=True)
    kp.audit("write", "auto_reflect", host=HOST, run=run_rec["id"], trigger=run_rec.get("trigger"), status=run_rec["status"],
             reason=run_rec.get("reason"), tokens=run_rec["tokens"]["total"],
             batches=[{k: b.get(k) for k in ("target_kb_id", "status", "commit")} for b in run_rec["batches"]])


# --------------------------------------------------------------------------- 撤销窗口与控制台

def auto_commits(kp) -> set[str]:
    return {str(b["commit"]) for r in read_runs(kp, 2000) for b in (r.get("batches") or []) if b.get("commit")}


def is_auto_commit(kp, commit: str, commits: set[str] | None = None) -> bool:
    c = str(commit or "")
    return bool(c) and any(x.startswith(c) or c.startswith(x) for x in (commits if commits is not None else auto_commits(kp)))


def undo_window_hours(kp, cfg: dict, commit: str, commits: set[str] | None = None) -> float:
    """撤销窗口：自动复盘生效的修订用 auto_reflect.undo_window_hours（默认 7 天），其余照旧 write.undo_window_hours。"""
    base = float(((cfg.get("write") or {}).get("undo_window_hours")) or 24)
    if is_auto_commit(kp, commit, commits):
        return max(base, float(acfg(kp, cfg)["undo_window_hours"]))
    return base


def _undone(kp) -> set[str]:
    return {str(r.get("commit")) for r in kp._read_jsonl(kp.AUDIT_PATH, 50000) if r.get("action") == "undo" and r.get("ok")}


def status_summary(kp, friction: dict | None = None, limit: int = 10) -> dict:
    """控制台用：自动复盘现在的状态（陈述事实）、最近几次做了什么、哪些还能撤销。只读（不写状态）。"""
    cfg = kp.load_config()
    a = acfg(kp, cfg)
    now = _now()
    friction = friction if friction is not None else kp.friction_summary()
    try:
        d = due(kp, a, now, friction=friction)
    except Exception as error:  # noqa: BLE001
        d = {"due": False, "state": "error", "text": f"状态读取失败：{error}"}
    if d.get("due"):
        d = {**d, "state": "pending", "text": f"已达门槛（{friction.get('count')} 条），下一次知识库被使用（检索、打开控制台）或每晚的刷新任务时自动开始。"}
    runs = [r for r in read_runs(kp, 500) if not r.get("dry_run")]
    undone = _undone(kp)
    window = float(a["undo_window_hours"])
    out_runs = []
    for r in reversed(runs[-limit:]):
        bs = []
        for b in r.get("batches") or []:
            item = {k: b.get(k) for k in ("target_kb_id", "target", "title", "summary", "status", "reason", "commit", "sources", "review", "checks", "golden")}
            c = str(b.get("commit") or "")
            item["undone"] = bool(c) and any(u.startswith(c) or c.startswith(u) for u in undone if u)
            at = _parse(r.get("at"))
            item["undoable"] = bool(b.get("status") == "applied" and c and not item["undone"] and at and (now - at).total_seconds() <= window * 3600)
            bs.append(item)
        out_runs.append({k: r.get(k) for k in ("id", "at", "trigger", "status", "reason", "drafter", "reviewer", "pairing", "tokens", "signals", "friction")}
                        | {"batches": bs, "signal_count": len(r.get("signals") or []), "skipped_notes": (r.get("skipped_notes") or [])[:20]})
    applied = [b for r in out_runs for b in r["batches"] if b["status"] == "applied" and not b["undone"]]
    return {"enabled": bool(a.get("enabled", True)), "next": d, "undo_window_hours": window, "runs": out_runs,
            "last_run": out_runs[0] if out_runs else None, "applied_open": len([b for b in applied if b["undoable"]]),
            "tokens_today": tokens_today(kp, now), "daily_token_cap": int(a["daily_token_cap"]),
            "daily_max_runs": int(a["daily_max_runs"])}
