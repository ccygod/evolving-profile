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

第二轮（同日）：
  - 信号指向主库 wiki/ 下的内容文档时，也起草融合修订（按处 find/replace、after/insert，确定性拼成完整正文走 _propose 的融合路径）；
    证据按说明书 g-39：合计 ≥2 分且至少一条外部锚点。编号文档仍只能按条 ops；其他库按 kb_status.ownership 不代写。
  - 每条被考察的信号都有终局：revised / closed（复用 NOTE_DIAGNOSES，非 not_rule 要逐字摘句、机器核对）/ deferred；
    关闭与暂缓也交另一家模型互审，不同意的留 open。关闭与暂缓写进主库 meta/提案档案/自动复盘结案-<运行>.json 并以
    kb(review): 提交：关闭复用“被 note:<id> 引用即已处理”，暂缓只写裸编号、由 knowledge_plane._mark_deferred 识别；
    撤销这次提交即全部恢复打开。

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

try:
    from .quiet_failures import note as _note_quiet
except ImportError:  # some command-line tools import this directory's modules without the package
    from quiet_failures import note as _note_quiet  # type: ignore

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
    "content_docs": True,           # 信号指向主库里的内容文档（未编号的 wiki 文档）时，也起草融合修订（按处改写，拼成完整正文走 propose）
    "max_content_docs": 3,          # 每次最多送几份内容文档给起草模型（按信号点名优先，其次检索命中）
    "content_max_edits": 6,         # 每份内容文档一批最多改几处
    "search_per_note": 2,           # 没点名文档的信号，按原文检索取前几篇作候选
    "defer_days": 14,               # 判“证据不足暂缓”的信号多久后重新计入（期间出现指向同一条目的新信号会提前重开）
    "disposition_review_max_tokens": 2000,
    "drafter": {},                  # 可选覆写：{"base_url", "model", "api_key_env"}；缺省从运行设置的供应商链里选
    "reviewer": {},
}

STATE_FILE = "auto-reflect-state.json"
RUNS_FILE = "auto-reflect-runs.jsonl"
LOCK_FILE = "auto-reflect.lock"
LOG_FILE = "auto-reflect.log"
CALLER_DRAFT = "kb_auto_reflect.draft"
CALLER_REVIEW = "kb_auto_reflect.review"
KB_ID_RE = re.compile(r"kb-(?:\d{8}-\d{3}|meta-\d{3})")
OUTCOMES = ("revised", "closed", "deferred", "open")  # 每条被考察信号的终局；open = 互审不同意关闭或暂缓，留着下次再议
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
    tmp = f.with_suffix(f".{os.getpid()}.tmp")  # two hosts may save at once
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
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("kb_auto_reflect.default_llm", quiet_exc)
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


def judge_gate(kp, cfg: dict, now: _dt.datetime | None = None) -> dict:
    """J7 裁判体检门禁（flywheel.judge_checkup_gate，默认关）：体检失守或过期时自动复盘暂停产生新的自动生效。
    关着时直接返回 {"active": False}，不读任何文件。任何异常按“不拦”处理（门禁故障不能卡住复盘，也不会放大成停摆）。"""
    flags = (cfg or {}).get("flywheel") or {}
    if not flags.get("judge_checkup_gate"):
        return {"active": False}
    try:
        from . import judge_checkup as jc
        return jc.gate(kp.STATE_ROOT, cfg, now=now)
    except Exception as error:  # noqa: BLE001
        return {"active": False, "error": type(error).__name__}


def due(kp, a: dict | None = None, now: _dt.datetime | None = None, friction: dict | None = None) -> dict:
    """现在该不该自动复盘。返回 {due, state, text, ...}；text 是给控制台看的一句话。"""
    cfg = kp.load_config()
    a = a or acfg(kp, cfg)
    now = now or _now()
    if not a.get("enabled", True):
        return {"due": False, **_note("disabled", "自动复盘已关闭（知识平面配置 auto_reflect.enabled）。")}
    if not ((cfg.get("write") or {}).get("auto_accept", True)):
        return {"due": False, **_note("auto_accept_off", "提案自动生效已关闭（write.auto_accept），自动复盘随之暂停。")}
    jg = judge_gate(kp, cfg, now)
    if jg.get("active"):
        return {"due": False, **_note("judge_checkup", jg.get("text") or "裁判体检无效，自动复盘暂停。",
                                      checkup=(jg.get("status") or {}).get("reason"))}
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


retest_spawn = None  # 测试可替换：门禁触发的裁判重测怎么起进程（None = judge_checkup 的默认子进程）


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
        if d["state"] == "judge_checkup":
            # 门禁生效：自动安排一次裁判重测（限频，起子进程，不阻塞）；恢复有效后下一次检查自动继续复盘
            try:
                from . import judge_checkup as jc
                jc.request_retest(kp.STATE_ROOT, cfg, now=now, spawn=retest_spawn)
            except Exception as quiet_exc:  # noqa: BLE001
                _note_quiet("kb_auto_reflect.maybe_trigger", quiet_exc)
        return {"triggered": False, "state": d["state"]}
    (spawn or _spawn_default)(kp, trigger)
    kp.audit("write", "auto_reflect_spawn", host=trigger, fingerprint=d.get("fingerprint"))
    return {"triggered": True, "state": "spawned"}


# --------------------------------------------------------------------------- 起草上下文

def _live(body: str, kp) -> str:
    return body.split("\n" + kp.HISTORY_HEADING, 1)[0].split("\n## 历史", 1)[0]


def _doc_title(body: str, rel: str) -> str:
    return next((l[2:].strip() for l in body.splitlines() if l.startswith("# ")), Path(rel).stem)


def _read_doc(kp, root: Path, rel: str) -> tuple[dict, str] | None:
    f = root / rel
    if not f.is_file():
        return None
    return kp.parse_frontmatter(f.read_text(encoding="utf-8", errors="ignore"))


def target_docs(kp, cfg: dict, extra_ids: list[str] | None = None) -> dict:
    """可按条修订的文档：知识平面登记的元认知文档，加上信号点名的、主库里按条编号的其他文档。只收主库。"""
    m = kp._primary(cfg)
    root = Path(m["path"]).expanduser()
    conn = kp._db()
    roles = {d["kb_id"]: d.get("role") for d in kp.meta_docs(cfg) if d.get("kb_id") and d.get("revise") == "auto"}
    out = {}
    for kid in list(roles) + [k for k in (extra_ids or []) if k not in roles]:
        row = conn.execute("SELECT rel FROM docs WHERE mount=? AND kb_id=?", (m["id"], kid)).fetchone()
        doc = _read_doc(kp, root, row[0]) if row else None
        if not doc or not kp.rule_ids(doc[1]):
            continue
        body = doc[1]
        out[kid] = {"kb_id": kid, "rel": row[0], "role": roles.get(kid) or "信号点名的编号文档", "body": body, "kind": "rules",
                    "title": _doc_title(body, row[0]), "live_rules": len(kp._entry_blocks(body.splitlines()))}
    return out


