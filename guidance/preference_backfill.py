"""存量偏好清理（EP 7.0.0 M3，PRD F5）。默认 dry-run，只读。

三步：
  (a) scope     给生效偏好补结构化作用域（domains/media/项目）、时间字段、七维归类、是否助手补偿规则、硬谓词；
  (b) adjudicate 待复核条目的自动裁决（通过 / 不过并给原因 / 合并到已有条目）；
  (d) classify  F8 维度归类（八类）的单独执行入口：只用确定性规则，默认 dry-run 列出将改判的条目（编号与新旧维度），
                ``--apply`` 只对改判的条目写派生修订（governance.dimension），按批日志可 ``--rollback``。
  (e) promote   F9 情境层偏好出现第二个独立信号后升稳定层（不提问）：默认 dry-run 列出可升级的，``--apply`` 写派生修订，可 ``--rollback``。
  (c) rereview  用新评审规则重评旧发布评审里证据可定位的候选——统计在这里做，真正的重评由发布链路在
                打开 ``EP_PREF_REVIEW_MODE_SCORED=1`` 后完成（它还负责回读原文与发布），见报告的上线步骤。
                试跑：``--sample N --seed S`` 分层抽 N 条（默认只输出结构与词元估算，不发模型；``--dry-run-prompts`` 同义；
                加 ``--with-model`` 才发，结果只写 ``--report`` 文件，不写偏好库）。

确定性规则能做的先做掉、不调模型；需要模型的条目（判不准的补偿规则、模糊维度、待复核裁决）走
``call_model(..., caller="preference_backfill", priority="background")``，预算触线（BudgetPaused）时保存断点、
以退出码 75 正常退出，下次从断点继续。

写入（只有显式 ``--apply``）：分批，每批一个日志文件；断点文件记录已完成的条目；``--rollback <批号>``
按日志逆序恢复上一修订（派生修订不删，只停用）。

    python preference_backfill.py --config <guidance-v1.json> --step scope            # dry-run 统计
    python preference_backfill.py --config ... --step scope --with-model             # dry-run 并估算模型用量
    python preference_backfill.py --config ... --step scope --apply --batch-size 20   # 写入（调度者执行）
    python preference_backfill.py --config ... --rollback <批号>
"""
from __future__ import annotations

import argparse
import datetime as dt
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import urllib.parse
import urllib.request

from preference_governance import coerce_list, derive_governance, load_config, short_statement

STATE_ROOT = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile")))
DEFAULT_WORKDIR = STATE_ROOT / "guidance-v1" / "preference-backfill"
API = os.environ.get("EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088").rstrip("/")
EX_TEMPFAIL = 75
CHARS_PER_TOKEN = 1.6       # 中文为主的提示词，经验值
OUTPUT_TOKENS_PER_ITEM = 180
MERGE_SIMILARITY = 0.8


# ---- 只读读取 ------------------------------------------------------------------------------------

