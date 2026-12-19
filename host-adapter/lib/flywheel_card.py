"""J1 规则卡、J12 规则日落、J13 常驻规则对照清单。

规则卡 = 规则台账里一条的扩展字段（台账真源 meta/规则台账.json，字段全部可选，旧数据原样可读）：

  kind / origin_model / origin_case / note        已有
  reason   {phenomenon, root_cause, invalid_when}  结构化理由：失败现象、根因、失效条件
  scope    {tasks[], hosts[], model_tiers[]}        适用范围；空 = 不限
  last_replay {at, result, model, case, a_state}    上次回放时间与结果
  last_verified_at / expires_at                     复验时间与到期日（与机制级日落约定同名）
  status   active | dormant_suggested | dormant     与机制级日落约定同名
  control  {at, result, ref}                        J13 “去掉会变差”的对照记录

理由字段在注入时被剥离（``injectable_view``）：理由是给维护者看的，不进模型上下文。
"""
from __future__ import annotations

import datetime as _dt
from typing import Any

try:
    from .flywheel_common import F_EXPIRES, F_STATUS, F_VERIFIED, KINDS, STATUSES, fcfg, iso, now_local, parse_time
except ImportError:  # 直接把 lib 目录放进 sys.path 时
    from flywheel_common import F_EXPIRES, F_STATUS, F_VERIFIED, KINDS, STATUSES, fcfg, iso, now_local, parse_time  # type: ignore

REASON_KEYS = ("phenomenon", "root_cause", "invalid_when")
SCOPE_KEYS = ("tasks", "hosts", "model_tiers")
REPLAY_RESULTS = ("verified", "unreproduced", "not_fixed", "unstable", "inconclusive")
CONTROL_RESULTS = ("worse_without", "no_difference", "better_without")
CARD_KEYS = ("reason", "scope", "last_replay", F_VERIFIED, F_EXPIRES, F_STATUS, "control")
# 注入时剥离：理由、适用范围的维护信息、复验与对照记录
STRIP_ON_INJECT = ("reason", "last_replay", F_VERIFIED, F_EXPIRES, F_STATUS, "control", "note", "labeled_at", "labeled_by")
MAX_TEXT = 300


def _s(v: Any) -> str:
    return str(v or "").strip()


def normalize_card(entry: dict | None) -> dict:
    """把台账里的一条（可能只有旧字段）补成完整结构；缺的给空值，不改原对象。"""
    e = dict(entry or {})
    reason = e.get("reason") if isinstance(e.get("reason"), dict) else {}
    scope = e.get("scope") if isinstance(e.get("scope"), dict) else {}
    return {
        "kind": e.get("kind") or "unlabeled",
        "origin_model": _s(e.get("origin_model")),
        "origin_case": _s(e.get("origin_case")),
        "reason": {k: _s(reason.get(k)) for k in REASON_KEYS},
        "scope": {k: [str(x) for x in (scope.get(k) or [])] for k in SCOPE_KEYS},
        "last_replay": e.get("last_replay") if isinstance(e.get("last_replay"), dict) else {},
        F_VERIFIED: _s(e.get(F_VERIFIED)),
        F_EXPIRES: _s(e.get(F_EXPIRES)),
        F_STATUS: e.get(F_STATUS) if e.get(F_STATUS) in STATUSES else "active",
        "control": e.get("control") if isinstance(e.get("control"), dict) else {},
    }


def validate_card(entry: dict, strict: bool = False) -> list[str]:
    """返回错误清单（空 = 通过）。字段缺失不算错（向后兼容）；字段出现了就必须合规。
    strict=True 时额外要求：model_workaround 必须有 reason.invalid_when 与 expires_at。"""
    errs: list[str] = []
    e = entry or {}
    if e.get("kind") not in (None, "") and e["kind"] not in KINDS:
        errs.append(f"kind:{e['kind']}")
    if "reason" in e:
        r = e["reason"]
        if not isinstance(r, dict):
            errs.append("reason:须为对象")
        else:
            for k, v in r.items():
                if k not in REASON_KEYS:
                    errs.append(f"reason.{k}:未知字段")
                elif not isinstance(v, str) or len(v) > MAX_TEXT:
                    errs.append(f"reason.{k}:须为 ≤{MAX_TEXT} 字的字符串")
    if "scope" in e:
        sc = e["scope"]
        if not isinstance(sc, dict):
            errs.append("scope:须为对象")
        else:
            for k, v in sc.items():
                if k not in SCOPE_KEYS:
                    errs.append(f"scope.{k}:未知字段")
                elif not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    errs.append(f"scope.{k}:须为字符串列表")
    for k in (F_VERIFIED, F_EXPIRES):
        if e.get(k) not in (None, "") and not parse_time(e[k]):
            errs.append(f"{k}:须为 ISO 日期或时间")
    if e.get(F_STATUS) not in (None, "") and e[F_STATUS] not in STATUSES:
        errs.append(f"{F_STATUS}:{'/'.join(STATUSES)}")
    lr = e.get("last_replay")
    if lr not in (None, {}):
        if not isinstance(lr, dict) or lr.get("result") not in REPLAY_RESULTS or not parse_time(lr.get("at")):
            errs.append(f"last_replay:{{at, result∈{'/'.join(REPLAY_RESULTS)}}}")
    ctl = e.get("control")
    if ctl not in (None, {}):
        if not isinstance(ctl, dict) or ctl.get("result") not in CONTROL_RESULTS or not parse_time(ctl.get("at")):
            errs.append(f"control:{{at, result∈{'/'.join(CONTROL_RESULTS)}}}")
    if strict and e.get("kind") == "model_workaround":
        if not _s((e.get("reason") or {}).get("invalid_when")):
            errs.append("strict:model_workaround 需要 reason.invalid_when（什么情况下这条补丁可以退役）")
        if not _s(e.get(F_EXPIRES)):
            errs.append("strict:model_workaround 需要 expires_at")
    return errs