def _doc_row(kp, kid: str | None = None, mount: str | None = None, rel: str | None = None) -> dict | None:
    conn = kp._db()
    if kid:
        row = conn.execute("SELECT mount, rel, kb_id, title FROM docs WHERE kb_id=? ORDER BY mount", (kid,)).fetchone()
    else:
        row = conn.execute("SELECT mount, rel, kb_id, title FROM docs WHERE mount=? AND rel=?", (mount, rel)).fetchone()
    return {"mount": row[0], "rel": row[1], "kb_id": row[2], "title": row[3]} if row else None


def content_targets(kp, cfg: dict, a: dict, notes: list[dict], rule_docs: dict) -> dict:
    """信号指向的内容文档（第二轮：自动复盘也能对它们提融合修订）。

    候选来源：信号 rules 里点名的 kb_id 优先，其次用信号原文检索（只取前 search_per_note 篇）。
    主库里未编号、不在控制面禁区的文档 → 可融合修订的目标；其他库的文档 → 记下归属（按 kb_status.ownership 的规矩写回原库，
    自动复盘不代写），供起草模型判终局。返回 {docs, external, note_targets}。"""
    m = kp._primary(cfg)
    root = Path(m["path"]).expanduser()
    mounts = {x["id"]: x for x in cfg.get("mounts") or []}
    picked: list[dict] = []
    note_targets: dict[str, list[str]] = {}
    seen: set[tuple[str, str]] = set()

    def add(row: dict | None, nid: str) -> None:
        if not row:
            return
        key = (row["mount"], row["rel"])
        note_targets.setdefault(nid, [])
        tag = row.get("kb_id") or f"path:{row['rel']}"
        if tag not in note_targets[nid]:
            note_targets[nid].append(tag)
        if key not in seen:
            seen.add(key)
            picked.append(row)

    for n in notes:
        for r in n.get("rules") or []:
            if KB_ID_RE.fullmatch(str(r)):
                add(_doc_row(kp, kid=str(r)), str(n.get("id")))
    for n in notes:
        if any(KB_ID_RE.fullmatch(str(r)) for r in n.get("rules") or []) or n.get("rules"):
            continue  # 点名了条目（g-xx 指向元认知文档，kb_id 已在上面收下）的不再检索
        try:
            hits = kp.search(str(n.get("text") or "")[:300], mode="lexical", limit=int(a["search_per_note"]) * 3, host=HOST, record=False)
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("kb_auto_reflect.add", quiet_exc)
            hits = {"items": []}
        got = 0
        for it in hits.get("items") or []:
            if got >= int(a["search_per_note"]):
                break
            row = {"mount": it.get("mount"), "rel": it.get("path"), "kb_id": it.get("kb_id"), "title": it.get("title")}
            if not row["rel"] or (row["kb_id"] or "") in rule_docs:
                continue
            add(row, str(n.get("id")))
            got += 1
    docs, external = {}, []
    for row in picked:
        if row.get("kb_id") in rule_docs:
            continue
        mt = mounts.get(row["mount"]) or {}
        if row["mount"] != m["id"]:
            external.append({"kb_id": row.get("kb_id"), "rel": row["rel"], "mount": row["mount"], "name": mt.get("name") or row["mount"],
                             "write_mode": mt.get("write_mode") or "", "skill": mt.get("skill") or "", "write_note": mt.get("write_note") or ""})
            continue
        if not row.get("kb_id") or not str(row["rel"]).startswith("wiki/"):
            continue  # 只修 wiki/ 下有 kb_id 的内容文档；meta/ 与 raw/ 不在这条路上
        if kp._control_plane(root, row["rel"]):
            continue
        doc = _read_doc(kp, root, row["rel"])
        if not doc or kp.rule_ids(doc[1]):
            continue  # 编号文档只能按条修订，不走内容融合
        if len(docs) >= int(a["max_content_docs"]):
            continue
        docs[row["kb_id"]] = {"kb_id": row["kb_id"], "rel": row["rel"], "role": "内容文档", "body": doc[1], "kind": "content",
                              "title": _doc_title(doc[1], row["rel"]), "status": (doc[0] or {}).get("status")}
    return {"docs": docs, "external": external, "note_targets": note_targets}


def gather(kp, a: dict, cfg: dict) -> dict:
    root = Path(kp._primary(cfg)["path"]).expanduser()
    days = int(a["window_days"])
    sig = kp._meta_signals(root, kp._since(days).isoformat())
    active = [n for n in sig["notes"] if not n["resolved"] and n.get("kind") != "praise"]
    open_notes = [n for n in active if not n.get("deferred") and not kp.is_tool_defect(n)]  # 工具缺陷去改代码，不在这里议
    deferred = [n for n in active if n.get("deferred")]
    mr = kp.meta_review(days)
    named = [str(r) for n in open_notes for r in (n.get("rules") or []) if KB_ID_RE.fullmatch(str(r))]
    docs = target_docs(kp, cfg, named)
    ct = content_targets(kp, cfg, a, open_notes, docs) if a.get("content_docs", True) else {"docs": {}, "external": [], "note_targets": {}}
    watch_deferred = _watch_defer(kp, cfg, docs, ct["docs"])
    rule_docs = kp._meta_doc_rules(cfg)
    friction = kp.friction_compute(days)
    recent = [b for r in read_runs(kp, 50)[-10:] for b in (r.get("batches") or []) if b.get("status") not in APPLIED]
    disputed = [d for r in read_runs(kp, 50)[-5:] for d in (r.get("dispositions") or []) if d.get("outcome") == "open"]
    return {"root": root, "open_notes": open_notes, "deferred_notes": deferred, "post_edits": sig.get("post_edits") or [],
            "meta_review": mr, "docs": docs, "content_docs": ct["docs"], "external": ct["external"], "note_targets": ct["note_targets"],
            "rule_docs": rule_docs, "friction": friction, "recent_rejected": recent[-10:], "recent_disputed": disputed[-10:],
            "budget": int(((cfg.get("write") or {}).get("rule_budget")) or 0),
            **({"watch_deferred": watch_deferred} if watch_deferred else {})}


def _rw():
    try:
        from . import revision_watch as rw
    except ImportError:
        try:
            import revision_watch as rw  # type: ignore
        except ImportError:
            return None
    return rw


def _watch_defer(kp, cfg: dict, *doc_maps: dict) -> list[str]:
    """revisions.revision_watch = on 时：同一篇文档已有修订在观察期内，本次不对它起草（与 J9 冷却同一思路：同类同时只观察一条）。
    就地从 doc_maps 里拿掉，返回被暂缓的 kb_id。off / shadow 时什么都不做。"""
    rw = _rw()
    if not rw or rw.rl.watch_mode(cfg) != "on":
        return []
    try:
        busy = rw.busy_targets(kp, cfg)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("kb_auto_reflect._watch_defer", quiet_exc)
        return []
    if not busy:
        return []
    mid = kp._primary(cfg)["id"]
    out = []
    for dm in doc_maps:
        for kid in list(dm):
            if rw.rl.artifact_key(mid, dm[kid]["rel"]) in busy:
                dm.pop(kid)
                out.append(kid)
    return out