def read_units(db_path: str | Path, *, immutable: bool = True) -> list[dict]:
    """只读读取生效条目与审计（不经 GuidanceRepository，避免它在打开时建表/改 WAL）。

    ``immutable=True``（默认，真实库）不读 WAL；若库旁有非空 ``-wal`` 文件，结果可能缺最近的写入，
    ``wal_pending`` 会提示。``--apply`` 走 GuidanceRepository，不受此影响。"""
    db = sqlite3.connect(f"file:{Path(db_path)}?mode=ro" + ("&immutable=1" if immutable else ""), uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT unit_id,revision,publication_id,payload_json,created_at FROM unit_revisions WHERE active=1 ORDER BY created_at").fetchall()
        audits = {(a["unit_id"], a["revision"]): dict(a) for a in db.execute("SELECT * FROM unit_audits").fetchall()}
        history = db.execute("SELECT unit_id,revision FROM unit_audits WHERE state='needs_review'").fetchall()
    finally:
        db.close()
    units = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        audit = audits.get((row["unit_id"], row["revision"]))
        payload.update(id=row["unit_id"], revision=row["revision"], publication_id=row["publication_id"], activated_at=row["created_at"],
                       preference_audit=({**audit, "audit": json.loads(audit["audit_json"])} if audit else
                                         {"state": "not_reviewed", "reason": "audit_required"}))
        units.append(payload)
    active = {(u["id"], u["revision"]) for u in units}
    for unit in units:
        unit["_needs_review_history_rows"] = sum(1 for h in history if h["unit_id"] == unit["id"] and (h["unit_id"], h["revision"]) not in active)
    return units


def wal_pending(db_path: str | Path) -> bool:
    wal = Path(str(db_path) + "-wal")
    return wal.exists() and wal.stat().st_size > 0


def http_get(path: str, timeout: int = 10) -> dict | None:
    try:
        with urllib.request.urlopen(API + path, timeout=timeout) as response:  # 只读接口
            return json.loads(response.read())
    except Exception:
        return None


def source_context(unit: dict, bank_id: str | None, getter=http_get) -> dict:
    """来源记忆的项目路径与宿主（只读 GET）。没有 bank 或取不到时返回空，不影响其余确定性规则。"""
    projects, hosts = set(), set()
    for ref in coerce_list(unit.get("evidence_refs")):
        if not isinstance(ref, dict):
            continue
        record = ref.get("source_record") if isinstance(ref.get("source_record"), dict) else {}
        if record.get("project"):
            projects.add(str(record["project"]))
        memory_id = ref.get("memory_id")
        if not memory_id or not bank_id:
            continue
        memory = getter("/v1/default/banks/" + urllib.parse.quote(bank_id, safe="") + "/memories/" + urllib.parse.quote(str(memory_id), safe=""))
        meta = (memory or {}).get("metadata") or {}
        if meta.get("project"):
            projects.add(str(meta["project"]))
        host = meta.get("origin_agent") or next((t.split(":", 1)[1] for t in (memory or {}).get("tags") or [] if str(t).startswith("host:")), None)
        if host:
            hosts.add(str(host))
    return {"projects": sorted(projects), "hosts": sorted(hosts)}


# ---- (a) 结构化作用域 ------------------------------------------------------------------------------

def plan_scope(units: list[dict], contexts: dict[str, dict], config: dict | None = None) -> list[dict]:
    config = config or load_config()
    plan = []
    for unit in units:
        ctx = contexts.get(unit["id"]) or {"projects": [], "hosts": []}
        gov = derive_governance(unit, source_projects=ctx["projects"], source_hosts=set(ctx["hosts"]), config=config)
        plan.append({"id": unit["id"], "revision": unit["revision"], "governance": gov, "needs_model": gov["needs_model"],
                     "audit_state": (unit.get("preference_audit") or {}).get("state")})
    return plan


# ---- (b) 待复核裁决 --------------------------------------------------------------------------------

def _bigrams(text: str) -> set[str]:
    value = re.sub(r"[^0-9a-z一-鿿]+", "", str(text or "").casefold())
    return {value[i:i + 2] for i in range(len(value) - 1)}


def similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def plan_adjudication(units: list[dict]) -> list[dict]:
    """确定性部分：与某条已通过条目高度重复的 → 合并（标记被取代、指向已通过条目）；其余交模型裁决。"""
    approved = [u for u in units if (u.get("preference_audit") or {}).get("state") == "approved"]
    plan = []
    for unit in units:
        if (unit.get("preference_audit") or {}).get("state") != "needs_review":
            continue
        best = max(((similarity(unit.get("text"), other.get("text")), other) for other in approved if other["id"] != unit["id"]),
                   key=lambda pair: pair[0], default=(0.0, None))
        if best[1] is not None and best[0] >= MERGE_SIMILARITY:
            plan.append({"id": unit["id"], "revision": unit["revision"], "decision": "merge", "merge_into": best[1]["id"],
                         "similarity": round(best[0], 3), "by": "deterministic",
                         "closes_history_rows": unit.get("_needs_review_history_rows", 0)})
        else:
            plan.append({"id": unit["id"], "revision": unit["revision"], "decision": None, "by": "model",
                         "nearest": best[1]["id"] if best[1] else None, "similarity": round(best[0], 3),
                         "audit_reason": str((unit.get("preference_audit") or {}).get("reason") or "")[:120],
                         "closes_history_rows": unit.get("_needs_review_history_rows", 0)})
    return plan


# ---- 模型步骤（只在 --with-model 且非 dry-run 估算时发出） ---------------------------------------------

def scope_prompt(items: list[dict], config: dict) -> str:
    return (
        "你在整理用户偏好的结构化字段。对每条偏好判断：\n"
        "1. is_assistant_compensation：它是不是针对某个特定助手/模型的毛病写的纠偏规则（对其他助手不成立），"
        "而不是用户本人对所有助手都成立的偏好；是则给出 target_assistants（" + ",".join(config["assistant_compensation"]["assistants"]) + "）。\n"
        "2. dimension：从 " + ",".join(config["dimensions"]["order"]) + " 里选一个最贴切的。\n"
        "3. domains：从 " + ",".join(config["domains"]["order"]) + " 里选 0–3 个（不限领域就给空列表）。\n"
        "只返回 JSON {\"results\":[{\"id\":\"...\",\"is_assistant_compensation\":false,\"target_assistants\":[],"
        "\"dimension\":\"...\",\"domains\":[],\"reason\":\"\"}]}，每个输入恰好一项。\n输入：\n"
        + json.dumps(items, ensure_ascii=False))


def adjudication_prompt(items: list[dict]) -> str:
    return (
        "你在复核待定的用户偏好。每项给出偏好正文、适用条件、例外、待复核原因，以及最相近的已通过偏好。逐项裁决：\n"
        "pass（作为用户偏好成立，必要时把绝对措辞改成参考口径不影响通过）/ fail（不成立，给出具体原因）/"
        " merge（与最相近条目说的是同一件事，合并到它）。时效性或工具版本类主张如果仍是用户的做事偏好，可以通过并在 reason 写明“使用前核对现状”。\n"
        "只返回 JSON {\"results\":[{\"id\":\"...\",\"decision\":\"pass|fail|merge\",\"merge_into\":null,\"reason\":\"\"}]}，每个输入恰好一项。\n输入：\n"
        + json.dumps(items, ensure_ascii=False))


def scope_items(units_by_id: dict, plan: list[dict]) -> list[dict]:
    return [{"id": row["id"], "text": short_statement(units_by_id[row["id"]], 240),
             "applies_when": [str(v) for v in coerce_list(units_by_id[row["id"]].get("applies_when"))][:4],
             "hint": row["needs_model"]} for row in plan if row["needs_model"]]


def adjudication_items(units_by_id: dict, plan: list[dict]) -> list[dict]:
    items = []
    for row in plan:
        if row["by"] != "model":
            continue
        unit = units_by_id[row["id"]]
        nearest = units_by_id.get(row.get("nearest")) if row.get("nearest") else None
        items.append({"id": row["id"], "text": short_statement(unit, 300),
                      "applies_when": [str(v) for v in coerce_list(unit.get("applies_when"))][:4],
                      "exceptions": [str(v) for v in coerce_list(unit.get("exceptions"))][:4],
                      "review_reason": row.get("audit_reason"),
                      "nearest_approved": ({"id": nearest["id"], "text": short_statement(nearest, 200)} if nearest else None)})
    return items


def estimate_tokens(prompt_builder, items: list[dict], batch_size: int) -> dict:
    batches = [items[i:i + batch_size] for i in range(0, len(items), batch_size)]
    prompt_tokens = sum(int(len(prompt_builder(batch)) / CHARS_PER_TOKEN) for batch in batches)
    output_tokens = OUTPUT_TOKENS_PER_ITEM * len(items)
    return {"items": len(items), "batches": len(batches), "prompt_tokens": prompt_tokens, "output_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens}


def run_model(prompt: str, expected: set[str], cfg: dict, *, caller: str = "preference_backfill", call=None) -> list[dict]:
    """经统一入口发一次后台模型调用；预算触线时 BudgetPaused 原样抛出，由调用方保存断点。"""
    from llm_budget_guard import call_model, chat_completions_url

    call = call or call_model
    body = {"model": cfg["HINDSIGHT_API_LLM_MODEL"], "messages": [{"role": "user", "content": prompt}], "temperature": 0,
            "max_tokens": 8192, "enable_thinking": False, "response_format": {"type": "json_object"}}
    request = urllib.request.Request(chat_completions_url(cfg["HINDSIGHT_API_LLM_BASE_URL"]),
                                     data=json.dumps(body, ensure_ascii=False).encode(),
                                     headers={"Authorization": "Bearer " + cfg["HINDSIGHT_API_LLM_API_KEY"],
                                              "Content-Type": "application/json"})
    with call(request, timeout=600, caller=caller, priority="background") as response:
        value = json.loads(response.read())
    raw = value["choices"][0]["message"]["content"].strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    rows = json.loads(raw)
    rows = rows if isinstance(rows, list) else rows.get("results")
    if not isinstance(rows, list) or {row.get("id") for row in rows} != expected:
        raise ValueError("model_result_id_mismatch")
    return rows


def apply_scope_model(row: dict, result: dict, config: dict) -> dict:
    gov = dict(row["governance"])
    if result.get("dimension") in config["dimensions"]["order"]:
        gov.update(dimension=result["dimension"], dimension_basis="model")
    domains = [d for d in result.get("domains") or [] if d in config["domains"]["order"]]
    if "domains_too_broad" in row["needs_model"] or domains:
        gov["scope"] = {**gov["scope"], "domains": domains}
    if result.get("is_assistant_compensation") is True:
        entry = config["assistant_compensation"]["registry"]["default_entry"]
        gov.update(kind="assistant_compensation",
                   assistant_compensation={"target_assistants": [a for a in result.get("target_assistants") or []
                                                                 if a in config["assistant_compensation"]["assistants"]],
                                           "compensates": entry["compensates"], "retire_when": entry["retire_when"], "basis": "model"})
    elif result.get("is_assistant_compensation") is False and gov.get("kind") == "assistant_compensation":
        gov.update(kind="user_preference", assistant_compensation=None)
    gov["needs_model"] = []
    gov["derived_by"] = gov.get("derived_by", "") + "+model"
    return {**row, "governance": gov, "needs_model": [], "model_reason": str(result.get("reason") or "")[:200]}


# ---- (d) 维度归类的单独执行入口（F8） -----------------------------------------------------------------------

def plan_classify(units: list[dict], config: dict | None = None) -> list[dict]:
    """逐条按确定性规则重新归维度。``old`` 是当前生效的维度（已存的 governance.dimension，没有则是旧五维 primary_category）；
    只有 ``new != old`` 的条目才需要写入。判不准的（``ambiguous``）列出来，留给 scope 步骤的模型判维度。"""
    from preference_governance import classify_dimension

    config = config or load_config()
    plan = []
    for unit in units:
        stored = unit.get("governance") if isinstance(unit.get("governance"), dict) else None
        old = (stored or {}).get("dimension") or unit.get("primary_category")
        result = classify_dimension(unit, config)
        if stored and stored.get("dimension_basis") == "model":
            result = {**result, "dimension": stored["dimension"], "basis": "model", "ambiguous": False}  # 模型判过的不覆盖
        plan.append({"id": unit["id"], "revision": unit["revision"], "legacy": unit.get("primary_category"), "old": old,
                     "new": result["dimension"], "basis": result["basis"], "ambiguous": result["ambiguous"],
                     "has_stored_governance": stored is not None, "changed": result["dimension"] != old})
    return plan


def summarize_classify(plan: list[dict], config: dict | None = None) -> dict:
    from collections import Counter

    config = config or load_config()
    labels = config["dimensions"]["labels"]
    return {"units": len(plan), "to_write": sum(1 for r in plan if r["changed"]), "ambiguous_for_model": sum(1 for r in plan if r["ambiguous"]),
            "by_new_dimension": {labels.get(k, k): v for k, v in Counter(r["new"] for r in plan).items()},
            "changes": [{k: r[k] for k in ("id", "old", "new", "basis")} for r in plan if r["changed"]],
            "dimension_table": [{"key": key, "label": labels[key], "legacy": key in config["dimensions"]["order"][:5]}
                                for key in config["dimensions"]["order"]]}


def apply_classify(repo, units_by_id: dict, plan: list[dict], work: "Workdir", *, batch_size: int, config: dict | None = None,
                   max_batches: int | None = None) -> dict:
    """写入：只对 ``changed`` 的条目写派生修订，只改 ``governance.dimension``/``dimension_basis``（没有 governance 的先按确定性规则补全）；
    不改 primary_category、正文与审计。每批一个日志文件，可 ``--rollback`` 回退。"""
    config = config or load_config()
    state = work.load()
    done = set(state["done"])
    todo = [row for row in plan if row["changed"] and row["id"] not in done]
    applied = []
    for index in range(0, len(todo), batch_size):
        if max_batches is not None and len(applied) >= max_batches:
            break
        batch = todo[index:index + batch_size]
        batch_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-classify-{index // batch_size:03d}"
        records = []
        for row in batch:
            unit = units_by_id[row["id"]]
            payload = {k: v for k, v in unit.items() if not k.startswith("_")}
            gov = dict(payload.get("governance") or derive_governance(unit, config=config))
            gov.update(dimension=row["new"], dimension_basis=row["basis"], needs_model=[n for n in gov.get("needs_model", []) if n != "dimension_ambiguous"])
            payload["governance"] = {k: v for k, v in gov.items() if k not in {"match_terms"}}
            receipt = repo.write_derived_revision(row["id"], row["revision"], payload, reason="f8_dimension_classify")
            records.append({"kind": "revision", "old_dimension": row["old"], "new_dimension": row["new"], **receipt})
            done.add(row["id"])
            work.append_record(batch_id, records[-1])  # 先落一行再继续下一条
            state["done"] = sorted(done)
            work.save(state)
        state["done"] = sorted(done)
        work.save(state)
        applied.append({"batch_id": batch_id, "count": len(records)})
    return {"applied_batches": applied, "remaining": len([r for r in plan if r["changed"] and r["id"] not in done])}


# ---- (c') 重评试跑：分层抽样 + 提示词结构 + 小样本真跑 ------------------------------------------------------

STATE_GUIDANCE = STATE_ROOT / "guidance-v1"
STRATA = ("model_partial", "model_unsupported", "provider_error", "model_supported")
PASS_BAND = (0.15, 0.85)   # 试跑通过率的“合理区间”：低于下限查提示词/通过线，高于上限查是否放得太松


def load_rereview_inputs(run_dir: str | None, review_cache: str | None = None, result_cache: str | None = None) -> tuple[dict, dict]:
    """旧评审结果与候选正文。优先用运行目录；运行目录已被清理时用跨轮缓存
    （``publication-review-cache.json`` 的评审＋``observation-result-cache.json`` 的候选行）。"""
    if run_dir:
        run = Path(run_dir)
        state = json.loads((run / "observation-publication" / "state.json").read_text(encoding="utf-8"))
        dispositions = json.loads((run / "observation-rebuild" / "observation-dispositions.json").read_text(encoding="utf-8"))
        candidates = {r["id"]: r for r in dispositions.get("results", []) if r.get("disposition") == "guidance_candidate"}
        return state.get("reviews") or {}, candidates
    reviews_raw = json.loads(Path(review_cache or STATE_GUIDANCE / "publication-review-cache.json").read_text(encoding="utf-8")).get("entries") or {}
    rows = json.loads(Path(result_cache or STATE_GUIDANCE / "observation-result-cache.json").read_text(encoding="utf-8")).get("entries") or {}
    reviews = {cid: entry["review"] for cid, entry in reviews_raw.items() if cid in rows and entry.get("review")}
    candidates = {cid: rows[cid]["row"] for cid in reviews if rows[cid].get("row", {}).get("disposition") == "guidance_candidate"}
    return {cid: r for cid, r in reviews.items() if cid in candidates}, candidates


def stratified_sample(reviews: dict, n: int, seed: str) -> dict:
    """按旧规则下的结论分层（partial / unsupported / 网关失败 / supported），层间轮流取、层内按 (seed,id) 哈希序。空层跳过并记下。"""
    import preference_review as scored

    strata: dict[str, list[str]] = {name: [] for name in STRATA}
    for cid, review in reviews.items():
        bucket = scored.classify_legacy_review(review)["bucket"]
        strata.setdefault(bucket, []).append(cid)
    for name in strata:
        strata[name].sort(key=lambda cid: sha256(f"{seed}:{cid}".encode()).hexdigest())
    picked, cursor = [], {name: 0 for name in strata}
    while len(picked) < n and any(cursor[name] < len(strata[name]) for name in strata):
        for name in STRATA:
            if len(picked) < n and cursor.get(name, 0) < len(strata.get(name, [])):
                picked.append((name, strata[name][cursor[name]]))
                cursor[name] += 1
    return {"picked": picked, "strata_sizes": {name: len(ids) for name, ids in strata.items()},
            "empty_strata": [name for name in STRATA if not strata.get(name)]}


def build_sample_items(picked: list[tuple[str, str]], candidates: dict, fetch) -> dict:
    """对抽中的候选做确定性预检并组装评审项。``fetch(memory_id) -> (memory, chunk_text)``（本机 API 只读）。"""
    import preference_review as scored

    prechecked, items = [], []
    for stratum, cid in picked:
        candidate = candidates.get(cid) or {"id": cid, "evidence_ids": []}
        locators, sources = [], []
        for memory_id in [str(v) for v in candidate.get("evidence_ids") or []]:
            memory, chunk_text = fetch(memory_id)
            locators.append(scored.source_locator(memory_id, memory, chunk_text))
            if chunk_text:
                sources.append({"memory_id": memory_id, "source_text": chunk_text[:30000]})
        check = scored.precheck(candidate, locators)
        row = {"id": cid, "stratum": stratum, "check": check}
        if check["hard_fail"] or check["assistant_only"]:
            row["verdict"] = scored.verdict(None if check["hard_fail"] else {}, check)
            prechecked.append(row)
            continue
        item = scored.review_item(candidate, locators, sources, with_meta=True)
        row["item"] = item
        items.append(row)
    return {"prechecked": prechecked, "to_model": items}


def prompt_structure(rows: list[dict], batch_size: int = 4) -> dict:
    """将要发给模型的提示词的长度与结构（不含正文）。"""
    import preference_review as scored
    from collections import Counter

    batches, kinds = [], Counter()
    for index in range(0, len(rows), batch_size):
        group = rows[index:index + batch_size]
        clean = [{**row["item"], "evidence": [{k: v for k, v in e.items() if k != "window_kind"} for e in row["item"]["evidence"]]} for row in group]
        prompt = scored.scored_review_prompt(clean)
        for row in group:
            for evidence in row["item"]["evidence"]:
                kinds[evidence["window_kind"]] += 1
        batches.append({"items": len(group), "prompt_chars": len(prompt), "prompt_tokens_est": int(len(prompt) / CHARS_PER_TOKEN),
                        "evidence_per_item": [len(row["item"]["evidence"]) for row in group],
                        "context_chars_per_item": [sum(len(e["context"]) for e in row["item"]["evidence"]) for row in group]})
    prompt_tokens = sum(b["prompt_tokens_est"] for b in batches)
    output_tokens = OUTPUT_TOKENS_PER_ITEM * len(rows)
    return {"batches": batches, "window_kinds": dict(kinds), "prompt_tokens": prompt_tokens, "output_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens}


def judge_sample(rows: list[dict], cfg: dict, *, batch_size: int = 4, call=None) -> list[dict]:
    """小样本真跑：评审提示词发给模型（后台优先级、受预算护栏），按新规则合成结论。``BudgetPaused`` 原样抛出。"""
    import preference_review as scored

    out = []
    for index in range(0, len(rows), batch_size):
        group = rows[index:index + batch_size]
        clean = [{**row["item"], "evidence": [{k: v for k, v in e.items() if k != "window_kind"} for e in row["item"]["evidence"]]} for row in group]
        results = {r["id"]: r for r in run_model(scored.scored_review_prompt(clean), {i["candidate"]["id"] for i in clean}, cfg, call=call)}
        for row in group:
            out.append({**row, "verdict": scored.verdict(results[row["id"]], row["check"])})
    return out


def sample_report(rows: list[dict], seed: str, n: int) -> dict:
    """试跑结果汇总：通过率（总与分层）、三项分均值、缺什么的归类。只含 id 与分数，不含偏好原文。"""
    from collections import Counter

    verdicts = [{"id": r["id"], "stratum": r["stratum"], "model_reviewed": r["verdict"].get("model_reviewed", False),
                 "status": r["verdict"]["status"], "score": r["verdict"]["score"], "scores": r["verdict"].get("scores") or {},
                 "missing": r["verdict"].get("missing") or [], "reasons": r["verdict"].get("reasons") or [],
                 "window_kinds": sorted({e["window_kind"] for e in (r.get("item") or {}).get("evidence", [])})} for r in rows]
    judged = [v for v in verdicts if v["model_reviewed"]]
    by_stratum = {}
    for v in verdicts:
        slot = by_stratum.setdefault(v["stratum"], {"n": 0, "passed": 0})
        slot["n"] += 1
        slot["passed"] += v["status"] == "passed"
    means = {k: round(sum(v["scores"].get(k, 0) for v in judged) / len(judged), 3) for k in ("user_authored", "generalizable", "clear_with_conditions")} if judged else {}
    rate = sum(v["status"] == "passed" for v in verdicts) / len(verdicts) if verdicts else None
    low, high = PASS_BAND
    band = "unknown" if rate is None else ("too_low" if rate < low else "too_high" if rate > high else "reasonable")
    return {"seed": seed, "n": n, "sampled": len(verdicts), "model_judged": len(judged), "passed": sum(v["status"] == "passed" for v in verdicts),
            "pass_rate": None if rate is None else round(rate, 3), "reasonable_band": list(PASS_BAND), "band": band,
            "by_stratum": by_stratum, "mean_scores": means,
            "missing_kinds": dict(Counter(m[:30] for v in verdicts for m in v["missing"]).most_common(8)),
            "verdicts": verdicts}


# ---- 断点、批日志、写入与回退 ---------------------------------------------------------------------

class Workdir:
    def __init__(self, root: str | Path, step: str):
        self.root = Path(root)
        self.step = step
        self.checkpoint = self.root / f"{step}-checkpoint.json"
        self.batches = self.root / "batches"

    def load(self) -> dict:
        try:
            return json.loads(self.checkpoint.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"step": self.step, "done": [], "model_results": {}}

    def save(self, state: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.checkpoint.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.checkpoint)

    def append_record(self, batch_id: str, record: dict) -> Path:
        """批日志每写一条就追加一行并落盘：批内中途失败或进程被杀时，已生效的写入仍有回退清单。"""
        self.batches.mkdir(parents=True, exist_ok=True)
        path = self.batches / f"{batch_id}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return path

    def log_batch(self, batch_id: str, records: list[dict]) -> Path:
        self.batches.mkdir(parents=True, exist_ok=True)
        path = self.batches / f"{batch_id}.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        return path


def apply_scope(repo, units_by_id: dict, plan: list[dict], work: Workdir, *, batch_size: int, max_batches: int | None = None) -> dict:
    state = work.load()
    done = set(state["done"])
    todo = [row for row in plan if row["id"] not in done and not row["needs_model"]]
    applied = []
    for index in range(0, len(todo), batch_size):
        if max_batches is not None and len(applied) >= max_batches:
            break
        batch = todo[index:index + batch_size]
        batch_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-scope-{index // batch_size:03d}"
        records = []
        for row in batch:
            unit = units_by_id[row["id"]]
            payload = {key: value for key, value in unit.items() if not key.startswith("_")}
            payload["governance"] = {k: v for k, v in row["governance"].items() if k not in {"needs_model", "match_terms"}}
            receipt = repo.write_derived_revision(row["id"], row["revision"], payload, reason="m3_scope_backfill")
            records.append({"kind": "revision", **receipt})
            done.add(row["id"])
            work.append_record(batch_id, records[-1])  # 先落一行再继续下一条
            state["done"] = sorted(done)
            work.save(state)
        state["done"] = sorted(done)
        work.save(state)
        applied.append({"batch_id": batch_id, "count": len(records)})
    return {"applied_batches": applied, "remaining": len([r for r in plan if r["id"] not in done])}


def apply_adjudication(repo, plan: list[dict], work: Workdir, *, batch_size: int) -> dict:
    """裁决写入：只改审计（approved / needs_review 保持并写原因 / superseded 指向合并目标），不改正文。"""
    state = work.load()
    done = set(state["done"])
    audits = {(a["unit_id"], a["revision"]): a for a in repo.unit_audits()}
    todo = [row for row in plan if row["id"] not in done and row.get("decision")]
    applied = []
    for index in range(0, len(todo), batch_size):
        batch = todo[index:index + batch_size]
        batch_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"-adjudicate-{index // batch_size:03d}"
        records = []
        for row in batch:
            previous = audits.get((row["id"], row["revision"]))
            if row["decision"] == "merge":
                repo.mark_unit_superseded(row["id"], row["revision"], superseded_by=row["merge_into"],
                                          reason="semantic_duplicate_of_" + row["merge_into"], authority="m3_backfill")
            elif row["decision"] == "pass":
                repo.set_unit_audit(row["id"], row["revision"], {**((previous or {}).get("audit") or {}), "state": "approved",
                                                                 "reason": "m3_adjudicated_pass:" + str(row.get("reason") or "")[:200]})
            else:  # fail：保留待复核状态但写明原因（不静默放行，也不删）
                repo.set_unit_audit(row["id"], row["revision"], {**((previous or {}).get("audit") or {}), "state": "restricted",
                                                                 "reason": "m3_adjudicated_fail:" + str(row.get("reason") or "")[:200]})
            records.append({"kind": "audit", "unit_id": row["id"], "revision": row["revision"], "decision": row["decision"],
                            "previous_audit": (previous or {}).get("audit")})
            done.add(row["id"])
            work.append_record(batch_id, records[-1])  # 先落一行再继续下一条
            state["done"] = sorted(done)
            work.save(state)
        state["done"] = sorted(done)
        work.save(state)
        applied.append({"batch_id": batch_id, "count": len(records)})
    return {"applied_batches": applied}


def rollback(repo, work: Workdir, batch_id: str) -> dict:
    path = work.batches / f"{batch_id}.jsonl"
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    restored = []
    for record in reversed(records):
        if record["kind"] == "revision":
            restored.append(repo.restore_revision(record["unit_id"], from_revision=record["revision"],
                                                  to_revision=record["previous_revision"]))
        else:
            audit = record.get("previous_audit") or {"state": "needs_review", "reason": "m3_rollback_without_prior_audit"}
            repo.set_unit_audit(record["unit_id"], record["revision"], audit)
            restored.append({"unit_id": record["unit_id"], "audit": audit.get("state")})
    state = work.load()
    state["done"] = sorted(set(state["done"]) - {r["unit_id"] for r in records})
    work.save(state)
    path.rename(path.with_suffix(".rolled-back.jsonl"))
    return {"batch_id": batch_id, "restored": len(restored)}


# ---- 统计 ----------------------------------------------------------------------------------------

def summarize_scope(plan: list[dict]) -> dict:
    from collections import Counter

    kinds, dims, tiers, domains, media, needs = Counter(), Counter(), Counter(), Counter(), Counter(), Counter()
    for row in plan:
        gov = row["governance"]
        kinds[gov["kind"]] += 1; dims[gov["dimension"]] += 1; tiers[gov["tier"]] += 1
        for d in gov["scope"]["domains"]:
            domains[d] += 1
        for m in gov["scope"]["media"]:
            media[m] += 1
        for reason in row["needs_model"]:
            needs[reason] += 1
    model = sum(1 for row in plan if row["needs_model"])
    return {"units": len(plan), "deterministic_complete": len(plan) - model, "needs_model": model,
            "needs_model_reasons": dict(needs), "kind": dict(kinds), "dimension": dict(dims), "tier": dict(tiers),
            "domains": dict(domains.most_common()), "media": dict(media.most_common()),
            "no_domain": sum(1 for row in plan if not row["governance"]["scope"]["domains"]),
            "with_project": sum(1 for row in plan if row["governance"]["scope"]["project_ids"]),
            "with_time": sum(1 for row in plan if row["governance"]["last_confirmed_at"])}


def sample(plan: list[dict], n: int = 30) -> list[dict]:
    rows = sorted(plan, key=lambda row: sha256(row["id"].encode()).hexdigest())[:n]
    return [{"id": row["id"], "kind": row["governance"]["kind"], "dimension": row["governance"]["dimension"],
             "tier": row["governance"]["tier"], "domains": row["governance"]["scope"]["domains"],
             "media": row["governance"]["scope"]["media"], "projects": len(row["governance"]["scope"]["project_ids"]),
             "needs_model": row["needs_model"]} for row in rows]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="存量偏好清理（默认 dry-run）")
    parser.add_argument("--config", required=True, help="guidance-v1.json（取 db 路径与 bank_id）")
    parser.add_argument("--step", choices=("scope", "adjudicate", "rereview", "classify", "promote"), default="scope")
    parser.add_argument("--apply", action="store_true", help="写入（分批、带断点与批日志）")
    parser.add_argument("--with-model", action="store_true", help="对需要模型的条目发起后台模型调用（--apply 时才真正发出）")
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--max-batches", type=int)
    parser.add_argument("--workdir", default=str(DEFAULT_WORKDIR))
    parser.add_argument("--rollback", metavar="BATCH_ID")
    parser.add_argument("--no-sources", action="store_true", help="不读来源记忆（不推项目与宿主）")
    parser.add_argument("--run-dir", help="rereview：旧发布评审所在的运行目录（缺省时用跨轮缓存 publication-review-cache.json）")
    parser.add_argument("--sample", type=int, metavar="N", help="rereview：分层抽 N 条在新规则下试跑（默认不发模型；加 --with-model 才发）")
    parser.add_argument("--seed", default="1", help="rereview 抽样种子")
    parser.add_argument("--dry-run-prompts", action="store_true", help="rereview 抽样：只输出将发给模型的提示词长度与结构，不发送")
    parser.add_argument("--report", help="把完整 dry-run 结果写到这个文件（请写到状态目录之外）")
    args = parser.parse_args(argv)
    cfg_path = Path(args.config)
    config_json = json.loads(cfg_path.read_text(encoding="utf-8"))
    db_path = Path(config_json.get("registry") or cfg_path.with_name("guidance.sqlite3"))
    bank_id = None if args.no_sources else config_json.get("bank_id")
    governance = load_config()
    work = Workdir(args.workdir, args.step)

    if args.rollback:
        from mcp_runtime import load_repository
        print(json.dumps(rollback(load_repository(str(cfg_path)), work, args.rollback), ensure_ascii=False))
        return 0

    if args.step == "rereview" and args.sample:
        import replay_review_precheck as replay
        reviews, candidates = load_rereview_inputs(args.run_dir)
        picked = stratified_sample(reviews, args.sample, args.seed)
        built = build_sample_items(picked["picked"], candidates, replay.make_fetcher(config_json["bank_id"]))
        structure = prompt_structure(built["to_model"])
        out = {"step": "rereview-sample", "seed": args.seed, "requested": args.sample, "sampled": len(picked["picked"]),
               "strata_sizes": picked["strata_sizes"], "empty_strata": picked["empty_strata"],
               "decided_without_model": len(built["prechecked"]), "to_model": len(built["to_model"]),
               "prompt_structure": structure, "will_send": bool(args.with_model and not args.dry_run_prompts)}
        if out["will_send"]:
            from llm_budget_guard import BudgetPaused
            from observation_rebuild import load_env
            try:
                judged = judge_sample(built["to_model"], load_env())
            except BudgetPaused:
                print(json.dumps({**out, "status": "paused_budget"}, ensure_ascii=False, indent=1))
                return EX_TEMPFAIL
            out["report"] = sample_report(built["prechecked"] + judged, args.seed, args.sample)
        print(json.dumps({k: v for k, v in out.items() if k != "report"} | ({"report": {k: v for k, v in out["report"].items() if k != "verdicts"}} if "report" in out else {}),
                         ensure_ascii=False, indent=1))
        if args.report:
            Path(args.report).write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        return 0

    if args.step == "rereview":
        import replay_review_precheck as replay
        reviews, candidates = load_rereview_inputs(args.run_dir)
        result = replay.replay(reviews, candidates, replay.make_fetcher(config_json["bank_id"]))
        to_model = [row for row in result["rows"] if row["decision"].startswith("model_review")]
        import preference_review as scored
        # 估算：每项给评审的是定位信息与原文片段（每条来源 ≤ 1200 字）
        approx_items = [{"candidate": candidates.get(row["id"], {}), "evidence": [{"context": "字" * 1200}] * max(1, row["located"])}
                        for row in to_model]
        summary = {key: value for key, value in result.items() if key != "rows"}
        summary["model_estimate"] = estimate_tokens(scored.scored_review_prompt, approx_items, 4)
        summary["how_to_run"] = "EP_PREF_REVIEW_MODE_SCORED=1 后由 guidance worker 的发布评审步骤执行（缓存签名变化会重评）"
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        if args.report:
            Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        return 0

    units = read_units(db_path, immutable=not args.apply)
    units_by_id = {u["id"]: u for u in units}
    if args.step == "scope":
        contexts = {u["id"]: (source_context(u, bank_id) if bank_id else {"projects": [], "hosts": []}) for u in units}
        plan = plan_scope(units, contexts, governance)
        items = scope_items(units_by_id, plan)
        out = {"step": "scope", "dry_run": not args.apply, "wal_pending": wal_pending(db_path), "summary": summarize_scope(plan),
               "model_estimate": estimate_tokens(lambda batch: scope_prompt(batch, governance), items, args.batch_size),
               "sample": sample(plan)}
    elif args.step == "classify":
        plan = plan_classify(units, governance)
        items = []
        out = {"step": "classify", "dry_run": not args.apply, "wal_pending": wal_pending(db_path), "summary": summarize_classify(plan, governance)}
    elif args.step == "promote":
        import preference_promotion as promotion
        plan = promotion.plan_promotions(units, extra_signals=promotion.outcome_extra_signals(units, governance), config=governance)
        items = []
        out = {"step": "promote", "dry_run": not args.apply,
               "summary": {"situational_candidates": len(plan), "promotable": sum(1 for r in plan if r["promote"])},
               "promotable": [{k: r[k] for k in ("id", "score", "groups", "hosts", "from_basis")} for r in plan if r["promote"]]}
    else:
        plan = plan_adjudication(units)
        items = adjudication_items(units_by_id, plan)
        out = {"step": "adjudicate", "dry_run": not args.apply,
               "summary": {"needs_review_units": len(plan),
                           "needs_review_audit_rows_total": len(plan) + sum(r["closes_history_rows"] for r in plan),
                           "deterministic_merge": sum(1 for r in plan if r["by"] == "deterministic"),
                           "needs_model": sum(1 for r in plan if r["by"] == "model")},
               "model_estimate": estimate_tokens(adjudication_prompt, items, args.batch_size),
               "sample": [{k: r.get(k) for k in ("id", "decision", "merge_into", "similarity", "by")} for r in plan[:30]]}

    if args.apply:
        from mcp_runtime import load_repository
        from llm_budget_guard import BudgetPaused
        from observation_rebuild import load_env

        repo = load_repository(str(cfg_path))
        repo.set_owner(config_json["owner_token"])
        state = work.load()
        if args.with_model and items:
            cfg = load_env()
            builder = (lambda batch: scope_prompt(batch, governance)) if args.step == "scope" else adjudication_prompt
            try:
                for index in range(0, len(items), args.batch_size):
                    batch = [i for i in items[index:index + args.batch_size] if i["id"] not in state["model_results"]]
                    if not batch:
                        continue
                    for row in run_model(builder(batch), {i["id"] for i in batch}, cfg):
                        state["model_results"][row["id"]] = row
                    work.save(state)
            except BudgetPaused:
                work.save(state)
                print(json.dumps({"status": "paused_budget", "model_results": len(state["model_results"])}, ensure_ascii=False))
                return EX_TEMPFAIL
        results = state["model_results"]
        if args.step == "promote":
            import preference_promotion as promotion
            out["applied"] = promotion.apply_promotions(repo, units_by_id, plan, work, batch_size=args.batch_size)
        elif args.step == "classify":
            out["applied"] = apply_classify(repo, units_by_id, plan, work, batch_size=args.batch_size, config=governance,
                                            max_batches=args.max_batches)
        elif args.step == "scope":
            plan = [apply_scope_model(row, results[row["id"]], governance) if row["id"] in results else row for row in plan]
            out["applied"] = apply_scope(repo, units_by_id, plan, work, batch_size=args.batch_size, max_batches=args.max_batches)
        else:
            for row in plan:
                result = results.get(row["id"])
                if row["by"] == "model" and result and result.get("decision") in {"pass", "fail", "merge"}:
                    row.update(decision=result["decision"], reason=result.get("reason"),
                               merge_into=result.get("merge_into") if result.get("merge_into") in units_by_id else None)
                    if row["decision"] == "merge" and not row["merge_into"]:
                        row["decision"] = None
            out["applied"] = apply_adjudication(repo, plan, work, batch_size=args.batch_size)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if args.report:
        Path(args.report).write_text(json.dumps({**out, "plan": plan}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
