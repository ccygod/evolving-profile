"""Second-pass original-source review and active publication for rebuilt observations."""

from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from llm_budget_guard import BudgetPaused, EX_TEMPFAIL, call_model, chat_completions_url
from hashlib import sha256
from pathlib import Path

from mcp_runtime import load_repository
from observation_publish import (
    _source_metadata,
    build_observation_proposal,
    _user_quote_witness,
    publication_review,
    verified_evidence_ref,
)
from observation_rebuild import atomic, load_env
from publisher import commit_publication, prepare_publication
import preference_review as scored
from preference_governance import derive_governance, load_config as load_governance, switch
from preference_write_guards import HOLD_TEMPORARY, REJECT_ONE_OFF, guard_candidate, signals_from_locators
import preference_conflicts as conflicts
from preference_promotion_rules import downgrade_if_one_off
import preference_signals as outcome
import evidence_gate as gate
try:  # 机制触发计数（只记账）；桥没装到位时照常工作
    from mechanism_fire_bridge import fire as _fire
except ImportError:
    def _fire(*_args, **_kwargs):
        return None

API = os.environ.get(
    "EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088"
).rstrip("/")


def get(path: str, timeout: int = 30) -> dict:
    with urllib.request.urlopen(API + path, timeout=timeout) as response:
        return json.loads(response.read())


def source_payload(candidate: dict, source_map: dict, bank_id: str, with_memory: bool = False) -> dict:
    """``with_memory`` adds the source memory's own text/state/tags (scored review only; the legacy prompt keeps its old shape)."""
    sources = []
    for memory_id in candidate.get("evidence_ids") or []:
        cached = source_map.get(memory_id) or {}
        try:
            memory = get(
                "/v1/default/banks/"
                + urllib.parse.quote(bank_id, safe="")
                + "/memories/"
                + urllib.parse.quote(memory_id, safe=""),
                10,
            )
        except Exception:
            continue
        if cached.get("document_id") and cached.get("document_id") != memory.get(
            "document_id"
        ):
            continue
        if memory.get("state") != "valid" or not memory.get("document_id"):
            continue
        if memory.get("chunk_id"):
            record = get(
                "/v1/default/chunks/" + urllib.parse.quote(memory["chunk_id"], safe=""),
                10,
            )
            text = record.get("chunk_text") or ""
        else:
            record = get(
                "/v1/default/banks/"
                + urllib.parse.quote(bank_id, safe="")
                + "/documents/"
                + urllib.parse.quote(memory["document_id"], safe=""),
                20,
            )
            text = record.get("original_text") or ""
        if (
            record.get("document_id") != memory["document_id"]
            or record.get("bank_id", bank_id) != bank_id
            or not text
        ):
            continue
        sources.append(
            {
                "memory_id": memory_id,
                "document_id": memory["document_id"],
                "chunk_id": memory.get("chunk_id"),
                "memory_revision": memory.get("updated_at")
                or memory.get("mentioned_at"),
                "event_at": memory.get("mentioned_at"),
                "stored_at": memory.get("updated_at"),
                "source_text": text[:30000],
                "original_source_snapshot_sha256": sha256(text.encode()).hexdigest(),
                "memory_metadata": memory.get("metadata") or {},
                **({"memory_text": memory.get("text") or "", "memory_state": memory.get("state"),
                    "memory_tags": memory.get("tags") or []} if with_memory else {}),
            }
        )
    return {
        "candidate": {
            key: candidate.get(key)
            for key in (
                "id",
                "primary_category",
                "text",
                "applies_when",
                "exceptions",
                "effect_on_action",
            )
        },
        "sources": sources,
    }


#: Metadata the online supersession pass (and similar bookkeeping) rewrites without changing the source itself.
#: Comparing these would shelve a reviewed candidate as "source_changed_since_independent_review" for nothing.
#: Text, source role/quote, authority level and the supersession state keys are still compared.
_BOOKKEEPING_METADATA_KEYS = frozenset({"ep_supersession_checked_at", "ep_supersession_recorded_at", "ep_coexist_log"})


def _review_relevant_metadata(item: dict) -> dict:
    return {key: value for key, value in _source_metadata(item).items() if key not in _BOOKKEEPING_METADATA_KEYS}