def _suppressed(kp, cfg: dict, patch: dict, content_body: str | None) -> dict | None:
    """revisions.revision_watch = on 时：同一改动在“近期不再重提”期内（之前被自动回滚过）就不再提交。"""
    rw = _rw()
    if not rw or rw.rl.watch_mode(cfg) != "on":
        return None
    try:
        fp = rw.proposal_fingerprint(kp, cfg, patch["target_kb_id"], ops=patch.get("ops"), content_body=content_body)
        return rw.suppressed(kp, fp)
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("kb_auto_reflect._suppressed", quiet_exc)
        return None


def all_docs(ctx: dict) -> dict:
    return {**ctx["docs"], **ctx.get("content_docs", {})}


def _note_line(kp, n: dict, ctx: dict | None = None) -> str:
    return json.dumps({"id": n.get("id"), "kind": n.get("kind"), "source": n.get("source"), "diagnosis": n.get("diagnosis") or "",
                       "rules": n.get("rules") or [], "host": n.get("host"), "day": kp.note_day(n), "weight": kp.note_weight(n),
                       "docs": ((ctx or {}).get("note_targets") or {}).get(str(n.get("id"))) or [],
                       "text": str(n.get("text") or "")[:500], "evidence": str(n.get("evidence") or "")[:240]}, ensure_ascii=False)


def draft_prompt(kp, a: dict, ctx: dict, cfg: dict) -> str:
    g = ((cfg.get("write") or {}).get("evidence_gate") or {})
    mr = ctx["meta_review"]
    docs_txt = []
    for d in ctx["docs"].values():
        live = _live(d["body"], kp)[: int(a["doc_chars"])]
        docs_txt.append(f"### 编号文档 {d['kb_id']}《{d['title']}》（{d['role']}；只能按条 ops；现行条目 {d['live_rules']} 条，上限 {ctx['budget'] or '不限'}）\n{live}")
    for d in ctx.get("content_docs", {}).values():
        docs_txt.append(f"### 内容文档 {d['kb_id']}《{d['title']}》（主库 {d['rel']}；status={d.get('status') or '?'}；用 edits 按处融合）\n"
                        + d["body"][: int(a["doc_chars"])])
    ext = "\n".join(f"- {e.get('kb_id') or e['rel']}（{e['name']}，写入方式 {e['write_mode'] or '见库内规矩'}{('，配套 ' + e['skill']) if e['skill'] else ''}）：{e['write_note'][:160]}"
                    for e in ctx.get("external") or []) or "（无）"
    rejected = "\n".join(f"- {b.get('target_kb_id')} {b.get('summary') or ''}：{b.get('status')}，{b.get('reason') or ''}"[:300]
                         for b in ctx["recent_rejected"]) or "（无）"
    disputed = "\n".join(f"- {d.get('note')}：起草判 {d.get('proposed') or ''}，互审不同意：{(d.get('review') or {}).get('reason') or ''}"[:300]
                         for d in ctx.get("recent_disputed") or []) or "（无）"
    ids = [str(n.get("id")) for n in ctx["open_notes"][:60]]
    return f"""你是用户知识库（主库）的自动复盘者。系统已经自动收集了使用中的摩擦信号，现在由你逐条判终局并起草修订。
你的补丁和判定会先过机械检查，再交给另一家模型互审，通过后直接生效（没有人工审核，人只保留撤销）。用户不会来处理这些信号，所以每条都要给出终局。

## 一、每条信号必须落到三种终局之一
- revised：据此修订。把它写进某个补丁的 sources（"note:n-xxxxxxxx"），补丁生效即关闭。
- closed：判定不需要再改，关闭。diagnosis 必须取下列之一（沿用记录信号时的诊断，不另造）：
  not_rule（不是规则或内容的问题：一次性需求、知识盲区、关于“用户这个人”的偏好与项目事实——这些归 EP 记忆，不进知识库）；
  rule_missing / rule_wrong / not_followed（这件事现行文档已经写了、已经改对了，不需要再改）——这三种必须给 covered_by：
  {{"kb_id":"…","quote":"从该文档原文逐字摘出的一句（≥8 字），证明已经覆盖"}}，摘句对不上会被机器打回。
- tool_defect（写法：outcome 填 deferred、diagnosis 填 tool_defect）：毛病在工具或代码（缺参数、误报、报错看不懂、流程走不通），改规则修不好。
  不需要用户纠正作依据，不要写“证据不足”；reason 写清哪个工具、怎么复现。它会转进工具缺陷清单。
- deferred：证据不足，暂缓。写清还缺什么证据。暂缓的信号 {a['defer_days']} 天内不计入复盘门槛，期间出现指向同一文档或条目的新信号会提前重开。
不要用“暂不处理”压下真问题：暂缓同样要过互审。

## 二、证据怎么算（照《沉淀与提炼说明书》g-33 / g-39 现行规则，不放宽也不加严）
- 权重：用户纠正（kind=correction）与用户显式标记各 2 分；生效后 24 小时内被改写记 1 分；AI 自检的缺口 / 冲突只记 0.5 分；认可不计分。
- 一条用户纠正就有 2 分，已经够对它指向的条目或内容提 NARROW / MERGE / DEPRECATE 或内容融合修订：不要因为“只有一条”就暂缓。
- 只有 AI 自检信号（0.5 分）的条目，攒再多也只作候选：不能单凭它们修订，判 deferred（写清缺什么外部证据）或 closed。
- 编号文档 ADD 新增条目还要过证据闸门：引用信号折成独立证据（同一宿主同一天只算一个、取最重的一条），
  合计 ≥{g.get('add_min_score', 3):g} 分且跨 ≥{g.get('add_min_days', 2)} 天，或跨 ≥2 个宿主且 ≥{g.get('cross_host_min_score', 2):g} 分；
  数据破坏、编造这类硬底线给该 ADD 加 "severity":"hard"，凭一条用户纠正即可。
- 诊断是 not_followed（规则对但没照做）的信号不能用来新增规则：改成 NARROW 把原条目写得更可执行（挪到动作发生的地方），或判终局。

## 三、值不值得写、写到哪（说明书第零、二、三节）
- 四问任一为否就不写：可复用吗（换个任务还用得上）、稳定吗（方法与结论，不是临时状态）、有依据吗（能指到信号原话）、属于知识库吗（方法论、领域知识、原子规则；用户个人偏好、人脉、项目事实归 EP 记忆）。
- 融合优先：有讲同一件事的文档就融进去，不新建。自动复盘只做融合修订，不新建文档；确实需要新建的判 deferred 并写明“需新建文档”。
- 各回各家：只能改下面列出的主库文档。指向其他库（见“其他库”）的内容按那个库的规矩写回，自动复盘不代写：判 deferred 并写明归属与写入方式。
- 严禁写入密钥、客户隐私原文（真实人名、单位内部细节、联系方式）；把个案抽象成可复用的做法，人名一律不写。
- 克制膨胀：能并进现有条目或段落的就不新开；同一件事的多条信号合成一个补丁。

## 四、补丁格式
编号文档（只能按条 ops，每份一批、每批最多 3 条；正文里不要自己写 [g-xx] 编号；条目到上限时新增必须同批合并或停用一条）：
  {{"op":"NARROW","id":"g-03","text":"改写后的完整条目正文"}} / {{"op":"MERGE","ids":["g-03","g-05"],"text":"…"}} /
  {{"op":"DEPRECATE","id":"g-07","reason":"≥5 字"}} / {{"op":"ADD","after":"g-03","text":"When … → Do …，附正例或反例"}}
内容文档（edits，每份一批、最多 {a['content_max_edits']} 处；系统按处替换后拼成完整正文提交，保留原有结构和仍然成立的内容）：
  {{"find":"原文中恰好出现一次的一段（逐字照抄，≥8 字）","replace":"改写后的文字"}}
  {{"after":"原文中恰好出现一次的一段（新内容插在这段所在行之后）","insert":"新增的段落或列表项"}}
每个补丁的 sources 只能引用下面“未处理信号”的编号，写成 "note:n-xxxxxxxx"。

## 未处理信号（近 {a['window_days']} 天，共 {len(ctx['open_notes'])} 条；docs 是系统找到的相关文档）
{chr(10).join(_note_line(kp, n, ctx) for n in ctx['open_notes'][:60]) or '（无）'}

## 生效后被大幅改写（外部摩擦）
{json.dumps(ctx['post_edits'][:10], ensure_ascii=False)}

## 复盘汇总（kb_reflect 同一份数据的摘录）
按条目累计分：{json.dumps(mr['signals'].get('open_by_rule') or {}, ensure_ascii=False)}
建议：
{chr(10).join('- ' + s for s in (mr.get('suggestions') or [])[:12])}

## 近期被驳回的自动补丁（不要原样再提）
{rejected}

## 近期互审不同意的终局判定（参考对方理由重新判断）
{disputed}

## 其他库（不归自动复盘写）
{ext}

{chr(10).join(docs_txt)}

## 输出
只输出一个 JSON 对象，不要别的文字：
{{"patches":[{{"target_kb_id":"kb-...","title":"一句话标题（≤30 字）","ops":[...] 或 "edits":[...],"sources":["note:n-..."],
  "rationale":"为什么这样改、依据哪些信号（≤400 字）",
  "explain":"采纳前讲解（≥150 字）：这是什么、为什么改、改前改后同一场景有什么不同、风险与怎么撤销"}}],
 "dispositions":[{{"note":"n-...","outcome":"closed 或 deferred","diagnosis":"not_rule|rule_missing|rule_wrong|not_followed|tool_defect","reason":"理由（≤200 字）",
   "covered_by":{{"kb_id":"…","quote":"…"}}}}]}}
最多 {a['max_batches_per_run']} 个补丁（每份文档至多一个）。下面每个编号都必须出现在某个补丁的 sources 或 dispositions 里，恰好一次：
{', '.join(ids)}"""