def merge_card_update(existing: dict | None, update: dict | None) -> dict:
    """把新字段合并进已有台账条目：只覆盖给了的字段，其余（含未知字段）原样保留；先校验再合并。"""
    update = {k: v for k, v in (update or {}).items() if v not in (None, "")}
    errs = validate_card(update)
    if errs:
        raise ValueError("card_invalid:" + "; ".join(errs))
    merged = dict(existing or {})
    for k, v in update.items():
        if k in ("reason", "scope") and isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = {**merged[k], **v}
        else:
            merged[k] = v
    return merged


def injectable_view(entry: dict | None) -> dict:
    """进入模型上下文时的视图：去掉理由、复验、对照与维护信息，只留规则本身需要的类别与适用范围。"""
    e = {k: v for k, v in (entry or {}).items() if k not in STRIP_ON_INJECT}
    return e


def completeness(entry: dict | None) -> dict:
    c = normalize_card(entry)
    has_reason = all(c["reason"].values())
    has_scope = any(c["scope"].values())
    has_verify = bool(c[F_EXPIRES] and (c[F_VERIFIED] or c["last_replay"]))
    typed = c["kind"] != "unlabeled"
    origin = bool(c["origin_case"])
    return {"typed": typed, "origin": origin, "reason": has_reason, "scope": has_scope, "verify": has_verify,
            "traceable": typed and origin, "full": typed and origin and has_reason and has_scope and has_verify}


def card_coverage(rule_ids: list[str], ledger: dict) -> dict:
    """全部现行条目的卡片完整度。traceable = 既标了类别又有起源案例（PRD 的“可追溯”）。"""
    rows = {rid: completeness(ledger.get(rid)) for rid in rule_ids}
    n = len(rows)
    count = lambda k: sum(1 for r in rows.values() if r[k])  # noqa: E731
    return {"total": n, **{k: count(k) for k in ("typed", "origin", "reason", "scope", "verify", "traceable", "full")},
            "traceable_ratio": round(count("traceable") / n, 3) if n else None,
            "missing_reason": sorted(r for r, v in rows.items() if not v["reason"])}


# ---------------------------------------------------------------- 回放结果回写（只算新字段，不写文件）

def apply_replay_result(entry: dict | None, result: str, model: str, case: str, at: str | None = None,
                        ttl_days: int = 90, a_state: str = "") -> dict:
    """一次回放判定后，台账条目应有的新值：last_replay、last_verified_at、expires_at。
    只有 verified（去掉就复发、留着就不复发）才续期；unreproduced / not_fixed 只记结果，不延长到期日。"""
    if result not in REPLAY_RESULTS:
        raise ValueError(f"replay_result:{'/'.join(REPLAY_RESULTS)}")
    when = parse_time(at) or now_local()
    e = dict(entry or {})
    e["last_replay"] = {k: v for k, v in {"at": iso(when), "result": result, "model": model, "case": case, "a_state": a_state}.items() if v}
    if result == "verified":
        e[F_VERIFIED] = iso(when)
        e[F_EXPIRES] = iso(when + _dt.timedelta(days=ttl_days))
        if e.get(F_STATUS) in ("dormant_suggested", None, ""):
            e[F_STATUS] = "active"
    return e


# ---------------------------------------------------------------- J1 计分（影子，对比现有判定）

def legacy_flag(item: dict) -> bool:
    """现有判定：有害 ≥ 2 且 ≥ 有用（helpful 是用户认可条数）。"""
    return item.get("harmful", 0) >= 2 and item.get("harmful", 0) >= item.get("helpful", 0)


def shadow_score(item: dict) -> dict:
    """影子计分（调研校准）：失败侧加权，“有用”只认回放里“去掉就复发”。
    score = 有害分（已按来源加权：用户纠正 2、事后改写 1、自检 0.5） × 1.0 − 回放验证数 × 2.0 + 回放未修好数 × 2.0；
    “用户认可”与“没被纠正”都不加分。flag = 分数 ≥ 2。"""
    harmful = float(item.get("harmful") or 0)
    score = harmful - 2.0 * int(item.get("replay_verified") or 0) + 2.0 * int(item.get("replay_not_fixed") or 0)
    return {"score": round(score, 2), "flag": score >= 2.0}