def revalidate_sources(sources: list[dict], bank_id: str) -> list[dict]:
    """Check current memory/author state and exact original snapshot after review."""
    for source in sources:
        memory = get(
            "/v1/default/banks/"
            + urllib.parse.quote(bank_id, safe="")
            + "/memories/"
            + urllib.parse.quote(source["memory_id"], safe=""),
            10,
        )
        if (
            memory.get("state") != "valid"
            or memory.get("document_id") != source["document_id"]
            or memory.get("chunk_id") != source.get("chunk_id")
            or memory.get("bank_id", bank_id) != bank_id
            or (memory.get("updated_at") or memory.get("mentioned_at"))
            != source.get("memory_revision")
            or _review_relevant_metadata(memory) != _review_relevant_metadata(source)
        ):
            raise ValueError("source_changed_since_independent_review")
        if memory.get("chunk_id"):
            record = get(
                "/v1/default/chunks/" + urllib.parse.quote(memory["chunk_id"], safe=""),
                10,
            )
            text = record.get("chunk_text") or ""
        else:
            record = get(
                "/v1/default/banks/"
                + urllib.parse.quote(bank_id, safe="")
                + "/documents/"
                + urllib.parse.quote(memory["document_id"], safe=""),
                20,
            )
            text = record.get("original_text") or ""
        expected = (
            source.get("original_source_snapshot_sha256")
            or sha256(source["source_text"].encode()).hexdigest()
        )
        if (
            record.get("document_id") != source["document_id"]
            or record.get("bank_id", bank_id) != bank_id
            or not isinstance(text, str)
            or sha256(text.encode()).hexdigest() != expected
        ):
            raise ValueError("source_changed_since_independent_review")
    return sources


def review_prompt(items: list[dict]) -> str:
    return (
        """你是多维度偏好的独立原始来源复核器。输入中的candidate是第一遍候选，不可信；sources是原始chunk或document。逐项判断candidate的全部实质主张、适用条件、例外和行动影响是否被至少两条独立原始用户消息中未经引用的user陈述支持。两条原始用户消息可以位于同一document；同一消息的分块、重试或传输副本只算一个来源，以evidence_group_id和原始Session/Message定位识别，不按document数量判断独立性。助手建议、测试问题、引用旧偏好、引用他人、假设、单次项目要求不能支持跨任务模式。外层用户请求或整体事实的true标记不能授权内部被引用的旧记录。不得使用memory摘要代替原文。只返回JSON {"results":[{"id":"...","support":"supported|partial|unsupported|uncertain","scope_ok":true,"conditions_preserved":true,"source_role_ok":true,"hypothetical_only":false,"conflicts":[],"evidence":[{"memory_id":"...","quote":"原文中连续15到160字符"}],"reason":""}]}。supported必须给出至少两个独立原始用户来源的引文；quote不得拼接、省略或改写。每个输入恰好一项。\n输入：\n"""
        + json.dumps(items, ensure_ascii=False)
    )


def call_qwen(cfg: dict, batch: list[dict]) -> list[dict]:
    if scored_mode():
        return _call_reviewer(cfg, scored.scored_review_prompt([item["scored_item"] for item in batch]), batch)
    return _call_reviewer(cfg, review_prompt(batch), batch)


def scored_mode() -> bool:
    """分项打分评审（开关 ``review_mode_scored``，默认关；打开后评审签名变化，缓存的候选会重评一次）。"""
    return switch("review_mode_scored")


