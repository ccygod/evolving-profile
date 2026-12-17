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
    publication_review,
    quote_in_user_span,
)
from observation_rebuild import atomic, load_env
from publisher import commit_publication, prepare_publication

API = os.environ.get(
    "EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088"
).rstrip("/")


def get(path: str, timeout: int = 30) -> dict:
    with urllib.request.urlopen(API + path, timeout=timeout) as response:
        return json.loads(response.read())


def source_payload(candidate: dict, source_map: dict, bank_id: str) -> dict:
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
            or _source_metadata(memory) != _source_metadata(source)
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
    body = {
        "model": cfg["HINDSIGHT_API_LLM_MODEL"],
        "messages": [{"role": "user", "content": review_prompt(batch)}],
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
    return sha256(review_prompt([]).encode("utf-8")).hexdigest()[:16]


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


def cached_review(entries: dict, identifier: str, key: str) -> dict | None:
    entry = entries.get(identifier)
    if not isinstance(entry, dict) or entry.get("key") != key or not isinstance(entry.get("review"), dict):
        return None
    if _unrecoverable(entry["review"]) and int(entry.get("attempts") or 1) < RETRY_UNRECOVERABLE_RUNS:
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
    cache_path = Path(review_cache) if review_cache else None
    cache_entries = load_review_cache(cache_path)
    touched: set[str] = set()
    signature = review_signature()
    keys: dict[str, str] = {}
    cfg = load_env()
    counters = {"reused_reviews": 0, "model_reviews": 0}

    def settle(review: dict, payload: dict | None) -> None:
        """Hold or publish one candidate from its review (fresh or cached)."""
        candidate = by_id[review["id"]]
        state["reviews"][review["id"]] = review
        state["errors"].pop(review["id"], None)
        state["held"].pop(review["id"], None)
        if not review_is_valid(review):
            state["held"][review["id"]] = {
                "reason": "independent_source_review_not_supported",
                "review": review,
            }
            return
        if payload is None:  # a cached supported review: read the sources again to check its quotes
            payload = source_payload(candidate, source_map, config["bank_id"])
        selected = []
        for ref in review.get("evidence") or []:
            source = next(
                (
                    item
                    for item in payload["sources"]
                    if item["memory_id"] == ref.get("memory_id")
                ),
                None,
            )
            if source and quote_in_user_span(
                source["source_text"],
                str(ref.get("quote") or ""),
                source.get("memory_metadata"),
            ):
                selected.append({**source, "quote": ref["quote"]})
        if len(selected) < 2:
            state["held"][review["id"]] = {
                "reason": "independent_source_review_not_supported",
                "review": review,
            }
            return
        try:
            revalidate_sources(selected, config["bank_id"])
            proposal = build_observation_proposal(
                candidate, selected, config["bank_id"]
            )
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
            state["published"][review["id"]] = commit_publication(
                repo,
                prepared["publication_id"],
                repo.active_revision(),
                prepared["source_tokens"],
                config["owner_token"],
            )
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
    args = parser.parse_args()
    main(args.disposition_path, args.source_map_path, args.config_path, args.output_dir,
         review_cache=args.review_cache or None, run_seconds=args.run_seconds or None)
