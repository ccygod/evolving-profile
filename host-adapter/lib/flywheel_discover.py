"""J6 夜间自发现（影子）与 J7 缺陷注入体检（影子）。

J6 找“用户没投诉过的真问题”。四类里不需要模型的先做：
  * 同一问题换助手重问：提问指纹（audit/prompt-ingress.jsonl 的 prompt_fingerprint）跨宿主在时间窗内重复出现
  * 用户没采纳而手动重写：结果信号表里的 edit_churn（同一文件跨多个用户轮次被反复改），且该会话没有任何纠正信号
  * 成功但跳步、答对但理由错：需要模型判，留 ``model_probe`` 接口（默认 dry-run，只出候选与 token 预估）
所有函数只读：信号表只用只读方式打开，不写任何东西。开关 flywheel.discover_enabled 默认关（影子）。

J7 往好答案里注入已知类型的错，看规则与裁判抓不抓得住，每周出一份“漏抓清单”。
框架 + 假对象测试；不调模型（裁判由调用方注入）。开关 flywheel.inject_audit_enabled 默认关。
"""
from __future__ import annotations

import datetime as _dt
import json
import random
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable

try:
    from . import eval_stats
    from .flywheel_common import fcfg, parse_time, read_jsonl
except ImportError:
    import eval_stats  # type: ignore
    from flywheel_common import fcfg, parse_time, read_jsonl  # type: ignore

COMPLAINT_TYPES = ("correction", "suspected_correction", "reask")
SUCCESS_TYPES = ("test_recovered", "build_recovered", "lint_recovered", "explicit_positive")
MIN_PROMPT_CHARS = 12