def compare_scoring(items: list[dict]) -> dict:
    """新旧判定对比：两边都标 / 只有旧标 / 只有新标 / 都不标。新判定上线前先看这张表。"""
    out = {"both": [], "legacy_only": [], "shadow_only": [], "neither": 0}
    for it in items:
        a, b = legacy_flag(it), shadow_score(it)["flag"]
        if a and b:
            out["both"].append(it["rule"])
        elif a:
            out["legacy_only"].append(it["rule"])
        elif b:
            out["shadow_only"].append(it["rule"])
        else:
            out["neither"] += 1
    return out


# ---------------------------------------------------------------- J12 日落

def effective_expiry(entry: dict | None, sunset_days: int = 90) -> "_dt.datetime | None":
    """到期日：优先 expires_at；没有就按“最近一次验证（或标注）时间 + sunset_days”推算。"""
    e = entry or {}
    if parse_time(e.get(F_EXPIRES)):
        return parse_time(e[F_EXPIRES])
    base = parse_time(e.get(F_VERIFIED)) or parse_time((e.get("last_replay") or {}).get("at")) or parse_time(e.get("labeled_at"))
    return base + _dt.timedelta(days=sunset_days) if base else None


def sunset_report(ledger: dict, live_ids: list[str], cfg: dict | None = None, now: "_dt.datetime | None" = None,
                  rule_texts: dict | None = None) -> dict:
    """model_workaround 类到期未续验的清单（休眠建议）。只出清单；
    auto_dormant_enabled 打开时另给出“应写回台账的新状态”（本函数仍不写文件，由调用方走 ledger_label）。
    自动休眠只对拐杖类（class=crutch，见 mechanism_class）生效：承重墙与保险丝豁免，列进 exempt，不写休眠。
    类别取台账的 class 字段，没有就按条目正文（rule_texts，可省略）确定性初判。
    domain_invariant 不随模型变，不日落；机制级日落由别处负责，字段名与本函数一致。"""
    f = fcfg(cfg)
    now = now or now_local()
    due, upcoming, already = [], [], []
    for rid in live_ids:
        e = ledger.get(rid) or {}
        if e.get("kind") != "model_workaround":
            continue
        exp = effective_expiry(e, int(f["sunset_days"]))
        row = {"rule": rid, "expires_at": iso(exp) if exp else "", "status": e.get(F_STATUS) or "active",
               "last_verified_at": e.get(F_VERIFIED) or "", "origin_case": e.get("origin_case") or "",
               "days_left": (exp - now).days if exp else None}
        if row["status"] == "dormant":
            already.append(row)
        elif exp and exp <= now:
            due.append(row)
        else:
            upcoming.append(row)
    due.sort(key=lambda r: r["expires_at"])
    upcoming.sort(key=lambda r: (r["days_left"] is None, r["days_left"]))
    out = {"sunset_days": int(f["sunset_days"]), "due": due, "upcoming": upcoming, "dormant": already,
           "suggestion": [r["rule"] for r in due if r["status"] == "active"], "auto_dormant": bool(f["auto_dormant_enabled"])}
    if f["auto_dormant_enabled"]:
        try:
            from .mechanism_class import rule_class
        except ImportError:
            from mechanism_class import rule_class  # type: ignore
        texts = rule_texts or {}
        cls = {r["rule"]: rule_class(ledger.get(r["rule"]), texts.get(r["rule"], ""), r["rule"]) for r in due}
        out["exempt"] = [{"rule": r["rule"], "class": cls[r["rule"]]} for r in due if cls[r["rule"]] != "crutch"]
        out["ledger_updates"] = {r["rule"]: {F_STATUS: "dormant"} for r in due if cls[r["rule"]] == "crutch"}
    else:
        out["ledger_updates"] = {r["rule"]: {F_STATUS: "dormant_suggested"} for r in due if r["status"] == "active"}
    return out


# ---------------------------------------------------------------- J13 常驻规则对照记录

def resident_control_report(items: list[dict], ledger: dict) -> dict:
    """每条常驻规则要有“去掉会变差”的对照记录。来源两种：台账 control.result == worse_without，
    或回放里该条目的起源案例有 verified（去掉它就复发）。都没有 → 进“缺对照”清单。
    适用范围声明为条件加载的规则（scope.tasks 非空）不算常驻。只出清单。"""
    have, missing, conditional = [], [], []
    for it in items:
        rid = it["rule"]
        e = ledger.get(rid) or {}
        sc = normalize_card(e)["scope"]
        if sc["tasks"]:
            conditional.append(rid)
            continue
        ctl = (e.get("control") or {}).get("result")
        if ctl == "worse_without" or int(it.get("replay_verified") or 0) > 0:
            have.append(rid)
        else:
            missing.append({"rule": rid, "kind": it.get("kind") or "unlabeled", "replay_cases": it.get("replay_cases", 0),
                            "reason": ("有回放案例但未证明" if it.get("replay_cases") else "无任何对照记录")})
    return {"resident": len(have) + len(missing), "with_control": have, "without_control": missing, "conditional": conditional,
            "ratio_with_control": round(len(have) / (len(have) + len(missing)), 3) if have or missing else None}
