# Evolving Profile v7 Architecture

[简体中文](ARCHITECTURE-v7-中文.md) · [v6 architecture](ARCHITECTURE-v6.md) · [Changelog](../CHANGELOG-7.0.md)

The four v6 pillars (unified model router, event-driven scheduler, event bus with bi-temporal projection, code/data separation) are unchanged in 7.0.
7.0 adds one **closed loop** on top of them: what is written has a life cycle, what is read carries annotations, what is delivered leaves a receipt,
receipts become signals, signals feed evaluation and utility statistics, and the evaluation results in turn constrain the mechanisms that "decide for the model".
This document walks that loop and says, for each part, what it does, where its switch is and what the evidence boundary is.

> Defaults follow the code and the shipped config; the per-switch list is in [CONFIG-REFERENCE.md](CONFIG-REFERENCE.md).
> Parts marked "off by default" ship behind a switch and the data does not yet prove they help; see the [evidence boundary](../CHANGELOG-7.0.md#证据边界).

## End-to-end chain

```mermaid
flowchart TB
    subgraph W["Write"]
        IN["Host transcripts / imports"] --> RET["Retain and extract<br/>(verbatim re-import of the same source is not written twice)"]
        RET --> AUTH["Source-authority level<br/>paraphrase never gains rank; derived content takes the lowest upstream level"]
    end

    subgraph S["Supersession and storage"]
        AUTH --> CAND["Deterministic candidates<br/>same subject + same attribute slot + different value"]
        CAND --> JUDGE["Budget-governed model verdict<br/>+ authority gate"]
        JUDGE -->|supersedes| CHAIN["Old value points to the new one<br/>superseded_by_id"]
        JUDGE -->|coexist / conflict| KEEP["Keep both or mark a conflict"]
        CHAIN --> DB[("PostgreSQL + pgvector<br/>raw layer is append-only, never physically deleted")]
        KEEP --> DB
        DB --> MM["Mental models<br/>entry-level pages, at most 10,000 characters per page"]
    end

    subgraph R["Retrieval arms"]
        Q["Query + optional as_of / include_superseded"] --> A1["Semantic arm<br/>(optional exact scan)"]
        Q --> A2["Keyword arm<br/>(optional CJK bigram column)"]
        Q --> A3["Graph arm"]
        Q --> A4["Temporal arm"]
        Q --> A5["Typed-value arm (optional)"]
        DB --> A1
        DB --> A2
        DB --> A3
        DB --> A4
        DB --> A5
    end

    A1 --> FUSE["Fusion<br/>RRF, optional per-arm weights; ties broken by id"]
    A2 --> FUSE
    A3 --> FUSE
    A4 --> FUSE
    A5 --> FUSE
    FUSE --> LIFE["Life-cycle filter and annotation<br/>(superseded old values hidden by default)"]

    subgraph D["Annotated delivery"]
        LIFE --> ANN["Annotate, do not reject<br/>confidence / source level / time / downgrade reason / supersession and conflict notes"]
        ANN --> HARD["Hard filters only: superseded old values, verbatim duplicates, permission and scope denials"]
        HARD --> LAY["Injection layout<br/>stable prefix → candidates → routing guard; already-delivered stable blocks de-duplicated"]
        TIER["Capability tier<br/>strong / medium / weak"] -.delivery parameters.-> LAY
    end

    LAY --> HOST["Host model"]
    HOST --> RCPT["Turn trace<br/>host, model, candidate set and scores, policy, code version"]
    HOST --> SIG["Outcome signals<br/>test failure, revert, correction, re-ask, confirmation"]

    subgraph E["Evaluation and utility"]
        RCPT --> EVAL["Memory-side evaluation<br/>five groups + naive baseline + statistical admission"]
        SIG --> UTIL["Utility replay and credits<br/>(off by default, samples insufficient)"]
        RCPT --> UTIL
        EVAL --> GATE["Change gate (optional)"]
    end

    subgraph M["Rules, mechanisms and model tiers"]
        EVAL --> FLY["Flywheel<br/>rule cards, replay, mechanical checks, sunset"]
        UTIL --> FLY
        FLY --> REG["Mechanism registry<br/>shortcoming compensated / switch / review / expiry"]
        REG --> TIER
        EVAL -.comparison result.-> TIER
    end

    LLM["Unified model-call entry call_model<br/>budget, backoff, foreground/background priority"] -.used by every background model step.-> JUDGE
    LLM -.-> UTIL
    LLM -.-> FLY
```

## 1. Writes and the supersession chain (workstream E)

- **Source authority** (`api/evolving_profile_api/engine/memories/source_authority.py`): every memory carries a source level: stated by the user, confirmed by the user,
  system-inferred, assistant statement (not confirmed by the user), external-text paraphrase, legacy data (source not labelled). A paraphrase never gains rank,
  and derived content takes the lowest level among its sources. A newer statement of lower authority cannot supersede an older one of higher authority; it is recorded as a "conflict".
- **Supersession decision** (`supersession_rules.py`, `supersession_pass.py`, `supersession_adjudicate.py`): deterministic rules first find adjacent records that share a non-hub entity and
  an attribute slot (total price, date, version, head count) but differ in value; a budget-governed model then judges "supersede / coexist / conflict", and an authority gate has the last word.
  Writes and supersessions are booked per batch and can be rolled back per batch.
- **Append-only consolidation**: with the switch on, observations produced by consolidation are no longer physically deleted but marked superseded; a history snapshot is kept before semantic de-duplication overwrites a row, and the merged-away row points back to the survivor.
- **Same-source re-import guard** (`exact_dedup.py`): a fact whose text and fact type are byte-identical to a live memory from the same source (same session, content hash or document) is not written again.
  Identical text from a different session is kept, because it is an independent mention.
- **Mental models** (`api/evolving_profile_api/engine/reflect/mm_pages.py`): reduced to an entry-level read-only review view, paginated on section boundaries at no more than 10,000 characters per page.
  A refresh shows the model an outline of the whole document plus the full text of the most related sections, never a request to rewrite the whole document.
- Except for mental-model paging, all of the above shares one switch, `EVOLVING_PROFILE_API_MEMORY_SUPERSESSION_ENABLED` (off by default in code). Paging has its own switch, `EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES` (off by default).

## 2. Retrieval arms and fusion (workstream D)

| Arm | What it does | Change in 7.0 |
| --- | --- | --- |
| Semantic | Vector nearest neighbours | Optional exact scan that bypasses the approximate index's misses |
| Keyword | Full-text search | Optionally reads the CJK bigram column `search_vector_cjk_v1` |
| Graph | Entity and link expansion | Seeds come from the semantic arm; can be down-weighted in fusion so the same documents do not vote twice |
| Temporal | Time window and decay | Supports `as_of`: only records known at that moment and not yet superseded |
| Typed value | Exact match on amounts, dates, versions, percentages, identifiers | New in 7.0, off by default |

Fusion is still RRF by default. 7.0 adds per-arm weights (`EVOLVING_PROFILE_API_RECALL_FUSION_WEIGHTS`, for example `graph:0.5`); ties are broken by id so the same query returns
exactly the same result twice (`..._STABLE_ORDERING`, on by default); an optional `coverage` report states the candidates per arm, saturated arms and every truncation point.
The fused score is used for ordering and annotation only, never to reject a candidate.

## 3. Annotated delivery (workstream C)

`host-adapter/lib/recall_delivery.py` has two modes:

- `legacy`: the relevance gate rejects low-relevance candidates; first page of 6. Byte-identical to 6.2.
- `annotate`: low-relevance candidates are kept and ranked after the rest, each carrying confidence, source level, time, downgrade reason and a supersession or conflict note; the header gives the confidence distribution.
  Only three kinds are hard-filtered: superseded old values (`include_superseded` turns them back on), verbatim duplicates, and permission/scope denials.

`host-adapter/lib/injection_layout.py` lays out each turn's injection: the `check_id` binding first, then a stable prefix that stays byte-identical across turns, candidate preferences expanded by relevance,
the routing guard last. A stable block already delivered in this session and unchanged is replaced by a one-line marker and re-sent every 12 turns.

**Capability tiers** (`config/model-tiers.json`, `host-adapter/lib/model_tiers.py`): strong / medium / weak define the item count, preview length, whether low-confidence candidates are expanded, length of the usage note,
how many preferences are expanded, and whether the routing advice is a suggestion or a requirement. The deciding order is local comparison > manual override > static tier of a known model > leaderboard prior > default
(default and unidentified models land on medium, whose values equal today's `annotate`). **Note: tier configuration and resolution are implemented, but the read path does not yet take its parameters from the tier.**

## 4. Receipts, signals and evaluation (workstream B)

- **Turn trace** (`host-adapter/lib/turn_trace.py`): an append-only daily jsonl recording host, model, candidate set and scores, delivery tier, policy and config hash, and code version for each turn,
  tying injection and tool calls together by `check_id`.
- **Outcome signals** (`host-adapter/lib/outcome_signals.py`): deterministic rules extract "did this turn go wrong afterwards" from host transcripts into a local SQLite file.
- **Evaluation runner** (`host-adapter/lib/memory_eval.py`, `host-adapter/lib/eval_stats.py`): five question groups, a naive baseline, the re-run rule and statistical admission (Wilson, McNemar, sequential e-value, three-state verdict);
  a full run calls no model. See [EVALUATION.md](EVALUATION.md).
- **Change gate** (`scripts/eval-gate.py`, `config/eval-gate.json`): a commit touching a protected path must first pass the anchor questions and a sample; the hook sample is never installed automatically.

## 5. Utility and flywheel (workstreams K and J)

- **Utility loop** (`host-adapter/lib/utility_*.py`): nightly paired replay (with / without memory), cross-family blind judging, root-cause triage, five-level credits kept per host family, demotion suggestions and a dashboard.
  Dry-run by default; posterior sampling, policy routing and the local arbiter are off. **Not yet wired into the read path.**
- **Flywheel** (`host-adapter/lib/flywheel_*.py`): rule cards (rationale, conditions, review date), frozen-snapshot and three-state replay, a mechanical veto, batching with anti-flip-flop, a rule dependency graph with bisection,
  sunset, and a skeleton of a model-swap pipeline. Switches that change behaviour are off by default.

## 6. Mechanism registry and model tiers (workstreams J14–J16)

`config/mechanism-registry.json` registers every mechanism in EP that "decides for the model or limits how it works". Each entry states which model shortcoming it compensates for, its class
(`model_workaround`, `safety_invariant`, `data_contract`, `resource_limit`, `product_feature`), how to turn it off, the tiers it is on for, the last review and the expiry.
`host-adapter/mechanism-registry.py check` looks for three problems: a switch in code that is not registered, a registered switch that does not exist, and an entry past its expiry without a review.
A `model_workaround` entry that has gone 90 days without renewal is suggested for dormancy (a list only, by default). When the model changes, this table is the list of "with / without" comparisons to run; a mechanism that shows no gain should be retired.

Design principle: EP mechanisms are of two kinds. One gives the model what it cannot know by itself (preferences, history, private knowledge, evidence); the stronger the model, the more it is worth, and it stays.
The other decides for the model or limits how it works; it compensates for a shortcoming of one model generation and must be registered, switchable and compared regularly.
When in doubt, design it as "give information, do not draw the conclusion".

## 7. Unified model-call entry (workstream A)

Every background model call outside the API process goes through `call_model(request, timeout, *, caller, priority)` in `guidance/llm_budget_guard.py`: it checks today's budget,
refuses a background call at the downgrade or hard-cap tier (`BudgetPaused`, exit code 75, rerun to resume), lets background yield to foreground, retries 429/5xx/timeouts with `Retry-After` or jittered exponential backoff,
and records the caller and usage. The host-adapter side forwards through `host-adapter/lib/llm_entry.py`; inside the API process the existing budget-governed wrapper is used.
The guard test `guidance/test_llm_single_entry.py` fails when any file spells out a model endpoint. Day boundaries are Asia/Shanghai throughout (`EVOLVING_PROFILE_TZ` overrides).

## 8. Knowledge plane, episode summaries and process memory

- **Knowledge-base governance** (`host-adapter/lib/kb_governance.py`): four-branch routing with an undoable merge ledger, proposal self-check, dependency and drift checks, zero-result triage, review cadence, contradiction scan.
- **Episode summaries** (`events/`): six-column summaries, entry-level increments, deterministic time parsing, structured handoff cards; forward intents and proactive actions stop at the shadow layer.
- **Process memory**: memoised relevance classification for `agent_recall` (on by default, output byte-identical); the distillation gate, load policy, three-layer provenance and conflict order are implemented, off by default and not wired in.

## 9. Relation to v6

The v6 document stays: [ARCHITECTURE-v6.md](ARCHITECTURE-v6.md). The v6 model router, scheduler, event bus and code/data separation remain the foundation of 7.0 and are not described again here.