def _review_head(kind: str) -> str:
    return f"""你是独立审查员。另一个模型（另一家）为用户的知识库（主库）起草了下面的{kind}，通过后会直接生效（没有人工审核，人只保留撤销）。
请严格审查，任何一条不满足就驳回：
1. 修订确实由所引用的信号支持，不是借题发挥；一条用户纠正（2 分）足以支持收窄、合并、停用或内容融合，只有 AI 自检（0.5 分）的不够；
   编号文档新增条目要有跨天或跨宿主的独立证据（硬底线凭一条用户纠正即可）；
2. 没有放宽已有门禁或底线，没有删掉仍然成立的内容或约束；
3. 与文档里其他内容不矛盾、不重复；措辞具体可执行（规则最好是“When 情境 → Do 动作”）；
4. 诊断为“规则对但没照做”的信号，没有被用来新增规则；
5. 符合《沉淀与提炼说明书》四问（可复用、稳定、有依据、属于知识库：用户个人偏好与项目事实归 EP 记忆）；
6. 不含密钥、客户隐私原文（真实人名、单位内部细节）或与知识库无关的内容。
"""


def review_prompt(kp, patch: dict, check: dict, ctx: dict) -> str:
    doc = all_docs(ctx)[patch["target_kb_id"]]
    cited = [n for n in ctx["open_notes"] if f"note:{n.get('id')}" in (patch.get("sources") or [])]
    diff = "\n".join(json.dumps(e, ensure_ascii=False) for e in check.get("diff") or [])
    ev = {k: (check.get("evidence") or {}).get(k) for k in ("basis", "units", "days", "hosts", "score")}
    if doc.get("kind") == "content":
        head = _review_head("内容文档融合修订（按处改写，系统拼成完整正文）")
        body = doc["body"][:16000]
        mech = f"证据：引用信号合计 {ev.get('score')} 分；机械检查：通过；正文 {check.get('len_before')} → {check.get('len_after')} 字"
        what = "改动（每处 before → after；新增段落 before 为空）"
    else:
        head = _review_head("按条修订")
        body = _live(doc["body"], kp)[:12000]
        mech = f"证据闸门：{json.dumps(ev, ensure_ascii=False)}；机械检查：通过；条目数 {check.get('live_before')} → {check.get('live_after')}"
        what = "条目变化（before → after）"
    return f"""{head}
## 目标文档 {doc['kb_id']}《{doc['title']}》（节选）
{body}

## 补丁：{patch.get('title')}
{what}：
{diff}

起草理由：{str(patch.get('rationale') or '')[:800]}

## 引用的信号
{chr(10).join(_note_line(kp, n, ctx) for n in cited) or '（无）'}

## 机器检查结果
{mech}

## 输出
只输出 JSON：{{"verdict":"approve" 或 "reject","reason":"一两句理由（中文）","risks":["…"]}}"""


# --------------------------------------------------------------------------- 本地机械检查（零 token）

def _secret_hit(cfg: dict, text: str) -> bool:
    return any(re.search(p, text) for p in (cfg.get("privacy") or {}).get("secret_patterns") or [])


