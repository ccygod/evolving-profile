"""J4 机械检查一票否决 + J9 攒批再改与防来回改。

J4：规则修订（apply_rule_patch 之后的新正文）合入前跑确定性检查，任何一项不过就不合入并给出原因：
  format        每条现行条目的编号唯一、核心区标记成对、“历史”区在、没有不可见 Unicode 字符、正文没有残留补丁标记
  capacity      现行条目数 ≤ 上限（默认 40），或这次修订没有增加条目（进一退一）
  duplicate     没有两条现行条目逐字重复，也没有与别份文档里的条目逐字重复
  references    修订涉及的条目里引用的 [g-xx]/[r-xx]、kb-YYYYMMDD-NNN、note:n-xxxxxxxx 都存在
  tests         相关测试（可选，注入 runner；gate_run_tests 打开才跑）
开关 flywheel.gate_enabled 默认关：关着时照常跑检查，只把结果挂在返回值的 shadow 里，不拦。
“诊断、起草、审计分开”分权用户已决定不做，只留开关 flywheel.gate_separation_enabled（默认关，打开前无任何作用）。

J9：摩擦信号攒到 5–10 条有效信号才触发一次按条修订建议；规则簇有最小冷却期；同一领域一个月内补丁 ≥3 次提醒“结构复审”；
检测“A 改成 B 又改回 A”。全部是判定函数与只读统计，不改任何文件。
"""
from __future__ import annotations

import datetime as _dt
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

try:
    from .flywheel_common import RULE_ENTRY, fcfg, live_rules, now_local, parse_time
except ImportError:
    from flywheel_common import RULE_ENTRY, fcfg, live_rules, now_local, parse_time  # type: ignore

INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")
CORE_BEGIN, CORE_END = "<!-- core:begin -->", "<!-- core:end -->"
REF_RULE = re.compile(r"\[((?:g|r)-\d{2,3})\]")
REF_KB = re.compile(r"\bkb-(?:\d{8}-\d{3}|meta-\d{3})\b")
REF_NOTE = re.compile(r"note:(n-[0-9a-f]{8})")


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _check(name: str, ok: bool, detail: str = "") -> dict:
    return {"check": name, "ok": ok, "detail": detail}


def check_format(new_body: str) -> dict:
    problems = []
    if INVISIBLE.search(new_body):
        problems.append("含不可见 Unicode 字符")
    lines = new_body.splitlines()
    ids = []
    for l in lines:
        m = RULE_ENTRY.match(l)
        if m:
            ids.append(f"{m.group(2)}-{m.group(3)}")
    body = new_body.split("\n## 历史", 1)[0]
    cur = [f"{m.group(2)}-{m.group(3)}" for m in (RULE_ENTRY.match(l) for l in body.splitlines()) if m]
    dup = sorted({i for i in cur if cur.count(i) > 1})
    if dup:
        problems.append("现行条目编号重复：" + ",".join(dup))
    begins = sum(1 for l in lines if l.strip() == CORE_BEGIN)
    ends = sum(1 for l in lines if l.strip() == CORE_END)
    if begins != ends:
        problems.append(f"核心区标记不成对（begin {begins} / end {ends}）")
    if not cur:
        problems.append("没有任何编号条目")
    if re.search(r"^(<<<<<<<|>>>>>>>|=======)", new_body, re.M):
        problems.append("残留合并冲突标记")
    return _check("format", not problems, "；".join(problems))


def check_capacity(old_body: str, new_body: str, budget: int) -> dict:
    before, after = len(live_rules(old_body)), len(live_rules(new_body))
    if budget and after > budget and after > before:
        return _check("capacity", False, f"现行 {before}→{after} 条，超过上限 {budget} 条且在增加：新增须同批合并或停用一条")
    return _check("capacity", True, f"现行 {before}→{after} 条（上限 {budget or '无'}）")


def check_duplicates(new_body: str, other_docs: dict[str, str] | None = None) -> dict:
    rules = live_rules(new_body)
    seen: dict[str, str] = {}
    problems = []
    for rid, text in rules.items():
        key = _norm(text)
        if len(key) < 12:
            continue
        if key in seen:
            problems.append(f"{rid} 与 {seen[key]} 逐字重复")
        seen[key] = rid
    for name, body in (other_docs or {}).items():
        for rid, text in live_rules(body).items():
            key = _norm(text)
            if len(key) >= 12 and key in seen and seen[key] not in (rid,):
                problems.append(f"{seen[key]} 与 {name} 里的 {rid} 逐字重复")
    return _check("duplicate", not problems, "；".join(problems))


