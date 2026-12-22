"""J2 存量规则回填：给现行条目补类别、理由、起源案例（只出工具与 dry-run，不写任何知识库文件）。

确定性能推的先推：
  * origin：回放案例 rules 字段 > 最早指向该条的 kb_note（不晚于条目引入提交）> 引入提交（git -S）> 创立条款（随说明书迁移进来、没有失败案例）
  * reason：有起源 note 时，现象取 note 原文，根因取 note 的 diagnosis（缺省按 kind 推：纠正→规则没覆盖 / 冲突→规则与实际不符）
  * kind：已有标签保留；没有的按弱启发式给“拟定”，一律标 needs_model
需要模型判定的留接口：``fill_with_model``（默认 dry-run，只报调用数与 token 预估；真实调用走 llm_entry.call_model，
模型配置在 flywheel.backfill_model，形如 governance.contradiction_model）。

输出是“回填提案”（每条规则拟补的字段），由 flywheel-backfill.py 写成 Markdown 报告。绝不写知识库。
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Callable

try:
    from .flywheel_card import completeness
    from .flywheel_common import live_rules, parse_time, read_jsonl
except ImportError:
    from flywheel_card import completeness  # type: ignore
    from flywheel_common import live_rules, parse_time, read_jsonl  # type: ignore

DIAG_ROOT = {"not_followed": "规则是对的，但没被照做", "rule_wrong": "规则本身有错、过宽或过时",
             "rule_missing": "没有规则管这件事", "tool_defect": "工具或代码的毛病", "not_rule": "不是规则的问题"}
KIND_ROOT = {"correction": "用户纠正：既有条目没能阻止这次失败", "gap": "说明书没覆盖到这种情况", "conflict": "条目与实际情况冲突"}

# 弱启发式：这些信号偏向“补当前模型短板”（提醒、兜底、反复强调的动作）；其余默认约定类
WORKAROUND_HINTS = re.compile(r"(换个说法|零结果不等于|先读.{0,6}(调研|依据|说明书)|凭记忆|必须调用|不要越过|当场|事后会丢失|自检)")
INVARIANT_HINTS = re.compile(r"(只回|一律回|用中文|frontmatter|`status`|kb_id|目录|路径|双链|严禁|上限|禁区|宪章|各回各家)")


def infer_kind(text: str) -> dict:
    w, d = len(WORKAROUND_HINTS.findall(text)), len(INVARIANT_HINTS.findall(text))
    if w > d:
        k, conf = "model_workaround", "low"
    elif d > w:
        k, conf = "domain_invariant", "low"
    else:
        k, conf = "domain_invariant", "very_low"  # 默认约定类：误标成 workaround 会被日落，误标成约定只是不被日落
    return {"kind": k, "confidence": conf, "source": "heuristic", "needs_model": True}


def _git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def intro_commit(root: Path, rel: str, rid: str) -> dict | None:
    """条目最早出现在这份文档里的提交（git -S 找 “[rid]” 数量发生变化的最早一次）。"""
    out = _git(root, "log", "--format=%h%x09%cI%x09%s", "--reverse", f"-S[{rid}]", "--", rel).strip().splitlines()
    if not out:
        return None
    h, at, subject = (out[0].split("\t", 2) + ["", ""])[:3]
    return {"commit": h, "at": at, "subject": subject}


def trace_origin(rid: str, doc_rel: str, root: Path, cases: list[dict], notes: list[dict], founding_commits: set[str] | None = None,
                 ledger_entry: dict | None = None) -> dict:
    """一条规则的起源。优先级：台账已有 > 回放案例 > 起源 note > 引入提交。founding_commits：随说明书整体迁移引入的提交号，
    在这些提交里引入的条目没有失败案例，记为创立条款（kind=founding）。"""
    led = ledger_entry or {}
    if led.get("origin_case"):
        return {"kind": "ledger", "ref": led["origin_case"], "source": "已在台账"}
    mine = [c for c in cases if rid in (c.get("rules") or [])]
    intro = intro_commit(root, doc_rel, rid)
    if mine:
        c = sorted(mine, key=lambda c: str(c.get("at")))[0]
        return {"kind": "replay_case", "ref": c["id"], "source": "回放案例 rules 字段", "also": [x["id"] for x in mine if x["id"] != c["id"]],
                "intro": intro}
    tol = parse_time(intro["at"]) if intro else None
    pool = [n for n in notes if rid in (n.get("rules") or [])]
    if tol:
        import datetime as _dt
        early = [n for n in pool if (parse_time(n.get("at")) or tol) <= tol + _dt.timedelta(hours=1)]
        pool = early  # 引入之后才出现的 note 是后续摩擦，不是起源
    if pool:
        n = sorted(pool, key=lambda n: str(n.get("at")))[0]
        return {"kind": "note", "ref": f"note:{n['id']}", "source": "最早指向该条的 kb_note", "note_kind": n.get("kind"),
                "note_text": str(n.get("text") or "")[:200], "diagnosis": n.get("diagnosis") or "",
                "also": [f"note:{x['id']}" for x in pool if x["id"] != n["id"]][:5], "intro": intro}
    if intro and intro["commit"] in (founding_commits or set()):
        return {"kind": "founding", "ref": f"commit:{intro['commit']}", "source": "随说明书迁移引入，没有失败案例", "intro": intro}
    if intro:
        return {"kind": "commit", "ref": f"commit:{intro['commit']}", "source": "引入提交（无 note、无案例）", "intro": intro}
    return {"kind": "unknown", "ref": "", "source": "查不到"}


def proposal_for(rid: str, text: str, doc_rel: str, root: Path, ledger: dict, cases: list[dict], notes: list[dict],
                 verdicts: dict, founding_commits: set[str] | None = None) -> dict:
    """一条规则的回填提案：拟补的字段 + 每个字段的来源与是否还需要模型。"""
    led = ledger.get(rid) or {}
    origin = trace_origin(rid, doc_rel, root, cases, notes, founding_commits, led)
    kind = ({"kind": led["kind"], "source": "已在台账", "confidence": "kept", "needs_model": False} if led.get("kind") else infer_kind(text))
    fields: dict = {}
    if origin["kind"] in ("replay_case", "note"):
        fields["origin_case"] = origin["ref"]
    reason: dict = {}
    if origin["kind"] == "note":
        reason["phenomenon"] = origin["note_text"]
        reason["root_cause"] = DIAG_ROOT.get(origin.get("diagnosis")) or KIND_ROOT.get(origin.get("note_kind") or "", "")
    elif origin["kind"] == "founding":
        reason["phenomenon"] = "创立条款：随说明书迁移进来，没有对应的失败案例"
    k = kind["kind"]
    reason["invalid_when"] = ("新模型在没有这条时对起源案例回放全对（J3“真没问题”）" if k == "model_workaround"
                             else "用户约定或对应工具、目录结构变化")
    missing = [x for x in ("phenomenon", "root_cause") if not reason.get(x)]
    case_ids = [c["id"] for c in cases if rid in (c.get("rules") or [])]
    last = [verdicts[c] for c in case_ids if c in verdicts]
    return {"rule": rid, "doc": doc_rel, "text": text, "kind": kind, "origin": origin, "origin_field": fields.get("origin_case", ""),
            "reason": reason, "reason_missing": missing, "needs_model": bool(kind.get("needs_model") or missing),
            "replay_cases": case_ids, "last_replay": last[-1] if last else None,
            "current": {k2: led.get(k2) for k2 in ("kind", "origin_model", "origin_case") if led.get(k2)},
            "completeness_now": completeness(led)}


def backfill_summary(props: list[dict]) -> dict:
    n = len(props)
    cnt = lambda f: sum(1 for p in props if f(p))  # noqa: E731
    return {"rules": n,
            "already_traceable": cnt(lambda p: p["completeness_now"]["traceable"]),
            "origin_by_kind": {k: cnt(lambda p, k=k: p["origin"]["kind"] == k) for k in ("ledger", "replay_case", "note", "founding", "commit", "unknown")},
            "kind_kept": cnt(lambda p: p["kind"]["source"] == "已在台账"),
            "kind_needs_decision": [p["rule"] for p in props if p["kind"]["source"] != "已在台账"],
            "needs_model": cnt(lambda p: p["needs_model"]),
            "reason_complete_after_deterministic": cnt(lambda p: not p["reason_missing"]),
            "traceable_after": cnt(lambda p: p["origin"]["kind"] in ("ledger", "replay_case", "note"))}


# ---------------------------------------------------------------- 需要模型的部分（默认 dry-run）

FILL_PROMPT = ("你在为一条知识库规则补卡片字段。只输出 JSON：{{\"kind\": \"domain_invariant|model_workaround\", "
               "\"phenomenon\": \"这条规则防的失败现象\", \"root_cause\": \"根因\", \"invalid_when\": \"什么情况下这条可以退役\"}}。\n"
               "kind 判据：只对用户私有约定、目录与流程有意义、换更强的模型也要遵守 = domain_invariant；"
               "只是在弥补当前模型的短板（会忘、会偷懒、会跳步），更强的模型可能不需要 = model_workaround。\n\n"
               "规则编号：{rid}\n规则正文：{text}\n已知起源：{origin}\n")


def fill_with_model(props: list[dict], caller: Callable[[str], str] | None = None, max_calls: int = 60, tokens_per_call: int = 900) -> dict:
    """对 needs_model 的提案调用模型补字段。caller(prompt) → 模型原文（JSON）。
    caller 为 None = dry-run：只返回会调用几次、预估 token，不改提案。"""
    todo = [p for p in props if p["needs_model"]][:max_calls]
    if caller is None:
        return {"dry_run": True, "would_call": len(todo), "est_tokens": len(todo) * tokens_per_call, "rules": [p["rule"] for p in todo]}
    done, failed = 0, []
    for p in todo:
        try:
            raw = caller(FILL_PROMPT.format(rid=p["rule"], text=p.get("text", ""), origin=json.dumps(p["origin"], ensure_ascii=False)[:400]))
            v = json.loads(raw.strip().strip("`").removeprefix("json").strip())
        except Exception as error:
            failed.append({"rule": p["rule"], "error": str(error)[:120]})
            continue
        if v.get("kind") in ("domain_invariant", "model_workaround") and p["kind"]["source"] != "已在台账":
            p["kind"] = {"kind": v["kind"], "source": "model", "confidence": "model", "needs_model": False}
        for k in ("phenomenon", "root_cause", "invalid_when"):
            if v.get(k) and not p["reason"].get(k):
                p["reason"][k] = str(v[k])[:300]
        p["reason_missing"] = [x for x in ("phenomenon", "root_cause") if not p["reason"].get(x)]
        p["needs_model"] = bool(p["reason_missing"])
        done += 1
    return {"dry_run": False, "called": done, "failed": failed}


def default_model_caller(cfg: dict) -> Callable[[str], str]:
    """真实调用：走统一模型入口（后台优先级）。模型配置 flywheel.backfill_model = {base_url, api_key_env, model}。"""
    spec = ((cfg or {}).get("flywheel") or {}).get("backfill_model") or {}

    def caller(prompt: str) -> str:
        import os
        import urllib.request
        try:
            from .llm_entry import call_model, chat_completions_url
        except ImportError:
            from llm_entry import call_model, chat_completions_url  # type: ignore
        if not (spec.get("base_url") and spec.get("model")):
            raise ValueError("backfill_model_not_configured")
        body = {"model": spec["model"], "messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": 500}
        req = urllib.request.Request(chat_completions_url(spec["base_url"]), data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers={"Authorization": "Bearer " + os.environ.get(spec.get("api_key_env") or "", ""),
                                              "Content-Type": "application/json"}, method="POST")
        with call_model(req, timeout=60, caller="flywheel_backfill", priority="background") as resp:
            answer = json.loads(resp.read())
        return str((((answer.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
    return caller