def apply_edits(body: str, edits: Any, max_edits: int) -> tuple[str, list[dict]]:
    """内容文档的按处修订：每处 find 或 after 必须在当前正文里恰好出现一次；确定性拼出完整正文。"""
    if not isinstance(edits, list) or not edits:
        raise ValueError("修订没有 edits")
    if len(edits) > max_edits:
        raise ValueError(f"一批最多改 {max_edits} 处，这批 {len(edits)} 处")
    out, diff = body, []
    for i, e in enumerate(edits, 1):
        if not isinstance(e, dict):
            raise ValueError(f"第 {i} 处格式不对")
        if e.get("find") is not None:
            find, rep = str(e.get("find") or ""), str(e.get("replace") or "")
            anchor = find
        elif e.get("after") is not None:
            anchor, rep = str(e.get("after") or ""), str(e.get("insert") or "")
            if not rep.strip():
                raise ValueError(f"第 {i} 处：insert 为空")
        else:
            raise ValueError(f"第 {i} 处：要写 find/replace 或 after/insert")
        if len(anchor.strip()) < 8:
            raise ValueError(f"第 {i} 处：定位原文太短（≥8 字）")
        c = out.count(anchor)
        if c != 1:
            raise ValueError(f"第 {i} 处：定位原文在正文里出现 {c} 次（必须恰好 1 次，逐字照抄）")
        if e.get("find") is not None:
            if anchor.strip() == rep.strip():
                raise ValueError(f"第 {i} 处：改前改后相同")
            out = out.replace(anchor, rep, 1)
            diff.append({"id": f"第 {i} 处", "change": "改写" if rep.strip() else "删除", "before": anchor, "after": rep or None})
        else:
            idx = out.find(anchor) + len(anchor)
            pos = out.find("\n", idx)
            pos = len(out) if pos < 0 else pos
            out = out[:pos] + "\n" + rep.strip("\n") + out[pos:]
            diff.append({"id": f"第 {i} 处", "change": "新增", "before": None, "after": rep.strip("\n"), "anchor": anchor[:80]})
    return out, diff


def content_evidence(kp, ctx: dict, ids: list[str]) -> dict:
    """内容修订的证据门槛（说明书 g-39，与按条修订的收窄 / 合并同一标准）：依据信号合计 ≥2 分，
    且至少一条带外部锚点（用户纠正 / 用户标记 / 生效后改写）；只有 AI 自检的信号只作候选。"""
    notes = [n for n in ctx["open_notes"] if str(n.get("id")) in ids]
    weights = [float(kp.note_weight(n)) for n in notes]
    score = round(sum(weights), 2)
    anchored = any(w >= 1 for w in weights)
    return {"ok": score >= 2 and anchored, "score": score, "anchored": anchored, "basis": "content_g39",
            "units": len(notes), "days": len({kp.note_day(n) for n in notes}), "hosts": len({n.get("host") for n in notes})}


def _external_owner(kp, cfg: dict, kid: str) -> str | None:
    row = _doc_row(kp, kid=kid)
    if not row or row["mount"] == kp._primary(cfg)["id"]:
        return None
    mt = next((x for x in cfg.get("mounts") or [] if x["id"] == row["mount"]), {})
    return f"{mt.get('name') or row['mount']}（写入方式 {mt.get('write_mode') or '见库内规矩'}）"


def local_check(kp, cfg: dict, ctx: dict, patch: dict, a: dict | None = None) -> dict:
    """先在本地把补丁合并一遍、跑证据门槛、条目预算和机械检查；不过的不送互审（省 token）。
    这里的机械检查按一票否决执行（自动流程没有人兜底，比 flywheel.gate_enabled 默认的只挂结果更严，不是放宽）。"""
    a = a or DEFAULTS
    kid = str(patch.get("target_kb_id") or "")
    doc = all_docs(ctx).get(kid)
    if not doc:
        owner = _external_owner(kp, cfg, kid) if kid else None
        if owner:
            return {"ok": False, "reason": f"目标归属 {owner}，不归主库，自动复盘不代写（按该库的规矩写回原库）", "gate": "ownership"}
        return {"ok": False, "reason": f"目标不是可自动修订的主库文档：{kid or '（空）'}"}
    open_ids = {str(n.get("id")) for n in ctx["open_notes"]}
    sources = [s for s in (patch.get("sources") or []) if isinstance(s, str)]
    cited = sorted({m for s in sources for m in re.findall(r"note:(n-[0-9a-f]{8})", s)})
    valid = [i for i in cited if i in open_ids]
    if not valid:
        return {"ok": False, "reason": "没有引用任何未处理信号（sources 要写 note:<id>）"}
    patch["sources"] = [f"note:{i}" for i in valid]
    if doc.get("kind") == "content":
        return _content_check(kp, cfg, ctx, patch, doc, valid, a)
    ops = patch.get("ops")
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "reason": "编号文档只能按条修订，补丁没有 ops"}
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


def _content_check(kp, cfg: dict, ctx: dict, patch: dict, doc: dict, valid: list[str], a: dict) -> dict:
    if patch.get("ops"):
        return {"ok": False, "reason": "内容文档用 edits 按处修订，不用 ops"}
    edits = patch.get("edits")
    blob = json.dumps(edits, ensure_ascii=False) + str(patch.get("rationale") or "") + str(patch.get("explain") or "") + str(patch.get("title") or "")
    if _secret_hit(cfg, blob):
        return {"ok": False, "reason": "补丁里疑似含密钥"}
    ev = content_evidence(kp, ctx, valid)
    if not ev["ok"]:
        return {"ok": False, "gate": "evidence", "evidence": ev,
                "reason": f"证据不足：内容修订要求依据信号合计 ≥2 分且至少一条带外部锚点（用户纠正 / 标记 / 生效后改写），这批 {ev['score']} 分"
                          + ("" if ev["anchored"] else "、全是 AI 自检")}
    old = doc["body"]
    try:
        new, diff = apply_edits(old, edits, int(a.get("content_max_edits") or DEFAULTS["content_max_edits"]))
    except ValueError as error:
        return {"ok": False, "reason": f"补丁不合规：{error}"}
    if len(new.strip()) < len(old.strip()) * 0.6:
        return {"ok": False, "reason": "修订后正文短于原文 60%（与融合提案同一条底线）", "gate": "mechanical"}
    if kp.rule_ids(new):
        return {"ok": False, "reason": "内容修订不能引入 [g-01] 这类条目编号（编号文档另有按条修订的规矩）", "gate": "mechanical"}
    # 飞轮机械检查（_flywheel_gate）只适用于编号条目文档；内容融合与人主动沉淀一样，由提交前体检（断链、字段、不可见字符、raw/ 保护）把关
    return {"ok": True, "new_body": new, "diff": diff, "evidence": ev,
            "mechanical": {"ok": True, "ran": False, "note": "内容文档由提交前体检把关"},
            "len_before": len(old), "len_after": len(new)}


# --------------------------------------------------------------------------- 每条信号的终局（关闭 / 暂缓要过互审）