def check_references(old_body: str, new_body: str, known_rules: set[str] | None = None, known_kb: set[str] | None = None,
                     known_notes: set[str] | None = None) -> dict:
    """只查这次修订动过的条目（新增或正文变化）里的引用，避免旧账让每次修订都失败。
    known_* 传 None = 不查那一类（拿不到集合时不假装检查过）。"""
    old, new = live_rules(old_body), live_rules(new_body)
    changed = {rid: t for rid, t in new.items() if old.get(rid) != t}
    live = set(new) | (known_rules or set())
    problems, skipped = [], []
    for rid, text in changed.items():
        if known_rules is not None:
            for ref in set(re.findall(r"(?<![\w-])((?:g|r)-\d{2,3})(?!\d)", text)):
                if ref != rid and ref not in live:
                    problems.append(f"{rid} 引用了不存在的 {ref}")
        if known_kb is not None:
            for ref in set(REF_KB.findall(text)):
                if ref not in known_kb and not ref.startswith("kb-meta-"):
                    problems.append(f"{rid} 引用了不存在的 {ref}")
        if known_notes is not None:
            for ref in set(REF_NOTE.findall(text)):
                if ref not in known_notes:
                    problems.append(f"{rid} 引用了不存在的信号 {ref}")
    for name, v in (("规则", known_rules), ("kb_id", known_kb), ("信号", known_notes)):
        if v is None:
            skipped.append(name)
    detail = "；".join(problems) + (f"（未检查：{'/'.join(skipped)}）" if skipped else "")
    return _check("references", not problems, detail)


def check_tests(runner: Callable[[], tuple[bool, str]] | None, enabled: bool) -> dict:
    if not enabled or runner is None:
        return {"check": "tests", "ok": True, "detail": "未启用", "skipped": True}
    ok, log = runner()
    return _check("tests", bool(ok), "" if ok else str(log)[-600:])


def run_pytest(workdir: Path, targets: list[str], python: str = "python3", timeout: int = 600) -> tuple[bool, str]:
    """默认的相关测试 runner：在 workdir 里跑 pytest。"""
    proc = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets], cwd=workdir, capture_output=True,
                          text=True, timeout=timeout)
    return proc.returncode == 0, (proc.stdout + proc.stderr)[-1500:]


def mechanical_check(old_body: str, new_body: str, cfg: dict | None = None, other_docs: dict[str, str] | None = None,
                     known_rules: set[str] | None = None, known_kb: set[str] | None = None, known_notes: set[str] | None = None,
                     test_runner: Callable[[], tuple[bool, str]] | None = None) -> dict:
    """一次修订的机械检查。返回 {ok, enforced, blocked, checks, failures}。
    enforced = gate_enabled；ok = 所有检查都过；blocked = enforced 且不 ok（调用方据此拒绝合入）。"""
    f = fcfg(cfg)
    checks = [check_format(new_body), check_capacity(old_body, new_body, int(f["gate_rule_budget"])),
              check_duplicates(new_body, other_docs),
              check_references(old_body, new_body, known_rules, known_kb, known_notes),
              check_tests(test_runner, bool(f["gate_run_tests"]))]
    fails = [c for c in checks if not c["ok"]]
    return {"ok": not fails, "enforced": bool(f["gate_enabled"]), "blocked": bool(f["gate_enabled"] and fails), "checks": checks,
            "failures": [f"{c['check']}：{c['detail']}" for c in fails]}


def separation_allowed(cfg: dict | None, drafter: str, auditor: str) -> dict:
    """分权开关（默认关，用户已决定不做）：打开后要求起草方与审计方不是同一个主体。关着时恒放行。"""
    f = fcfg(cfg)
    if not f["gate_separation_enabled"]:
        return {"enabled": False, "ok": True}
    return {"enabled": True, "ok": bool(drafter and auditor and drafter != auditor), "drafter": drafter, "auditor": auditor}


# =========================================================================== J9 攒批与防来回改

def effective_notes(notes: list[dict], note_weight: Callable[[dict], float], handled: set[str] | None = None) -> list[dict]:
    """有效信号：权重 > 0（不含“不是规则的问题”与认可）且尚未被修订引用。"""
    handled = handled or set()
    return [n for n in notes if note_weight(n) > 0 and n.get("kind") != "praise" and not n.get("resolved") and n.get("id") not in handled]


def domain_of_rule(rule_id: str, rule_docs: dict[str, str]) -> str:
    return rule_docs.get(rule_id) or "unassigned"