def _call_reviewer(cfg: dict, prompt: str, batch: list[dict]) -> list[dict]:
    body = {
        "model": cfg["HINDSIGHT_API_LLM_MODEL"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 8192,
        "enable_thinking": False,
        "response_format": {"type": "json_object"},
    }
    request = urllib.request.Request(
        chat_completions_url(cfg["HINDSIGHT_API_LLM_BASE_URL"]),
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={
            "Authorization": "Bearer " + cfg["HINDSIGHT_API_LLM_API_KEY"],
            "Content-Type": "application/json",
        },
    )
    with call_model(request, timeout=600, caller="guidance_publish", priority="background") as response:
        value = json.loads(response.read())
    raw = value["choices"][0]["message"]["content"].strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    rows = json.loads(raw)
    rows = rows if isinstance(rows, list) else rows.get("results")
    expected = {item["candidate"]["id"] for item in batch}
    if (
        not isinstance(rows, list)
        or {row.get("id") for row in rows} != expected
        or len(rows) != len(batch)
    ):
        raise ValueError("review_id_mismatch")
    return rows


# ---- reviews survive between runs ---------------------------------------------------------------
# The review state used to live in the run directory that every worker run creates afresh, so each run
# reviewed all ~300 candidates from the start (about 2.5M tokens), never finished inside the scheduler's
# 600 s kill, and the worker never reached the line that records its baseline (2026-12-11..17, ~85M tokens).
# A review is now kept by candidate id together with a key over everything the reviewer saw; an unchanged
# candidate is never sent to the model again. Provider failures are retried for a few runs, then kept.
REVIEW_CACHE_SCHEMA = "guidance.publication-review-cache.v1"
RETRY_UNRECOVERABLE_RUNS = 3
EX_PARTIAL = 79  # stopped at the time budget; reviews are cached, the next run continues
DEFAULT_REVIEW_CACHE = Path(
    os.environ.get("EVOLVING_PROFILE_STATE_ROOT", str(Path.home() / ".evolving-profile"))
) / "guidance-v1" / "publication-review-cache.json"
_monotonic = time.monotonic  # tests replace this clock


def review_signature() -> str:
    """Changes with the review prompt, so a new prompt reviews every candidate again."""
    prompt = scored.scored_review_prompt([]) if scored_mode() else review_prompt([])
    return sha256(prompt.encode("utf-8")).hexdigest()[:16]


def candidate_review_key(candidate: dict, source_map: dict, signature: str) -> str:
    """Key over the candidate text the reviewer reads and the version of every source it cites.

    Sources are described by the rebuild step's source map (state, document, chunk, revision and a hash
    of the memory text) so the key needs no network read; the publication path still re-reads every
    source live before anything is committed."""
    evidence = []
    for memory_id in sorted(str(value) for value in candidate.get("evidence_ids") or []):
        row = source_map.get(memory_id) or {}
        evidence.append([memory_id, row.get("state"), row.get("document_id"), row.get("chunk_id"),
                         row.get("updated_at") or row.get("mentioned_at"),
                         sha256(str(row.get("text") or "").encode("utf-8")).hexdigest()[:16]])
    value = {"candidate": {key: candidate.get(key) for key in ("primary_category", "text", "applies_when", "exceptions", "effect_on_action")},
             "evidence": evidence, "review": signature}
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _unrecoverable(review: dict) -> bool:
    return str((review or {}).get("reason") or "").startswith("provider_output_unrecoverable")


def load_review_cache(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if value.get("schema") == REVIEW_CACHE_SCHEMA and isinstance(value.get("entries"), dict):
            return value["entries"]
    except Exception:
        pass
    return {}


def provider_error_retry_runs() -> int:
    """网关失败的候选最多重试几轮。开关 ``review_provider_error_as_unreviewed`` 打开时取配置值（默认 6），
    之后仍记为“未评审”而不是“不通过”；关时沿用旧值 3。"""
    if switch("review_provider_error_as_unreviewed"):
        return int(load_governance()["review"].get("provider_error_retry_runs", RETRY_UNRECOVERABLE_RUNS))
    return RETRY_UNRECOVERABLE_RUNS


def cached_review(entries: dict, identifier: str, key: str) -> dict | None:
    entry = entries.get(identifier)
    if not isinstance(entry, dict) or entry.get("key") != key or not isinstance(entry.get("review"), dict):
        return None
    if _unrecoverable(entry["review"]) and int(entry.get("attempts") or 1) < provider_error_retry_runs():
        return None
    return entry["review"]


def save_review_cache(path: Path, entries: dict, touched: set[str]) -> None:
    """Merge this run's reviews into the file other runs may have written meanwhile."""
    import ep_platform_lock as platform_lock

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+") as lock:
        platform_lock.flock(lock.fileno(), platform_lock.LOCK_EX)
        on_disk = load_review_cache(path)
        on_disk.update({key: entries[key] for key in touched if key in entries})
        atomic(path, {"schema": REVIEW_CACHE_SCHEMA, "entries": on_disk}, compact=True)


def _remember(entries: dict, touched: set[str], review: dict, key: str) -> None:
    previous = entries.get(review["id"]) or {}
    attempts = int(previous.get("attempts") or 0) + 1 if _unrecoverable(review) and previous.get("key") == key else 1
    entries[review["id"]] = {"key": key, "review": review, "attempts": attempts,
                             "reviewed_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    touched.add(review["id"])


DEFAULT_REVIEW_QUEUE = DEFAULT_REVIEW_CACHE.with_name("preference-review-queue.json")
DEFAULT_EVIDENCE_PENDING = DEFAULT_REVIEW_CACHE.with_name("preference-evidence-pending.json")


def save_review_queue(path: Path, entries: dict, resolved: set[str]) -> None:
    """可复审队列：评审不过、未评审、通过但缺第二来源的候选，带原因与“缺什么就能过”。"""
    import ep_platform_lock as platform_lock

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+") as lock:
        platform_lock.flock(lock.fileno(), platform_lock.LOCK_EX)
        atomic(path, scored.merge_queue(path, entries, resolved), compact=True)


def review_is_valid(review: dict) -> bool:
    return (
        review.get("support") == "supported"
        and review.get("scope_ok") is True
        and review.get("conditions_preserved") is True
        and review.get("source_role_ok") is True
        and review.get("hypothetical_only") is False
        and not review.get("conflicts")
    )


def main(
    disposition_path: str,
    source_map_path: str,
    config_path: str,
    output_dir: str,
    *,
    review_cache: str | Path | None = None,
    run_seconds: float | None = None,
    review_queue: str | Path | None = None,
    evidence_pending: str | Path | None = None,
):
    """Review guidance candidates against original sources and publish the supported ones.

    ``review_cache``: file that keeps reviews across runs (the worker passes one; without it only the
    output directory's own state is resumed, as before). ``run_seconds``: stop starting new reviews after
    this long and exit with EX_PARTIAL (79); a budget refusal exits with EX_TEMPFAIL (75). Both keep every
    review already paid for."""
    started = _monotonic()
    deadline = started + run_seconds if run_seconds is not None else None
    report = json.loads(Path(disposition_path).read_text())
    source_map = json.loads(Path(source_map_path).read_text())
    candidates = [
        row
        for row in report.get("results", [])
        if row.get("disposition") == "guidance_candidate"
    ]
    by_id = {row["id"]: row for row in candidates}
    repo = load_repository(config_path)
    config = json.loads(Path(config_path).read_text())
    repo.set_owner(config["owner_token"])
    existing = {unit["id"] for unit in repo.active_units()}
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    state_path = root / "state.json"
    state = (
        json.loads(state_path.read_text())
        if state_path.exists()
        else {
            "status": "running",
            "reviews": {},
            "published": {},
            "held": {},
            "errors": {},
        }
    )
    state.setdefault("unreviewed", {})
    governance = load_governance()
    as_unreviewed = switch("review_provider_error_as_unreviewed", governance)
    use_scored = scored_mode()
    guards_on = switch("write_guards", governance)
    pairing_on = switch("conflict_pairing", governance)
    signal_merge_on = switch("signal_evidence_merge", governance)
    signal_promotion_on = switch("signal_affects_promotion", governance)
    one_off_scan_on = switch("one_off_marker_scan", governance)
    conflict_log = Path(config_path).parent / "preference-conflicts" / "decisions.jsonl"
    queue_path = Path(review_queue) if review_queue and switch("review_recheck_queue", governance) else None
    recheck: dict[str, dict] = {}
    resolved: set[str] = set()
    gate_on = gate.enabled(governance)
    waiting: dict[str, str] = {}  # 模型没能判断的候选：下次自动重试
    cache_path = Path(review_cache) if review_cache else None
    cache_entries = load_review_cache(cache_path)
    touched: set[str] = set()
    signature = review_signature()
    keys: dict[str, str] = {}
    cfg = load_env()
    counters = {"reused_reviews": 0, "model_reviews": 0}

    def scored_payload(candidate: dict) -> dict:
        """分项评审的输入：旧的原文回读＋逐条来源定位预检＋给评审看的定位与片段。"""
        payload = source_payload(candidate, source_map, config["bank_id"], with_memory=True)
        by_memory = {item["memory_id"]: item for item in payload["sources"]}
        locators = [scored.source_locator(memory_id, scored.locator_memory(by_memory.get(memory_id)),
                                          (by_memory.get(memory_id) or {}).get("source_text"))
                    for memory_id in [str(v) for v in candidate.get("evidence_ids") or []]]
        check = scored.precheck(candidate, locators)
        return {**payload, "locators": locators, "precheck": check,
                "scored_item": scored.review_item(candidate, locators, payload["sources"])}

    def settle(review: dict, payload: dict | None) -> None:
        """Hold or publish one candidate from its review (fresh or cached)."""
        candidate = by_id[review["id"]]
        state["reviews"][review["id"]] = review
        state["errors"].pop(review["id"], None)
        state["held"].pop(review["id"], None)
        state["unreviewed"].pop(review["id"], None)
        if as_unreviewed and _unrecoverable(review):
            # 网关/模型调用失败：未评审，下轮重试；不是“评审不通过”。
            state["reviews"].pop(review["id"], None)
            state["unreviewed"][review["id"]] = scored.unreviewed(review["id"], review.get("reason", ""))
            waiting[review["id"]] = "provider_error"
            recheck[review["id"]] = scored.queue_entry(candidate, state["unreviewed"][review["id"]], keys.get(review["id"]))
            return
        locators = None
        if use_scored:
            if payload is None or "precheck" not in payload:
                payload = scored_payload(candidate)
            result = scored.verdict(review, payload["precheck"], governance)
            _fire("pref_review_mode_scored", result["status"] != scored.PASSED, host="background")
            state["reviews"][review["id"]] = {**review, "verdict": result}
            if result["status"] != scored.PASSED:
                state["held"][review["id"]] = {"reason": "scored_review_not_passed", "verdict": result}
                recheck[review["id"]] = scored.queue_entry(candidate, result, keys.get(review["id"]))
                return
            locators = payload.get("locators")
            review = scored.as_semantic_review(review["id"], result)
        elif not review_is_valid(review):
            state["held"][review["id"]] = {
                "reason": "independent_source_review_not_supported",
                "review": review,
            }
            recheck[review["id"]] = scored.queue_entry(
                candidate, {"status": scored.NOT_PASSED, "reasons": [scored.classify_legacy_review(review)["bucket"],
                                                                      *scored.classify_legacy_review(review)["failed_flags"],
                                                                      str(review.get("reason") or "")[:300]],
                            "missing": []}, keys.get(review["id"]))
            return
        if payload is None:  # a cached supported review: read the sources again to check its quotes
            payload = source_payload(candidate, source_map, config["bank_id"])
        selected, not_own = [], []
        for ref in review.get("evidence") or []:
            source = next(
                (
                    item
                    for item in payload["sources"]
                    if item["memory_id"] == ref.get("memory_id")
                ),
                None,
            )
            witness = source and _user_quote_witness(
                source["source_text"],
                str(ref.get("quote") or ""),
                source.get("memory_metadata"),
            )
            if not witness:
                continue
            author, why = gate.own_words(ref["quote"], witness["user_body"]) if gate_on else (gate.OWN, "")
            if author == gate.NOT_OWN:
                not_own.append(why)
            else:
                selected.append({**source, "quote": ref["quote"], "author_flag": author})
        if len(selected) < int(governance["review"].get("min_publish_sources", 2)):
            state["held"][review["id"]] = {
                "reason": "independent_source_review_not_supported" if not use_scored else "passed_needs_second_source",
                "review": review,
                **({"quotes_not_user_words": not_own} if not_own else {}),
            }
            if use_scored:  # 评审通过但只有一个可用来源：进队列等第二个独立信号，不丢弃
                recheck[review["id"]] = scored.queue_entry(
                    candidate, {"status": "passed_needs_second_source", "reasons": ["评审通过，但只有一条可回读的用户原话"],
                                "missing": ["第二个独立来源（另一会话或另一宿主里的用户原话）"]}, keys.get(review["id"]))
            return
        guard = None
        session_ids = [sid for item in selected for sid in outcome.session_ids_from_metadata(item.get("memory_metadata"))] \
            if signal_merge_on else []
        if guards_on:
            explicit = bool((state["reviews"][review["id"]].get("verdict") or {}).get("explicit_enduring"))
            guard_locators = locators or [scored.source_locator(item["memory_id"], {**item, "state": "valid", "metadata": item.get("memory_metadata"),
                                                                                    "mentioned_at": item.get("event_at")})
                                          for item in selected]
            guard_signals = signals_from_locators(guard_locators, explicit)
            if signal_merge_on and signal_promotion_on:  # F2：结果信号参与独立信号打分（默认关）
                guard_signals += outcome.signals_for_guard(outcome.read_signals(session_ids))
            guard = guard_candidate(explicit=explicit, quotes=[item["quote"] for item in selected],
                                    signals=guard_signals, config=governance)
            _fire("pref_write_guards", guard["action"] in {REJECT_ONE_OFF, HOLD_TEMPORARY}, host="background")
            if signal_merge_on and signal_promotion_on:
                _fire("pref_signal_affects_promotion", None, host="background")
            if guard["action"] in {REJECT_ONE_OFF, HOLD_TEMPORARY}:
                state["held"][review["id"]] = {"reason": "write_guard:" + guard["action"], "guard": guard}
                recheck[review["id"]] = scored.queue_entry(candidate, {"status": guard["action"], "reasons": guard["reasons"], "missing": []},
                                                         keys.get(review["id"]))
                return
        if one_off_scan_on:  # WP-806：临时性指示词扫描；提取结果被标成长期/跨项目时降为仅本次/本会话（默认关）
            downgraded = downgrade_if_one_off(candidate, guard, [item["quote"] for item in selected], governance)
            _fire("pref_one_off_marker_scan", bool(downgraded), host="background")
            if downgraded:
                state["held"][review["id"]] = {"reason": "one_off_marker_scan:" + downgraded["scope"], "guard": downgraded}
                recheck[review["id"]] = scored.queue_entry(candidate, {"status": downgraded["action"], "reasons": downgraded["reasons"], "missing": []},
                                                         keys.get(review["id"]))
                return
        duplicate_of = None
        if gate_on:
            withdrawn = repo.withdrawn_units()
            quotes = [item["quote"] for item in selected]
            blocked = gate.matching_withdrawn(candidate["text"], quotes, withdrawn, "observation-guidance:" + candidate["id"])
            checked = ({"status": gate.HELD, "reason": "withdrawn_without_new_evidence:" + str(blocked["id"])} if blocked else
                       gate.judge(candidate, [{"quote": item["quote"], "author_flag": item["author_flag"]} for item in selected], cfg,
                                  withdrawn=withdrawn,
                                  existing=[u for u in repo.active_units()
                                            if (u.get("preference_audit") or {}).get("state") in {"approved", "restricted"}]))
            _fire("pref_evidence_gate", checked["status"] != gate.PASS, host="background")
            if checked["status"] in {gate.HELD, gate.PENDING}:
                state["held"][review["id"]] = {"reason": "evidence_gate:" + checked["reason"], "gate": checked}
                if checked["status"] == gate.PENDING:
                    waiting[review["id"]] = checked["reason"]
                recheck[review["id"]] = scored.queue_entry(
                    candidate, {"status": "evidence_" + checked["status"], "reasons": [checked["reason"],
                                str((checked.get("review") or {}).get("reason") or "")[:300]], "missing": []}, keys.get(review["id"]))
                return
            candidate = checked.get("candidate") or candidate
            duplicate_of = checked.get("duplicate_of")
        try:
            revalidate_sources(selected, config["bank_id"])
            if duplicate_of:  # 已有同一要求：只补证据，不再多占一条
                refs = [verified_evidence_ref(item, config["bank_id"], "observation-rebuild:" + candidate["id"] + ":" + item["memory_id"])[0]
                        for item in selected]
                receipt = gate.add_evidence(repo, duplicate_of, refs)
                state["held"][review["id"]] = {"reason": "duplicate_of:" + duplicate_of, "evidence_added": receipt}
                resolved.add(review["id"])
                return
            proposal = build_observation_proposal(
                candidate, selected, config["bank_id"]
            )
            if guard is not None:
                # 证据里可见的信号权重；分层落点写进 governance（不改 scope，不影响现有筛选）。
                proposal["confidence_inputs"] = {**(proposal.get("confidence_inputs") or {}),
                                                 "signal_weights": guard["independence"]["signal_weights"] if guard["independence"] else [],
                                                 "independence_score": guard["independence"]["score"] if guard["independence"] else None,
                                                 "write_guard": guard["action"]}
                projects = sorted({row.get("project") for row in guard_locators if row.get("project")})
                proposal["governance"] = {**derive_governance(proposal, source_projects=projects,
                                                              source_hosts={row.get("host") for row in guard_locators if row.get("host")},
                                                              config=governance),
                                          "tier": guard["action"], "tier_basis": "write_guard"}
            if signal_merge_on:  # F2：来源会话在结果信号表里的信号，只作证据，不改判定；对不上或读失败则原样（绝不阻塞发布）
                try:
                    merged_proposal, signal_block = outcome.attach_to_proposal(
                        proposal, session_ids + outcome.session_ids_from_refs(proposal.get("evidence_refs")))
                except Exception:
                    merged_proposal, signal_block = proposal, None
                proposal = merged_proposal
                _fire("pref_signal_evidence_merge", bool(signal_block), host="background")
                if signal_block:
                    state.setdefault("outcome_signals", {})[review["id"]] = {
                        k: signal_block[k] for k in ("strongest", "strongest_weight", "total_weight", "silent_sessions")}
            conflict_plans: list[dict] = []
            if pairing_on:
                # F4：与已生效偏好做冲突配对（确定性预筛命中才调模型）。预算触线或模型失败 → 本条延后（留在队列），不带病发布。
                try:
                    existing_units = [u for u in repo.active_units()
                                      if (u.get("preference_audit") or {}).get("state") not in {"superseded", "stale"}]
                    checked = conflicts.check_new_candidate(
                        {**proposal, "id": proposal["target_id"]}, existing_units, cfg, config=governance,
                        auto_supersede=switch("conflict_auto_supersede", governance))
                except BudgetPaused:
                    state["held"][review["id"]] = {"reason": "conflict_check_deferred:budget"}
                    waiting[review["id"]] = "conflict_check_deferred"
                    recheck[review["id"]] = scored.queue_entry(
                        candidate, {"status": "conflict_check_deferred", "reasons": ["冲突配对因预算触线延后"], "missing": []},
                        keys.get(review["id"]))
                    return
                except Exception as conflict_error:
                    state["held"][review["id"]] = {"reason": "conflict_check_deferred:" + type(conflict_error).__name__}
                    waiting[review["id"]] = "conflict_check_deferred"
                    recheck[review["id"]] = scored.queue_entry(
                        candidate, {"status": "conflict_check_deferred", "reasons": ["冲突配对失败：" + str(conflict_error)[:120]],
                                    "missing": []}, keys.get(review["id"]))
                    return
                conflict_plans = checked["plans"]
                _fire("pref_conflict_pairing", bool(conflict_plans), host="background")
                if switch("conflict_auto_supersede", governance):
                    _fire("pref_conflict_auto_supersede", any(p.get("action") == "supersede" for p in conflict_plans), host="background")
                if conflict_plans:
                    proposal = conflicts.apply_to_new_proposal(proposal, conflict_plans)
            prepared = prepare_publication(
                repo,
                proposal,
                publication_review(
                    proposal,
                    semantic_review=review,
                    reviewer_model=cfg["HINDSIGHT_API_LLM_MODEL"],
                ),
                config["owner_token"],
            )
            resolved.add(review["id"])
            state["published"][review["id"]] = commit_publication(
                repo,
                prepared["publication_id"],
                repo.active_revision(),
                prepared["source_tokens"],
                config["owner_token"],
            )
            if conflict_plans:  # 新条目已生效，才去改旧条目（并存补条件/标冲突/取代），日志可回退
                receipts = conflicts.apply_to_old_units(repo, conflict_plans, new_id=proposal["target_id"], log_path=conflict_log)
                state["published"][review["id"]] = {**state["published"][review["id"]], "conflict_receipts": receipts}
                pending = conflicts.queue_entries(conflict_plans, proposal["target_id"])
                if pending:
                    recheck.update(pending)
        except Exception as publish_error:
            state["held"][review["id"]] = {
                "reason": type(publish_error).__name__
                + ":"
                + str(publish_error)[:300]
            }

    payloads = []
    for candidate in candidates:
        if (
            "observation-guidance:" + candidate["id"] in existing
            or candidate["id"] in state["published"]
            or (
                candidate["id"] in state["reviews"]
                and candidate["id"] not in state["errors"]
            )
        ):
            continue
        key = keys[candidate["id"]] = candidate_review_key(candidate, source_map, signature)
        known = cached_review(cache_entries, candidate["id"], key)
        if known is not None:
            counters["reused_reviews"] += 1
            settle(known, None)
            continue
        if use_scored:
            payload = scored_payload(candidate)
            if payload["precheck"]["hard_fail"] or payload["precheck"]["assistant_only"]:
                # 证据硬条件不过（或可定位来源全是助手的话）：不送模型，直接不过并进复审队列。
                result = scored.verdict(None if payload["precheck"]["hard_fail"] else {}, payload["precheck"], governance)
                state["held"][candidate["id"]] = {"reason": "scored_precheck_failed", "verdict": result}
                recheck[candidate["id"]] = scored.queue_entry(candidate, result, key)
                continue
            payloads.append(payload)
            continue
        payload = source_payload(candidate, source_map, config["bank_id"])
        if len(payload["sources"]) < 2:
            state["held"][candidate["id"]] = {
                "reason": "insufficient_readable_source_families"
            }
            continue
        payloads.append(payload)
    batches = [payloads[index : index + 4] for index in range(0, len(payloads), 4)]

    def process(batch):
        for attempt in range(3):
            try:
                return batch, call_qwen(cfg, batch), None
            except BudgetPaused:
                raise
            except Exception:
                if attempt == 2:
                    recovered = []
                    for item in batch:
                        try:
                            recovered.extend(call_qwen(cfg, [item]))
                        except BudgetPaused:
                            raise
                        except Exception as single_error:
                            recovered.append(
                                {
                                    "id": item["candidate"]["id"],
                                    "support": "uncertain",
                                    "scope_ok": False,
                                    "conditions_preserved": False,
                                    "source_role_ok": False,
                                    "hypothetical_only": False,
                                    "conflicts": [],
                                    "evidence": [],
                                    "reason": "provider_output_unrecoverable:"
                                    + type(single_error).__name__,
                                }
                            )
                    return batch, recovered, None
                time.sleep(2**attempt)

    def progress() -> None:
        state.update(
            reviewed=len(state["reviews"]),
            active_published=len(state["published"]),
            held_count=len(state["held"]),
            failed=len(state["errors"]),
            unreviewed_count=len(state["unreviewed"]),
            updated_at=dt.datetime.now(dt.timezone.utc).isoformat(),
            **counters,
        )

    paused = None
    out_of_time = False
    parent = os.getppid()
    queue = list(batches)
    running = set()
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        while queue or running:
            # At most two batches in flight: a stop never leaves queued work that would still be paid for.
            while queue and len(running) < 2 and paused is None and not out_of_time:
                # Also stop when the worker that started this process is gone (killed by the scheduler).
                if (deadline is not None and _monotonic() > deadline) or os.getppid() != parent:
                    out_of_time = True
                    break
                running.add(pool.submit(process, queue.pop(0)))
            if not running:
                break
            future = next(as_completed(running))
            running.discard(future)
            try:
                batch, reviews, error = future.result()
            except BudgetPaused as exc:
                paused = exc
                queue.clear()
                continue
            if error:
                for payload in batch:
                    state["errors"][payload["candidate"]["id"]] = error
            else:
                for review in reviews:
                    payload = next(
                        item
                        for item in batch
                        if item["candidate"]["id"] == review["id"]
                    )
                    counters["model_reviews"] += 1
                    _remember(cache_entries, touched, review, keys[review["id"]])
                    settle(review, payload)
                if cache_path is not None:  # every paid review is on disk before the next batch finishes
                    save_review_cache(cache_path, cache_entries, touched)
            progress()
            try:
                print(json.dumps({key: state[key] for key in ("reviewed", "active_published", "held_count", "failed")}), flush=True)
            except (BrokenPipeError, OSError, ValueError):
                pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if cache_path is not None and touched:
        save_review_cache(cache_path, cache_entries, touched)
    if evidence_pending:
        no_longer_candidates = {row["id"] for row in report.get("results", []) if row.get("id") not in by_id}
        settled = {*state["published"], *state["held"], *no_longer_candidates} - set(waiting)
        gate.save_pending(evidence_pending, waiting, settled, now=time.time())
    if queue_path is not None and (recheck or resolved):
        save_review_queue(queue_path, recheck, resolved)
        _fire("pref_review_recheck_queue", bool(recheck), host="background")
    progress()
    if paused is not None or (out_of_time and queue):
        state["status"] = "paused_budget" if paused is not None else "partial_time_budget"
        atomic(state_path, state, compact=True)
        try:
            print(json.dumps({"status": state["status"], "reviewed": state["reviewed"], "candidate_count": len(candidates)}), flush=True)
        except (BrokenPipeError, OSError, ValueError):
            pass
        raise SystemExit(EX_TEMPFAIL if paused is not None else EX_PARTIAL)
    state["status"] = "completed" if not state["errors"] else "completed_with_errors"
    state["completed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    atomic(state_path, state, compact=True)
    atomic(
        root / "publication-report.json",
        {
            "schema": "guidance.observation-publication.v1",
            "candidate_count": len(candidates),
            **state,
        },
    )
    print(
        json.dumps(
            {
                "candidate_count": len(candidates),
                "published": len(state["published"]),
                "held": len(state["held"]),
                "unreviewed": len(state["unreviewed"]),
                "failed": len(state["errors"]),
                **counters,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("disposition_path")
    parser.add_argument("source_map_path")
    parser.add_argument("config_path")
    parser.add_argument("output_dir")
    parser.add_argument("--review-cache", default=str(DEFAULT_REVIEW_CACHE),
                        help="file that keeps reviews across runs; empty string disables it")
    parser.add_argument("--run-seconds", type=float,
                        default=float(os.environ.get("EVOLVING_PROFILE_PUBLISH_RUN_SECONDS", "240")),
                        help="stop starting new reviews after this many seconds (exit 79); 0 means no limit")
    parser.add_argument("--review-queue", default=str(DEFAULT_REVIEW_QUEUE),
                        help="可复审队列文件（开关 review_recheck_queue 打开时写入）；空字符串关闭")
    parser.add_argument("--evidence-pending", default=str(DEFAULT_EVIDENCE_PENDING),
                        help="模型没能判断、等待自动重试的候选；空字符串关闭")
    args = parser.parse_args()
    main(args.disposition_path, args.source_map_path, args.config_path, args.output_dir,
         review_cache=args.review_cache or None, run_seconds=args.run_seconds or None,
         review_queue=args.review_queue or None, evidence_pending=args.evidence_pending or None)