def plan_dispositions(kp, ctx: dict, draft: dict, batches: list[dict], dry_run: bool) -> tuple[list[dict], list[dict]]:
    """把起草模型的判定与补丁结果合成每条信号的终局草案。返回 (已定终局 revised, 待互审的 closed/deferred 草案)。

    - 补丁生效（或 dry-run 会生效）引用的信号 → revised，无需再审（补丁本身已过互审）；
    - 补丁没生效的信号 → 草拟 deferred，理由写明补丁被拦的原因，交互审；
    - 起草给 closed：diagnosis 必须是现有取值；非 not_rule 必须给 covered_by，摘句要在该文档原文里逐字找得到，否则改草拟 deferred；
    - 起草漏掉的信号 → 草拟 deferred（理由写明“起草未给判定”），同样交互审。"""
    open_ids = [str(n.get("id")) for n in ctx["open_notes"]]
    ok_status = ("would_apply",) if dry_run else APPLIED
    revised: dict[str, dict] = {}
    failed: dict[str, dict] = {}
    for b in batches:
        ids = [m for s in (b.get("sources") or []) if isinstance(s, str) for m in re.findall(r"note:(n-[0-9a-f]{8})", s)]
        for nid in ids:
            if nid not in open_ids:
                continue
            if b.get("status") in ok_status:
                revised[nid] = {"note": nid, "outcome": "revised", "target_kb_id": b.get("target_kb_id"), "commit": b.get("commit"),
                                "reason": f"据此修订《{b.get('title') or b.get('target_kb_id')}》"}
            else:
                failed.setdefault(nid, b)
    docs = all_docs(ctx)
    proposals: list[dict] = []
    given = {}
    for d in draft.get("dispositions") or draft.get("skipped") or []:
        if isinstance(d, dict) and str(d.get("note") or "") in open_ids:
            given.setdefault(str(d["note"]), d)
    for nid in open_ids:
        if nid in revised:
            continue
        targets = list(dict.fromkeys(([str(failed[nid].get("target_kb_id"))] if nid in failed and failed[nid].get("target_kb_id") else [])
                                     + (ctx.get("note_targets") or {}).get(nid, [])))
        if nid in failed:
            b = failed[nid]
            proposals.append({"note": nid, "outcome": "deferred", "by": "patch_failed", "targets": targets,
                              "reason": f"据此起草的修订没有生效（{b.get('status')}：{str(b.get('reason') or '')[:160]}），证据或写法不足，暂缓到有新证据"})
            continue
        d = given.get(nid)
        if not d:
            proposals.append({"note": nid, "outcome": "deferred", "by": "missing", "targets": targets,
                              "reason": "起草模型没有给出判定，暂缓到期再议"})
            continue
        outcome = str(d.get("outcome") or "").lower()
        diag = str(d.get("diagnosis") or "")
        reason = str(d.get("reason") or d.get("why") or "").strip()[:400]
        item = {"note": nid, "outcome": "deferred" if outcome != "closed" else "closed", "by": "drafter", "targets": targets,
                "reason": reason or "（起草未写理由）"}
        if diag in kp.NOTE_DIAGNOSES:
            item["diagnosis"] = diag
        if item["outcome"] == "closed":
            problem = None
            if diag not in kp.NOTE_DIAGNOSES:
                problem = "关闭必须给现有诊断取值"
            elif diag != "not_rule":
                cov = d.get("covered_by") if isinstance(d.get("covered_by"), dict) else {}
                kid, quote = str(cov.get("kb_id") or ""), str(cov.get("quote") or "").strip()
                body = (docs.get(kid) or {}).get("body")
                if body is None and kid:
                    row = _doc_row(kp, kid=kid)
                    got = _read_doc(kp, Path(ctx["root"]), row["rel"]) if row and row["mount"] == kp._primary(kp.load_config())["id"] else None
                    body = got[1] if got else None
                if len(quote) < 8 or not body or quote not in body:
                    problem = "说已被现行文档覆盖，但摘句在该文档原文里找不到"
                else:
                    item["covered_by"] = {"kb_id": kid, "quote": quote[:300]}
            if problem:
                item.update(outcome="deferred", by="close_unverified", reason=f"{problem}，改为暂缓（起草原判：关闭，{reason[:160]}）")
        proposals.append(item)
    by_id = {str(n.get("id")): n for n in ctx["open_notes"]}
    for p in proposals:  # 暂缓记录里的“条目”：信号自己点名的加上相关文档，之后指向其中任何一个的新信号会让它提前重开
        p["rules"] = list(dict.fromkeys([str(r) for r in (by_id.get(p["note"]) or {}).get("rules") or []] + p.pop("targets", [])))
    return list(revised.values()), proposals


def dispositions_prompt(kp, a: dict, ctx: dict, proposals: list[dict]) -> str:
    by_id = {str(n.get("id")): n for n in ctx["open_notes"]}
    rows = []
    for p in proposals:
        n = by_id.get(p["note"]) or {}
        rows.append(json.dumps({"note": p["note"], "判定": p["outcome"], "diagnosis": p.get("diagnosis") or "", "理由": p["reason"],
                                "已覆盖的原文": (p.get("covered_by") or {}), "信号": json.loads(_note_line(kp, n, ctx)) if n else {}},
                               ensure_ascii=False))
    return f"""你是独立审查员。另一个模型（另一家）对用户知识库（主库）的摩擦信号给出了下面的终局判定：closed（关闭，不再处理）或 deferred（证据不足，暂缓 {a['defer_days']} 天，
期间出现指向同一条目的新信号会提前重开）。判定通过后直接生效（没有人工审核）。你的任务是防止真问题被压下去：
- 关闭（closed）：not_rule 要确实不是规则或内容的问题（一次性需求、知识盲区、属于“用户这个人”的偏好与项目事实——这些归 EP 记忆）；
  其他诊断要确实已被现行文档覆盖（摘句已由机器核对确在原文中，你判断它是否真的覆盖了信号说的问题）。
- 暂缓（deferred）：要确实证据不足。用户纠正（kind=correction，2 分）一条就够修订它指向的内容或条目，不能以“只有一条”为由暂缓；
  只有 AI 自检（0.5 分）的信号按规则只作候选，暂缓是对的。diagnosis=tool_defect 表示转去改代码（不是压下）：确实是工具或代码的毛病就同意。修订被闸门或互审拦下而暂缓的，看理由是否成立。
不同意就写 disagree：该信号保持未处理，下次复盘再议。

## 判定
{chr(10).join(rows)}

## 输出
只输出 JSON：{{"items":[{{"note":"n-...","verdict":"agree 或 disagree","reason":"一句话（中文）"}}]}}，每条判定都要有。"""