def batch_status(notes: list[dict], rule_docs: dict[str, str], note_weight: Callable[[dict], float], cfg: dict | None = None,
                 handled: set[str] | None = None, last_patch_at: dict[str, str] | None = None, now: "_dt.datetime | None" = None) -> dict:
    """按领域（规则所在文档）攒批判定。
    ready：有效信号 ≥ batch_min_signals 且不在冷却期；本批取最多 batch_max_signals 条（权重高的优先，同权重先到先处理）；
    cooling：够数但距该领域上次补丁不足 cooldown_days；
    accumulating：没到数。信号没指向任何规则的归 unassigned（只统计，不出修订建议）。
    last_patch_at：{领域: 最近一次补丁的 ISO 时间}。"""
    f = fcfg(cfg)
    now = now or now_local()
    eff = effective_notes(notes, note_weight, handled)
    by: dict[str, list[dict]] = {}
    for n in eff:
        rules = n.get("rules") or []
        for dom in sorted({domain_of_rule(r, rule_docs) for r in rules} or {"unassigned"}):
            by.setdefault(dom, []).append(n)
    out = {}
    for dom, ns in sorted(by.items()):
        ns = sorted(ns, key=lambda n: (-note_weight(n), str(n.get("at") or "")))
        last = parse_time((last_patch_at or {}).get(dom))
        cool_left = 0
        if last:
            cool_left = max(0, int(f["cooldown_days"]) - (now - last).days)
        if dom == "unassigned":
            state = "no_target"
        elif len(ns) < int(f["batch_min_signals"]):
            state = "accumulating"
        elif cool_left:
            state = "cooling"
        else:
            state = "ready"
        take = ns[:int(f["batch_max_signals"])] if state == "ready" else []
        out[dom] = {"valid_signals": len(ns), "state": state, "cooldown_days_left": cool_left, "need": max(0, int(f["batch_min_signals"]) - len(ns)),
                    "batch": [n.get("id") for n in take], "rules_touched": sorted({r for n in take for r in (n.get("rules") or [])}),
                    "weight_sum": round(sum(note_weight(n) for n in ns), 2)}
    return {"min": int(f["batch_min_signals"]), "max": int(f["batch_max_signals"]), "cooldown_days": int(f["cooldown_days"]),
            "enforced": bool(f["batch_enabled"]), "domains": out, "ready": [d for d, v in out.items() if v["state"] == "ready"]}


def structural_review(patch_log: list[dict], cfg: dict | None = None, now: "_dt.datetime | None" = None) -> dict:
    """同一领域窗口（默认 30 天）内补丁次数 ≥ structural_review_patches → 提醒“结构复审”。
    patch_log：[{domain, at}]，一次补丁提交一行。"""
    f = fcfg(cfg)
    now = now or now_local()
    since = now - _dt.timedelta(days=int(f["structural_review_window_days"]))
    count: dict[str, int] = {}
    for row in patch_log:
        at = parse_time(row.get("at"))
        if at and at >= since:
            count[row.get("domain") or "unassigned"] = count.get(row.get("domain") or "unassigned", 0) + 1
    need = int(f["structural_review_patches"])
    return {"window_days": int(f["structural_review_window_days"]), "threshold": need, "counts": count,
            "review": sorted(d for d, c in count.items() if c >= need)}


def detect_flip_flops(history: dict[str, list[tuple[str, str]]]) -> list[dict]:
    """检测“A 改成 B 又改回 A”。history：{规则编号: [(提交时间, 条目正文), ...]}，按时间升序。
    正文做空白归一后比较：出现 x_i == x_{i+2} 且 x_i != x_{i+1} 就是一次来回改。"""
    out = []
    for rid, versions in history.items():
        keys = [_norm(t) for _, t in versions]
        # 先去掉相邻重复（同一版本被多次提交）
        comp = [(versions[i][0], keys[i]) for i in range(len(keys)) if i == 0 or keys[i] != keys[i - 1]]
        for i in range(len(comp) - 2):
            if comp[i][1] == comp[i + 2][1] and comp[i][1] != comp[i + 1][1]:
                out.append({"rule": rid, "reverted_at": comp[i + 2][0], "changed_at": comp[i + 1][0], "from": comp[i][0]})
    return out


def git_patch_history(root: Path, rel: str, limit: int = 60) -> dict:
    """读个人知识库里一份规则文档的提交历史（只读）：补丁提交时间 + 每条规则逐版本的正文。
    返回 {"commits": [{commit, at, subject}], "versions": {rule: [(at, text)]}}，时间升序。"""
    def git(*a):
        return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *a], capture_output=True, text=True)
    log = git("log", f"-{limit}", "--format=%h%x09%cI%x09%s", "--", rel).stdout.splitlines()
    commits = []
    for line in log:
        parts = line.split("\t", 2)
        if len(parts) == 3:
            commits.append({"commit": parts[0], "at": parts[1], "subject": parts[2]})
    commits.reverse()
    versions: dict[str, list[tuple[str, str]]] = {}
    for c in commits:
        shown = git("show", f"{c['commit']}:{rel}")
        if shown.returncode != 0:
            continue
        text = shown.stdout
        if text.startswith("---"):
            end = text.find("\n---", 3)
            text = text[end + 4:] if end > 0 else text
        for rid, t in live_rules(text).items():
            versions.setdefault(rid, []).append((c["at"], t))
    return {"commits": commits, "versions": versions}