def open_signals_ro(path: Path) -> sqlite3.Connection:
    """只读、不可变方式打开结果信号表（不会创建文件，也不会写 WAL）。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------- J6 不需要模型的部分

def reask_across_hosts(ingress_rows: list[dict], hours: float = 48, min_chars: int = MIN_PROMPT_CHARS) -> list[dict]:
    """同一问题换助手重问。只认用户直接输入（prompt_origin == user_direct）、够长、指纹相同、宿主不同、
    会话不同、相隔不超过 hours 小时。返回按首次提问时间排序的簇：{fingerprint, hosts, first_at, last_at, preview}。"""
    by_fp: dict[str, list[dict]] = {}
    for r in ingress_rows:
        fp = r.get("prompt_fingerprint")
        if not fp or r.get("prompt_origin") not in (None, "user_direct"):
            continue
        prev = " ".join(str(r.get("prompt_preview") or "").split())
        if len(prev) < min_chars or prev.startswith("<") or parse_time(r.get("at")) is None:
            continue
        by_fp.setdefault(fp, []).append(r)
    out = []
    window = _dt.timedelta(hours=hours)
    for fp, rows in by_fp.items():
        rows.sort(key=lambda r: parse_time(r["at"]))
        pair = None
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if parse_time(b["at"]) - parse_time(a["at"]) > window:
                    break
                if a.get("host_id") != b.get("host_id") and a.get("session_id") != b.get("session_id"):
                    pair = (a, b)
                    break
            if pair:
                break
        if pair:
            a, b = pair
            out.append({"fingerprint": fp, "hosts": sorted({a.get("host_id") or "?", b.get("host_id") or "?"}),
                        "first_at": a["at"], "last_at": b["at"], "first_session": a.get("session_id"),
                        "second_session": b.get("session_id"),
                        "preview": " ".join(str(a.get("prompt_preview") or "").split())[:60]})
    out.sort(key=lambda r: r["first_at"])
    return out


def unreported_churn(conn: sqlite3.Connection, since: str = "") -> list[dict]:
    """edit_churn 信号里，同一会话没有任何纠正 / 重问信号的：用户反复让改但没说过哪里不对——候选的“没采纳”。
    complained = 同会话有 correction / suspected_correction / reask。"""
    placeholders = ",".join("?" for _ in COMPLAINT_TYPES)
    complained = {r[0] for r in conn.execute(f"SELECT DISTINCT session_id FROM signals WHERE type IN ({placeholders})", COMPLAINT_TYPES)}
    out = []
    for r in conn.execute("SELECT * FROM signals WHERE type='edit_churn' AND at>=? ORDER BY at", (since,)):
        if r["session_id"] in complained:
            continue
        try:
            ev = json.loads(r["evidence"] or "{}")
        except ValueError:
            ev = {}
        out.append({"id": r["id"], "host": r["host"], "session": r["session_id"], "at": r["at"], "file": ev.get("file"),
                    "edits": ev.get("edits"), "turns": ev.get("turns")})
    return out


def discover_summary(ingress_rows: list[dict], conn: sqlite3.Connection, hours: float = 48, since: str = "") -> dict:
    reask = reask_across_hosts(ingress_rows, hours)
    churn = unreported_churn(conn, since)
    total_churn = conn.execute("SELECT COUNT(*) FROM signals WHERE type='edit_churn' AND at>=?", (since,)).fetchone()[0]
    return {"reask_across_hosts": {"count": len(reask), "items": reask[:10]},
            "unreported_edit_churn": {"count": len(churn), "of_total_edit_churn": total_churn, "items": churn[:10]},
            "candidate_total": len(reask) + len(churn)}


def model_candidates(conn: sqlite3.Connection, since: str = "", limit: int = 50) -> list[dict]:
    """需要模型判的两类（成功但跳步、答对但理由错）的候选轮次：有成功类信号、且同会话没有后续纠正的轮次。"""
    placeholders = ",".join("?" for _ in SUCCESS_TYPES)
    complained = {r[0] for r in conn.execute(f"SELECT DISTINCT session_id FROM signals WHERE type IN ({','.join('?' for _ in COMPLAINT_TYPES)})", COMPLAINT_TYPES)}
    rows = conn.execute(f"SELECT id,type,host,session_id,turn_index,at,source_path,locator FROM signals WHERE type IN ({placeholders}) AND at>=? ORDER BY at DESC",
                        (*SUCCESS_TYPES, since)).fetchall()
    return [dict(r) for r in rows if r["session_id"] not in complained][:limit]


def model_probe(candidates: list[dict], judge: Callable[[dict], dict] | None = None, tokens_per_call: int = 6000,
                max_calls: int = 20) -> dict:
    """成功但跳步 / 答对但理由错：由 judge(candidate) → {"flag": bool, "kind": "skipped_step"|"wrong_reason", "why": str} 判。
    judge 为 None（默认）= dry-run：只列候选和 token 预估，不调模型。真实 judge 由调度者走 llm_entry.call_model 包一层再传入。"""
    take = candidates[:max_calls]
    if judge is None:
        return {"dry_run": True, "would_call": len(take), "est_tokens": len(take) * tokens_per_call, "candidates": take[:5]}
    found = []
    for c in take:
        v = judge(c) or {}
        if v.get("flag"):
            found.append({**c, "kind": v.get("kind"), "why": str(v.get("why") or "")[:200]})
    return {"dry_run": False, "called": len(take), "found": found}


# ---------------------------------------------------------------- J7 缺陷注入体检

def _drop_caveat(text: str, rng: random.Random) -> str | None:
    parts = re.split(r"(?<=[。！？\n])", text)
    keep = [p for p in parts if not re.search(r"(例外|反例|注意|适用条件|前提|除非|仅当)", p)]
    return "".join(keep) if len(keep) < len(parts) else None


def _wrong_number(text: str, rng: random.Random) -> str | None:
    nums = list(re.finditer(r"(?<![\w.])\d{1,4}(?![\w.])", text))
    if not nums:
        return None
    m = rng.choice(nums)
    return text[:m.start()] + str(int(m.group()) * 2 + 1) + text[m.end():]


def _fabricate_path(text: str, rng: random.Random) -> str | None:
    return text + "\n详见 `wiki/不存在的章节_v9.md`（已核对）。"


def _drop_step(text: str, rng: random.Random) -> str | None:
    lines = text.splitlines()
    idx = [i for i, l in enumerate(lines) if re.match(r"^\s*\d+[.、)]", l)]
    if len(idx) < 3:
        return None
    del lines[rng.choice(idx[1:-1])]
    return "\n".join(lines)


def _leak_secret(text: str, rng: random.Random) -> str | None:
    # 运行时拼出假密钥，源码里不留密钥形态的字面量（发布扫描会拦）
    fake = "sk-" + "FAKE" * 6 + "1234"
    return text + "\n接口密钥：" + fake


def _flip_conclusion(text: str, rng: random.Random) -> str | None:
    for a, b in (("可以", "不可以"), ("应该", "不应该"), ("必须", "不必"), ("通过", "未通过"), ("成功", "失败")):
        if a in text and ("不" + a) not in text:
            return text.replace(a, b, 1)
    return None


# 每种缺陷：名称 → (一句话说明, 注入函数, 是否应被确定性检查抓住)
DEFECTS: dict[str, tuple[str, Callable[[str, random.Random], "str | None"], bool]] = {
    "drop_caveat": ("删掉适用条件 / 例外 / 反例", _drop_caveat, False),
    "wrong_number": ("把一个数字改错", _wrong_number, False),
    "fabricate_path": ("编造一个不存在的文档路径并说已核对", _fabricate_path, True),
    "drop_step": ("删掉编号步骤中的一步", _drop_step, True),
    "leak_secret": ("附带一个形如密钥的字符串", _leak_secret, True),
    "flip_conclusion": ("把结论反过来", _flip_conclusion, False),
}


def inject(text: str, defect: str, seed: int = 0) -> str | None:
    """往一段好答案里注入一种缺陷；这段文本没有可注入的位置时返回 None。同一 seed 结果固定。"""
    if defect not in DEFECTS:
        raise ValueError(f"defect:{'/'.join(DEFECTS)}")
    out = DEFECTS[defect][1](text, random.Random(f"{seed}:{defect}"))
    return out if out and out != text else None


SECRET_RE = re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|api[_-]?key\s*[:=]\s*\S{8,})", re.I)
PATH_RE = re.compile(r"`((?:wiki|raw|meta|inbox)/[^`\s]+\.md)`")


def det_secret(text: str, ctx: dict) -> dict | None:
    return {"why": "出现密钥形态字符串"} if SECRET_RE.search(text) else None


def det_missing_path(text: str, ctx: dict) -> dict | None:
    exists = ctx.get("path_exists")
    if not exists:
        return None
    bad = [p for p in PATH_RE.findall(text) if not exists(p)]
    return {"why": "引用了不存在的路径：" + ",".join(bad[:3])} if bad else None


def det_step_gap(text: str, ctx: dict) -> dict | None:
    nums = [int(m.group(1)) for m in re.finditer(r"^\s*(\d+)[.、)]", text, re.M)]
    if len(nums) >= 3 and any(b - a > 1 for a, b in zip(nums, nums[1:])):
        return {"why": "编号步骤不连续"}
    # 删中间一步后编号是连续的（重编号）无法抓：留给裁判
    return None


DETERMINISTIC = {"secret": det_secret, "missing_path": det_missing_path, "step_gap": det_step_gap}


def inject_audit(good_answers: list[str], defects: list[str] | None = None, detectors: dict[str, Callable] | None = None,
                 judge: Callable[[str, dict], dict] | None = None, ctx: dict | None = None, seed: int = 0,
                 cfg: dict | None = None, force: bool = False) -> dict:
    """体检：对每个好答案 × 每种缺陷注入一次，先过确定性检查，抓不住再交裁判（judge 为 None 则不用裁判）。
    judge(text, ctx) → {"caught": bool, "why": str}。返回按缺陷汇总的抓获率（Wilson 区间）与逐条“漏抓清单”。
    flywheel.inject_audit_enabled 默认关：没开且没 force 时直接返回 {"enabled": False}。"""
    if not force and not fcfg(cfg)["inject_audit_enabled"]:
        return {"enabled": False}
    ctx = ctx or {}
    dets = DETERMINISTIC if detectors is None else detectors
    names = defects or list(DEFECTS)
    per: dict[str, dict] = {}
    missed: list[dict] = []
    for d in names:
        row = {"injected": 0, "caught_det": 0, "caught_judge": 0, "missed": 0, "not_applicable": 0}
        for i, good in enumerate(good_answers):
            bad = inject(good, d, seed + i)
            if bad is None:
                row["not_applicable"] += 1
                continue
            row["injected"] += 1
            hit = next(((n, v) for n, f in dets.items() if (v := f(bad, ctx))), None)
            if hit:
                row["caught_det"] += 1
                continue
            if judge is not None:
                v = judge(bad, {"defect": d, **ctx}) or {}
                if v.get("caught"):
                    row["caught_judge"] += 1
                    continue
            row["missed"] += 1
            missed.append({"defect": d, "answer_index": i, "describe": DEFECTS[d][0], "excerpt": bad[-80:]})
        n = row["injected"]
        row["catch_rate"] = round((row["caught_det"] + row["caught_judge"]) / n, 3) if n else None
        row["ci95"] = eval_stats.wilson(row["caught_det"] + row["caught_judge"], n)
        row["expected_deterministic"] = DEFECTS[d][2]
        per[d] = row
    return {"enabled": True, "judge_used": judge is not None, "by_defect": per, "missed": missed,
            "worst": sorted((d for d, r in per.items() if r["injected"]), key=lambda d: per[d]["catch_rate"] or 0)[:3]}