def finalize_dispositions(a: dict, proposals: list[dict], verdict: dict | None, now: _dt.datetime) -> list[dict]:
    got = {}
    for it in (verdict or {}).get("items") or []:
        if isinstance(it, dict) and it.get("note"):
            got[str(it["note"])] = it
    out = []
    for p in proposals:
        v = got.get(p["note"])
        agree = bool(v) and str(v.get("verdict") or "").lower() in ("agree", "approve", "approved", "同意", "通过")
        review = {"verdict": "agree" if agree else "disagree", "reason": str((v or {}).get("reason") or ("互审没有给出意见，按不同意处理" if verdict else "互审调用失败"))[:300]}
        item = {**p, "review": review, "proposed": p["outcome"]}
        if not agree:
            item["outcome"] = "open"
        elif p["outcome"] == "deferred":
            item["until"] = _iso(now + _dt.timedelta(days=float(a["defer_days"])))
        out.append(item)
    return out


def commit_dispositions(kp, cfg: dict, run_rec: dict, items: list[dict], now: _dt.datetime) -> dict | None:
    """把互审同意的关闭与暂缓写进主库 meta/提案档案/自动复盘结案-<运行>.json 并提交（kb(review): 前缀，可用 review_undo 撤销）。
    关闭的信号以 note:<id> 引用（被引用即已处理，复用 _meta_signals 的判定）；暂缓的只写裸编号。"""
    closed = [i for i in items if i["outcome"] == "closed"]
    deferred = [i for i in items if i["outcome"] == "deferred"]
    if not closed and not deferred:
        return None
    root = Path(kp._primary(cfg)["path"]).expanduser()
    rel = kp.ARCHIVE_DIR + kp.AUTO_DISPOSITION_PREFIX + run_rec["id"] + ".json"
    data = {"kind": "auto_reflect_dispositions", "run": run_rec["id"], "at": _iso(now), "host": HOST,
            "title": f"自动复盘结案：关闭 {len(closed)} 条、暂缓 {len(deferred)} 条",
            "examined": [str(x) for x in run_rec.get("signals") or []],
            "drafter": run_rec.get("drafter"), "reviewer": run_rec.get("disposition_reviewer") or run_rec.get("reviewer"),
            "closed": [{"ref": f"note:{i['note']}", "diagnosis": i.get("diagnosis"), "reason": _no_note_refs(i["reason"]),
                        "covered_by": i.get("covered_by"), "review": {k: _no_note_refs(v) for k, v in i["review"].items()}} for i in closed],
            "deferred": [{"id": i["note"], "until": i.get("until"), "rules": i.get("rules") or [], "reason": _no_note_refs(i["reason"]),
                          **({"diagnosis": "tool_defect"} if i.get("diagnosis") == "tool_defect" else {}),
                          "review": {k: _no_note_refs(v) for k, v in i["review"].items()}} for i in deferred]}
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    w = cfg.get("write") or {}
    ok, commit, log = kp._commit(root, [rel], f"{w.get('commit_prefix', 'kb(review):')} auto-reflect dispositions {run_rec['id']}", host=HOST)
    if not ok:
        f.unlink(missing_ok=True)
        return {"ok": False, "error": log[-300:]}
    kp.audit("write", "auto_reflect_dispositions", host=HOST, run=run_rec["id"], commit=commit, closed=len(closed), deferred=len(deferred))
    return {"ok": True, "commit": commit, "path": rel}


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
    hits = lambda m: int(str(m.get("hit_at_3_count") or "0").split("/")[0])  # noqa: E731  “9/44”和“10/44”不能按文字比大小
    if hits(after) < hits(before):
        return True
    return (after.get("mrr") or 0) < (before.get("mrr") or 0) - 1e-9


def apply_patch(kp, a: dict, cfg: dict, run: dict, patch: dict, batch: dict, content_body: str | None = None) -> None:
    """content_body 不为空 = 内容文档的融合修订：提交修订后的完整正文（与人主动沉淀的融合提案同一条 propose 路径）。"""
    drafter, reviewer = run.get("drafter") or {}, run.get("reviewer") or {}
    header = (f"自动复盘 {run['id']}：起草 {drafter.get('model')}（{drafter.get('family')}），互审 {reviewer.get('model')}（{reviewer.get('family')}，"
              f"{(run.get('pairing') or {}).get('label', '')}），审查意见：{batch.get('review', {}).get('reason', '')}")
    rationale = _no_note_refs(header + "\n\n" + str(patch.get("rationale") or ""))[:3000]
    explain = _no_note_refs(str(patch.get("explain") or "")).strip()
    explain += (f"\n\n（自动复盘生效，无人工审核；{int(float(a['undo_window_hours']) // 24)} 天内可在控制台「知识库 → 飞轮与元认知 → 自动复盘记录」"
                "或「审核与撤销」一键撤销。）")
    title = (TITLE_PREFIX + str(patch.get("title") or "按条修订")).strip()[:60]
    sup = _suppressed(kp, cfg, patch, content_body)
    if sup:
        batch.update(status="suppressed", reason=f"同一改动在 {str(sup.get('at'))[:10]} 被自动回滚过（{sup.get('rev')}），{str(sup.get('until'))[:10]} 前不再重提")
        return
    before = _golden_snapshot(kp, f"auto-reflect:before {run['id']}") if a.get("golden_guard", True) else None
    try:
        if content_body is not None:
            res = kp._propose(title, content_body, host=HOST, target_kb_id=patch["target_kb_id"], sources=patch["sources"],
                              explain=rationale + "\n\n" + explain)
        else:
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
                left = ""
                try:
                    kp.review_reject(res["path"], "自动复盘：生效后黄金题集下降，已自动撤销", host=HOST)
                except Exception as quiet_exc:  # noqa: BLE001
                    _note_quiet("kb_auto_reflect.apply_patch", quiet_exc)
                    left = f"；提案没能归档，仍在 inbox：{str(quiet_exc)[:120]}"
                batch.update(status="golden_reverted", reason="生效后黄金题集下降（前3命中或 MRR 变差），已自动撤销" + left)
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


def settle(kp, a: dict, cfg: dict, ctx: dict, run_rec: dict, draft: dict, spec: dict, reviewers: list[dict], llm, budget_left,
           dry_run: bool, now: _dt.datetime) -> None:
    """每条被考察的信号落到终局：revised（补丁生效）/ closed / deferred（都要互审同意）/ open（互审不同意，下次再议）。
    正式运行把 closed 与 deferred 写成一次 kb(review): 提交，撤销这次提交即全部恢复打开。"""
    revised, proposals = plan_dispositions(kp, ctx, draft, run_rec["batches"], dry_run)
    final = list(revised)
    if proposals:
        verdict = None
        try:
            rspec, rout = _call(llm, reviewers, dispositions_prompt(kp, a, ctx, proposals), caller=CALLER_REVIEW,
                                max_tokens=int(a["disposition_review_max_tokens"]), timeout=float(a["timeout_seconds"]),
                                budget_left=budget_left, errors=run_rec["errors"])
        except Skip as s:
            rspec, rout = None, None
            run_rec["errors"].append(f"终局互审未做：{s}")
        if rspec:
            run_rec["disposition_reviewer"] = public(rspec)
            run_rec.setdefault("reviewer", public(rspec))
            run_rec.setdefault("pairing", pairing(spec, rspec))
            run_rec["tokens"]["review"] += int(rout["tokens"])
            run_rec["tokens"]["total"] += int(rout["tokens"])
            try:
                verdict = parse_json(rout["text"])
            except ValueError:
                verdict = {"items": []}
        final += finalize_dispositions(a, proposals, verdict, now)
    run_rec["dispositions"] = final
    if not dry_run:
        res = commit_dispositions(kp, cfg, run_rec, final, now)
        if res:
            run_rec["disposition_result"] = res
            if res.get("ok"):
                run_rec["disposition_commit"] = res["commit"]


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
        jg = judge_gate(kp, cfg, now)
        if jg.get("active"):  # 人主动 force 也不越过：门禁管的是“新的自动生效”，dry_run 照常可看草稿
            return {**run_rec, "status": "skipped", "reason": "judge_checkup", "text": jg.get("text")}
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
        if not ctx["docs"] and not ctx.get("content_docs"):
            run_rec.update(status="nothing", reason="主库里没有可自动修订的文档")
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
        patches, seen = [], set()
        for p in draft.get("patches") or []:
            if isinstance(p, dict) and p.get("target_kb_id") not in seen:
                seen.add(p.get("target_kb_id"))
                patches.append(p)
        patches = patches[: int(a["max_batches_per_run"])]
        reviewers = reviewer_order(cands, spec)
        if not reviewers:
            raise Skip("no_reviewer")
        for p in patches:
            if p.get("edits") is not None and not p.get("ops"):
                summary = f"按处融合 {len(p.get('edits') or [])} 处" if isinstance(p.get("edits"), list) else "按处融合"
            else:
                summary = "；".join(f"{str(o.get('op') or '').upper()} {o.get('id') or ','.join(o.get('ids') or []) or o.get('after') or o.get('section') or ''}".strip()
                                   for o in (p.get("ops") or []) if isinstance(o, dict))
            batch: dict[str, Any] = {"target_kb_id": p.get("target_kb_id"), "title": str(p.get("title") or "")[:80], "summary": summary,
                                     "ops": p.get("ops"), "edits": p.get("edits"), "sources": p.get("sources")}
            run_rec["batches"].append(batch)
            chk = local_check(kp, cfg, ctx, p, a)
            batch["sources"] = p.get("sources")
            if not chk["ok"]:
                batch.update(status="gate_rejected", reason=chk["reason"], gate=chk.get("gate") or "patch")
                continue
            doc = all_docs(ctx)[p["target_kb_id"]]
            batch["target"] = doc["rel"]
            batch["kind"] = doc.get("kind") or "rules"
            batch["diff"] = chk["diff"]
            batch["checks"] = {"evidence": {k: chk["evidence"].get(k) for k in ("basis", "units", "days", "hosts", "score")},
                               "mechanical": chk["mechanical"]}
            if batch["kind"] == "content":
                batch["checks"]["length"] = [chk["len_before"], chk["len_after"]]
            else:
                batch["checks"]["live_rules"] = [chk["live_before"], chk["live_after"]]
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
            apply_patch(kp, a, cfg, run_rec, p, batch, content_body=chk["new_body"] if batch["kind"] == "content" else None)
        settle(kp, a, cfg, ctx, run_rec, draft, spec, reviewers, llm, budget_left, dry_run, now)
        statuses = [b.get("status") for b in run_rec["batches"]]
        if any(s in APPLIED for s in statuses):
            run_rec["status"] = "applied"
        elif dry_run and "would_apply" in statuses:
            run_rec["status"] = "would_apply"
        elif (run_rec.get("disposition_result") or {}).get("ok") or (dry_run and any(
                d.get("outcome") in ("closed", "deferred") for d in run_rec.get("dispositions") or [])):
            run_rec["status"] = "would_settle" if dry_run else "settled"
        elif statuses:
            run_rec["status"] = "rejected"
        else:
            run_rec.update(status="nothing", reason="这批信号没有可生效的修订，终局判定也都没有通过互审")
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
             batches=[{k: b.get(k) for k in ("target_kb_id", "status", "commit")} for b in run_rec["batches"]],
             dispositions={o: sum(1 for d in run_rec.get("dispositions") or [] if d.get("outcome") == o) for o in OUTCOMES},
             disposition_commit=run_rec.get("disposition_commit"))


# --------------------------------------------------------------------------- 撤销窗口与控制台

def auto_commits(kp) -> set[str]:
    out = {str(b["commit"]) for r in read_runs(kp, 2000) for b in (r.get("batches") or []) if b.get("commit")}
    out |= {str(r["disposition_commit"]) for r in read_runs(kp, 2000) if r.get("disposition_commit")}
    return out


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
        at = _parse(r.get("at"))
        dc = str(r.get("disposition_commit") or "")
        d_undone = bool(dc) and any(u.startswith(dc) or dc.startswith(u) for u in undone if u)
        batch_undone = {str(b.get("commit")): b["undone"] for b in bs if b.get("commit")}
        disp = []
        for d in r.get("dispositions") or []:
            x = {k: d.get(k) for k in ("note", "outcome", "proposed", "diagnosis", "reason", "covered_by", "review", "until", "target_kb_id", "commit", "by")}
            # 撤销后的实际状态：撤销修订 → 它关闭的信号重新打开；撤销结案提交 → 关闭与暂缓一并恢复
            x["reopened"] = bool((d.get("outcome") == "revised" and batch_undone.get(str(d.get("commit")))) or
                                 (d.get("outcome") in ("closed", "deferred") and d_undone))
            disp.append(x)
        out_runs.append({k: r.get(k) for k in ("id", "at", "trigger", "status", "reason", "drafter", "reviewer", "pairing", "tokens", "signals", "friction")}
                        | {"batches": bs, "signal_count": len(r.get("signals") or []), "skipped_notes": (r.get("skipped_notes") or [])[:20],
                           "dispositions": disp, "disposition_commit": dc or None, "disposition_undone": d_undone,
                           "disposition_undoable": bool(dc and not d_undone and at and (now - at).total_seconds() <= window * 3600),
                           "outcome_counts": {o: sum(1 for x in disp if x["outcome"] == o) for o in OUTCOMES}})
    applied = [b for r in out_runs for b in r["batches"] if b["status"] == "applied" and not b["undone"]]
    return {"enabled": bool(a.get("enabled", True)), "next": d, "undo_window_hours": window, "runs": out_runs,
            "last_run": out_runs[0] if out_runs else None, "applied_open": len([b for b in applied if b["undoable"]]),
            "tokens_today": tokens_today(kp, now), "daily_token_cap": int(a["daily_token_cap"]),
            "daily_max_runs": int(a["daily_max_runs"]), "deferred_signals": int(friction.get("deferred") or 0),
            "defer_days": float(a["defer_days"])}
