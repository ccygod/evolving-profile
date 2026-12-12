# Evolving Profile 6.2.11

## 6.2.11 — 2026-12-12

Console only. The map-staleness default is 420 s (was 180 s), matching the 300 s topic-catalog interval, so a healthy map is no longer reported as "map update unconfirmed" between runs. This change was deployed locally with 6.2.10 but left out of that release because the release-parity source snapshot for the console was out of date; the two files are now recorded as accepted differences.

- `console/src/lib/operational-overview.ts`: `MAP_STALE_AFTER_SECONDS = 420`, used when the map status gives no `stale_after_seconds`; the scenario "pending" lane counts queued plus waiting-source items.
- `console/tests/lib/scenario-operational.test.ts`: covers both.
- Tests: 376 pass in the console `lib` tests (53 files); production build and deployment checked with the `console_assets` health check (16 of 16 static files served).

## 6.2.10 — 2026-12-12

Brings the scripts that call the model endpoint on their own under the daily token budget, stops a guidance rebuild that redid the same work every half hour, makes the provider adapt to endpoints that are strict about request shape, and adds a check for the paths the services depend on.

- **Direct model callers share the daily budget**: the guidance scripts (`guidance/*.py`, started by the v6 daemon) call `/chat/completions` themselves, so none of their calls were in `llm_requests` and the daily guard could neither see nor pause them. `guidance/llm_budget_guard.py::guarded_urlopen` replaces `urlopen` at 11 call sites in 9 scripts: it asks `/v1/default/daily-token-budget` first (unreachable means go ahead), pauses background work at the downgrade tier and above (`BudgetPaused`, exit status 75), and appends token usage to `state/offledger-llm-usage.jsonl`, which `engine/offledger_usage.py` adds to the day's total. Interactive callers are counted but never paused.
- **Guidance rebuild resumes instead of repeating**: every worker run started in a fresh directory and was killed at 600 s after about 2,800 of 9,177 observations, so the same batch went to the model again each half hour (about 15,000 requests a day since 2026-11-14). Reviewed observations are now kept by content key in `guidance-v1/observation-result-cache.json` (prompt change invalidates it; observations that failed before go last and are retried at most three runs); what a directory already finished is remembered too. `guidance_worker` keeps the already-seen fingerprints when a run starts, is cut short, or finds the lock taken, and treats exit status 75 as a pause, not a failure.
- **Request-shape adaptation**: `openai_compatible_llm.py` adjusts a request as an endpoint's HTTP 400 describes it (drops a refused `temperature`/`top_p`/..., folds a rejected leading `system` message into the first user message, falls back from a forced `tool_choice` to `auto`), retries, and remembers the adjustment per (endpoint, model) only after the retry worked. Context-size errors and `tool_choice="none"` are never adapted. No model-name table.
- **Health watch `protected_paths`**: records every path the launchd plists and their scripts reference in `state/protected-paths.json` and goes `critical` when one that existed is gone while a service still names it.
- **Desktop session lineage and transcript audit**: `claude-code/cross_agent_lineage.py` and the lineage write in `desktop_rollout.py` (already running locally), the desktop-hook leading-block handling, `transcript_fidelity_audit.py`, and their tests; `topic_catalog_worker.py` refresh interval 300 s with 420 s staleness.
- **Tests**: 509 pass across the provider, multi-LLM and budget tests (489 before; 15 new for request-shape adaptation, 5 for off-process usage); 190 in `guidance/` (33 new); 76 in `scripts/` (6 new). `claude-code/compat`: 116 pass, 6 fail identically on the installed copy (they assume a different directory layout).
- **Not covered**: the interactive model calls in `host-adapter/recall.py` and `controller/controller.py` are not metered; failed requests report no usage and count as calls only.

## 6.2.9 — 2026-12-12

Stops the fallback models from burning tokens on work they cannot do, makes scheduled work wait for the primary model instead of falling back at once, puts every background model call under the global daily token guard, and lets the health check see a web console that is up but cannot load its pages. Found while tracing why the fallback account ran out of quota.

- **No fallback for a request that is too big**: a timeout (408/504/524, `TimeoutError`) in a scope listed in `EVOLVING_PROFILE_API_LLM_NO_FAILOVER_ON_TIMEOUT_SCOPES` (default `consolidation`) is surfaced to the caller, which already halves the batch and retries on the primary, instead of re-sending the same oversized request to a weaker model that fails it too. Other scopes still fail over.
- **Daily cap for fallback models**: a model stops being used *as a fallback* once it has spent its share of the day; the cap is a third of the global guard's downgrade line (so 5M at 15M) and follows that setting, `EVOLVING_PROFILE_API_LLM_FALLBACK_DAILY_TOKENS` overrides it. Usage is counted per `provider/model` in a ledger file shared by the API and the worker (each process adds only its own delta under a file lock). A model that is an operation's own primary is never gated.
- **Patient primary for background work**: a queued mental-model refresh now follows the same chain as everything else (primary, then auxiliary, then fallback; the separate `REFLECT_LLM_*` override that put the auxiliary first is gone). When the primary is *unavailable* (timeout, 5xx, rate limit, 401/402/403/429, connection loss) the task is deferred 30 minutes and is not counted as a failure, without calling the primary again until then. Only after the primary has stayed unavailable for 3 hours do the auxiliary and then the fallback serve; while they do, the primary is probed every 30 minutes and takes the work back when it recovers. Request-shaped errors (400/404/422, invalid tool schema) still fail over at once, and interactive calls (recall, manual refresh) are unaffected. Settings: `EVOLVING_PROFILE_API_LLM_PATIENT_TASKS`, `..._PATIENT_RETRY_SECONDS`, `..._PATIENT_MAX_WAIT_SECONDS`, `..._PATIENT_STATE_PATH`. The reflect agent, the delta rewrite and the retraction pass used to swallow any model error; they now let the "retry at <time>" signal through.
- **Daily token guard inside running tasks**: the guard was checked only when a background task started, so a large consolidation or refresh could run past the hard cap. Every LLM call made by a queued background task now consults the same guard (30 s cache): at the hard cap all of them pause, at the downgrade line patient work pauses too, and the task is deferred 30 minutes, not failed. Recall and other foreground calls, a disabled guard, or an unreadable budget never block a call.
- **Health watch `console_assets`**: fetches the console home page like a browser and requests every `/_next/static/...` file it names; any non-200 is `critical`. A console whose process and API are fine but whose `.next/static` is missing is an empty shell that no port or API check can see.
- **Tests (clean worktree with only this release's files)**: 23 new tests in `api/tests/test_multi_llm_provider.py` (81 pass across the three multi-LLM test files) and 5 in `scripts/test_ep_health_watch_console.py`. The wider LLM/consolidation/reflect/retain set (846 passed) matches the pre-change run exactly; its remaining failures and errors need a database fixture or live keys and are identical before and after. host-adapter: 2263 passed, 16 skipped, 1 failed — the same `test_mcp_tool_catalog` end-to-end timeout recorded for 6.2.8 (a `search_scenario_summary` call on live data takes about 12 s against a 20 s limit); it fails identically on 6.2.8 code.
- **Coverage window parsing** (`host-adapter/lib/coverage_intent.py`, already running live since 12-11 and now in the repository): "11月1号到现在", "至今", "以来", "从…开始" are open-ended windows that run to today (they used to resolve to the single start day), "1号到5号" with 号 is read as a range, and the instruction asks for pages of 200 up front, because a month-long inventory read at the server's default of 10 per page took hundreds of calls. 11 tests.
- **Not in this release**: changes that do not match what runs live or were never built (`claude-code/` desktop rollout conversion and its tests, `guidance/topic_catalog_worker.py`, two `console/` files, a benchmark result file) stay in the working tree until each is checked against the running copy.

# Evolving Profile 6.2.8

## 6.2.8 — 2026-12-11

Operations hardening after a whole-system health review, plus a repeatable recall-quality evaluation that two ranking experiments were measured with. Neither ranking change is enabled: both are kept behind a switch because the evaluation did not show a gain worth their cost.

- **Backups**: the snapshot connection sets `idle_in_transaction_session_timeout = 0` for its own transaction, so a server-wide idle timeout no longer kills the exported snapshot while `pg_dump` runs (two nights of backups had failed this way). `pg_dump` errors are logged, a failed run removes its partial dump, and the health watch raises warn/critical when the last backup failed or is older than 1.5x/2.5x the configured interval. The backup helpers (`backup-data-sidecars.py`, `backup-retention.py`, `ep_cas.py`) and the health watch are now in `scripts/`, made portable (`EVOLVING_PROFILE_PG_BIN`, `EVOLVING_PROFILE_PSQL`, `EVOLVING_PROFILE_PYTHON`), and installed by `install-backup-macos.sh`.
- **Event adapters in the repository** (`events/`): Claude Code, Codex, Antigravity, WorkBuddy, Trae, Doubao and document adapters with tests. WorkBuddy compaction recaps (`<cb_summary>`, `<conversation_history_summary>`) and `<task-notification>` blocks are no longer recorded as user messages, and the `<user_query>` wrapper is stripped. Claude Code rows without a `message` are counted as metadata instead of "unmapped", so new bookkeeping row types no longer turn every sync "partial"; only an unknown row that carries a message is a gap. Antigravity host-side API retry notices are ignored.
- **Source cache bounded by free disk**: the decompressed-rollout cache defaults to 4 GiB (was 12 GiB) and never grows into the last 20 GiB free on its volume (`EVOLVING_PROFILE_SOURCE_CACHE_MAX_BYTES`, `..._MIN_FREE_BYTES`); `trim_source_cache()` applies the bound without decoding.
- **Health watch**: an area with its own budget is not counted again inside its parent; free disk is judged as macOS does (available for important usage, i.e. including purgeable snapshots and caches), with the immediately free figure recorded alongside.
- **Summary eligibility**: a source that was read completely and holds no conversation (a thread opened and never used, a sub-agent with only injected context) is "not applicable" instead of waiting forever; an incompletely read source still waits.
- **Guidance**: the memory-use instruction says to read the scenario summary first for background, stages and final state, and to read the original source for exact values, dates or wording. Bank hierarchy sampling reads warm-tier embeddings (`memory_unit_warm`) and prefers live memories, which had left 22k memories unassigned in the topic catalog.
- **Daemon code root**: the daemon finds `events/`, `host-adapter/` and `guidance/` next to its own code when no legacy runtime copy exists (`EP_CODE_ROOT` overrides).
- **JEV off the request path in shadow mode**: in `mode_policy: shadow` the judge runs on a background thread and still writes its audit record, so recall no longer waits for it (about 1.4 s median per call before). Measured over 1185 calls, its answers were almost never decisive (scope "unknown" 72%, evidence "unknown"/"needs_source" 99%).
- **Recall-quality evaluation** (`scripts/recall-quality-eval.py`): every question is answered by a fresh `claude -p` that sees only the EP MCP server; answer sets are pooled and graded blind; reports total, context/timeline vs single-fact scores, fabrications and superseded-plan traps. The question suite stays outside the repository. Sonnet or Haiku only.
- **Measured and not enabled**: source-role reranking (`host-adapter/lib/source_role_rank.py`, `v6/reranker.py` now keyed on `source_role`; on with `EVOLVING_PROFILE_SOURCE_ROLE_RANK=1`) scored 0.53 vs 0.56/0.61 baseline and lowered context questions. The bge-reranker-base cross-encoder (CPU, 100 candidates) took recall from about 0.5 s to 6-8 s; over two runs each it averaged 0.43 vs 0.39 overall, within run-to-run noise, with context questions about +0.12 and answer time doubled. RRF ordering stays the default.
- **Release parity** covers single files (`file_pairs`) as well as directories.
- Tests (clean worktree with only this release's files): host-adapter 2259 passed, 16 skipped (`test_governed_mcp_http.py` needs fastmcp), 1 failed: `test_mcp_tool_catalog` runs the real MCP server against live data and its `search_scenario_summary` call takes about 12 s on this machine with 6.2.7 code as well, so the end-to-end call exceeds its 20 s limit; not caused by this release. v6 29, events 139, scripts 65, guidance 163 passed.

## 6.2.7 — 2026-12-10

Scenario summaries are now written and read for every host, and a read/write health check of the summary pipeline found and fixed its remaining root causes. Quality gates are unchanged.

- **All hosts get summaries**: Antigravity (`host-adapter/lib/antigravity_rollout.py`, job `antigravity-rollout`) and WorkBuddy, Trae and Doubao / Doubao Work (`host-adapter/lib/ledger_rollout.py`, job `ledger-rollout`, reading the event ledger) are converted into Codex-format rollouts under `~/.evolving-profile/{antigravity/rollouts,host-rollouts/<host>}` after a 20-minute settle, with tool output, thinking, system injections and sub-agent runs dropped. `v6/ledger_bank_bridge.py` also retains Doubao messages into the Bank.
- **Reads find every host's source**: the MCP adapter looked for summary sources only under the Codex sessions root, so episode drill-down returned `episode_source_unavailable` for every non-Codex multi-episode session. `session_paths.scenario_source_roots()` now lists the same six roots the daemon writes from, and a test keeps the two in step.
- **Compressed Codex records are readable**: `session_paths.open_source_file` decompresses `.jsonl.zst` into a bounded private cache; discovery scans `.zst`; compression or archiving of an already-summarised file is treated as a move (re-verified line by line), not a change. A plain copy beside its `.zst` is accepted only when the bytes match or are a prefix.
- **Long sessions**: turn cards read up to 2 M characters; sessions with an assistant message first are accepted; very large sessions advance in resumable slices (`TurnCardSlicePaused`) and the worker can run model calls on several threads (`--parallel`, default 1; daemon uses 3) with claims still serialised. Episodes that cannot be split by message count are split by rendered size.
- **Review converges**: reviewers supply checked remedies; an accepted remedy that changes nothing counts as resolved; an accusation without evidence is asked once and then voided. Long answers may take a third report.
- **Search and consistency**: session search includes episode titles and short summaries (`matched_episodes`); write and reuse use the same intent-manifest rule; the compact layer reserves room for the pending line; legacy `ai_report` jobs are re-evaluated.
- **Daemon**: long jobs run on their own lane so short periodic jobs are not delayed; state connections are always closed (a resident daemon had run out of file descriptors).
- **Blind A/B check** (24 questions, sampled from sessions with summaries, judged blind): answering via summaries first scored 0.68 vs 0.41 for recall only; on context/timeline questions 0.73 vs 0.35, on single facts 0.58 vs 0.53. Summary-first answers had no fabrications or superseded-plan traps (recall only: 4 and 2).
- Tests (clean worktree with only this release's files): host-adapter 2253 passed, 16 skipped (`test_governed_mcp_http.py` needs fastmcp, not installed); v6 28 passed.

## 6.2.6 — 2026-12-08

Scenario summaries are now recorded one turn at a time ("turn cards") instead of re-drafting and re-reviewing a whole Session on every change. Background: 107 of 205 published Sessions had been redone whole more than once (one 57 times), and a batch of Sessions kept failing review after six rounds of fixes because a draft had to be short and complete for many turns at once while two reviewers and a redraft disagreed (for example the redraft flipped an answered phase to "requested").

- **Turn cards** (`host-adapter/lib/scenario_turn_cards.py`): one small model call writes a card for one turn (a user message plus the answers that follow it) and one small call reviews it against that turn alone. User wording enters only as whole clauses chosen by index and restored verbatim by the host; the assistant part is 1-2 labelled self-reports of the turn's last real answer. Cards are stored by the turn's fingerprint (0600), so an unchanged turn is never redone.
- **Code decides what code can count**: phase and open requests come from whether a turn has a real answer (host errors such as timeouts and rate-limit notices are not answers); coverage is structural (every turn must have a reviewed card). Only subject/goal is one small call over the episode's cards, and it is reviewed too.
- **Same publication gates**: the assembled state passes the unchanged state validator and renderer, the unchanged episode-bundle validator, and the same live re-read and byte-level source check. The publish function was split into `verify_live_source`, `episode_publication` and `session_publication` with identical behaviour for the existing flow; `accepted_session_source` recognises turn-card rows.
- **Format retries the way small models follow**: a format problem goes back as a separate message after the model's own previous answer, naming the exact count ("369 characters", "3 items"); text is never truncated by the host.
- **Switch**: `~/.evolving-profile/context/turn-cards/settings.json` (`{"all": true}` or `{"session_ids": [...]}`); without it the previous flow runs unchanged.
- **Earlier fixes in the same line of work**: reviewer notes are passed to the one allowed redraft; each publication gate names itself in the local diagnostics; clause splitting keeps runs of closing marks; host error and interrupt markers are not treated as answers; latest-report rendering shows the full latest report(s); state rules are versioned so stored drafts rebuild under the rules they were written with. The coverage-fill pilot (`scenario_coverage_ledger.py`) did not reach its bar and is off by default.
- Results on this machine: of 30 Sessions that had failed review, 28 published after the switch; 4 of 5 previously published Sessions re-built with turn cards passed review unchanged (the fifth passed after the two-report change). A 24-turn Session took about 100 s instead of 5-10 minutes.
- Tests: host-adapter 2193 passed (17 new turn-card tests).

## 6.2.5 — 2026-12-06

Summary-pipeline recovery: a batch of background context summaries was failing or being cut off. Root causes fixed, quality gates unchanged.

- **Desktop records no longer invent user turns**: `claude-code/desktop_rollout.py` skips `api-request-blob` replays that carry a `tool_result`. Host text beside them (for example "Tool loaded.") was read as a user message that no summary could cover, so review rejected the session every time. All 94 local desktop transcripts were checked; every real human phrase inside those blobs also exists as its own user entry, so nothing is lost.
- **Job lease can no longer strand work**: `context-incremental-worker.py` stops claiming new jobs after `--time-budget` seconds (default 240) and `v6/daemon.py` runs the worker with an 840 s timeout, under the 900 s job lease. Before, a killed multi-job run left jobs `worker_lease_expired`.
- **Reviewer feedback is now actionable**: a semantic veto records the user messages the reviewer named (`semantic_coverage_rejected` with `location.message_ref` and bounded `related_refs`), which allows one source-bound redraft that must pass a fresh independent review. An unlocated veto stays terminal. A located `user_intent_omitted` gets the same single redraft. A wrong episode-reference list from the reviewer gets the normal correction rounds; a wrong message-reference list stays terminal.
- **Uncertain episode boundaries join instead of failing**: `scenario_model.py` / `scenario_episodes.py` resolve an uncertain boundary as the same episode (`uncertain_default_join`).
- **Provider access**: `v6/model_router.py` and `host-adapter/lib/http_identity.py` send an explicit User-Agent, because CDN-fronted gateways rejected urllib's default (HTTP 403 / 1010).
- **Operator tool**: `host-adapter/context-retry-grant.py` grants exactly one more attempt to failed jobs after an infrastructure repair (read-only dry run, plan hash, audit evidence, 64-job bound).
- **Console**: the backup status counts both the legacy `.tar.gz.enc` and the content-addressed `.cas-set.enc` config artifacts, which removes a false "backup needs attention".
- **Release gate**: `scripts/release-parity.py` also fails on any file that does not parse, on both sides.
- **Portable defaults**: the MCP host adapter derives its guidance paths from its own location and the home directory instead of installer-rendered absolute paths.
- Tests: stale fixtures in `test_retention_worker.py` and `test_scenario_episode_model.py` / `test_scenario_source*.py` updated; new tests for each behavior above.

## 6.2.4 — 2026-12-03

## 6.2.4 — 2026-12-03

- **3-Tier Daily Token Budget Guard & Web Console Meter (每日 Token 预算与熔断护栏)**:
  - Added `api/evolving_profile_api/engine/daily_token_budget.py` and `GET /v1/default/daily-token-budget` to track real-time daily `total_tokens`, calls, and error tokens against three configurable thresholds (default `8M` warn / `15M` downgrade / `25M` hard cap) with per-day `bypass_date` override.
  - Added non-failure `DeferOperation` backpressure in `memory_engine.py` and `budget_paused` safety in `host-adapter/retention_worker.py` so foreground `recall`/`research` remain uninterrupted while background queues pause safely without losing data.
  - Added live usage progress bar, status badge, threshold inputs (in 万 tokens), downgrade strategy selector, and one-click daily bypass button in Web Console (`runtime-sections-view.tsx`, `runtime/route.ts`, `runtime-settings/route.ts`).
- **Dual Downgrade Modes & Always-On Local 4B Dedup**:
  - Added two selectable downgrade strategies when exceeding the Tier-2 threshold:
    - `eco_same_model` (default): keeps the configured Primary + Fallback chain intact, defers `refresh_mental_model`, doubles `retain_chunk_size` (up to `12,000`) to cut repeated system-prompt input, caps `retain` (`2048`) and `consolidation` (`1536`) completion tokens, halves `consolidation_source_facts_max_tokens`, and doubles `retention_worker.py` batch threshold.
    - `local_4b`: routes background `retain` and `consolidation` to local Ollama 4B for zero cloud token cost.
  - Always routes lightweight `consolidation_dedup` checks to local Ollama 4B (`_local_4b_llm_config`) when configured, falling back seamlessly to `_consolidation_llm_config`.
- **Root-Cause Token Burn Fixes**:
  - `consolidator.py`: `_BatchBoundConsolidationResponse.bind_identifiers` downgrades `context-only` and out-of-batch `updates` to `creates` (when `text` and `source_fact_ids` are valid) and drops invalid `deletes` instead of failing/retrying entire 40K–60K token batches.
  - `retain/fact_extraction.py`: `_iter_conversation_chunks` packs `is_source_message` turns by actual message `content` length (`content_len + 64`) rather than the ~1.3 KB `source_record` provenance envelope, eliminating 1-turn micro-chunk inflation while staying 100% idempotent.
  - `claude-code/hook_bridge_desktop.py` & `host-adapter/lib/retention_queue.py`: skips pure `<task-notification>` XML envelopes and adds 24-hour persistent pure-content deduplication (`recent_content_hashes`) across transcript revisions.

## 6.2.3 — 2026-12-01

- **Web Console Provider Workbench (主供应商与备用供应商)**:
  - Full Chinese UI localization (`主供应商与备用供应商`, `主供应商`, `备用供应商 N`, `供应商名称`, `添加备用供应商`, `保存供应商配置`).
  - Drag-and-drop card reordering plus one-click priority buttons (`设为主供应商`, `上移`, `下移`, `移除`), with `_uid`/`_source_slot` tracking and `resolveProviderKey` in `/api/evolving-profile/runtime-settings` so masked API keys never swap or get lost across slot reordering.
  - Upgraded「连接测试」(`/api/evolving-profile/provider-test`) from a `GET /v1/models` check to a real minimal `POST /v1/chat/completions` probe (with `max_completion_tokens` fallback on HTTP 400 reasoning models) and verbatim upstream error pass-through so `503 model_service_unavailable` and auth errors surface accurately.
  - Proxy-aware Python `urllib.request` transport (`src/lib/provider-http.ts`) for model listing and connection tests, plus automatic `.env` sync and `launchctl` service restart on save.
- **Memory Consistency & Conflict Governance**:
  - Added scoped `superseded_by` tracking and tombstone claim-reflux prevention (`api/evolving_profile_api/engine/memories/supersession.py`, `consolidator.py`, `retain/orchestrator.py`, `curation.py`, and idempotent migration `scripts/migrate_6_2_3_supersession.sql`).
  - Added 4-tier conflict arbitration (`arbitrate_conflicting_candidates`) and automatic receipt compaction in `controller/controller.py`.
  - Deterministic index/substring `source_quote_ref` repair in `api/evolving_profile_api/engine/retain/source_attribution.py`.
- **Cross-Session & Multi-Agent Isolation**:
  - 30-minute TTL and session-isolated `ProjectStateStore.active_source` scoping in `controller/controller.py`.
  - Structured `source_status: "not_found"` fallback on MCP `read_source` HTTP 404 plus `host_id` activity telemetry in `host-adapter/evolving_profile_controller_mcp.py`.
  - SQLite WAL + `busy_timeout=10000` in `v6/daemon.py` and `origin_agent` metadata propagation in `v6/ledger_bank_bridge.py`.

## 6.2.2 — 2026-11-27

- **Link-map prompt list loads in well under a second.** The Console asked the status service
  first with a 3 s timeout; the status service needed ~3.2 s, so every load waited 3 s, threw the
  answer away and fell back to the Console's own list (~4 s per load in total). The Console's own
  list is now the primary source — it also verifies Claude, Trae and other hosts against their
  transcripts, where the status service's classifier verified only Codex turns (8 vs 267 natural
  prompts on one install). The status service remains the fallback
  (`EVOLVING_PROFILE_PROMPT_LIST_SOURCE=status` prefers it). Measured on one install: warm
  4.3 s → 0.5–0.7 s, first request after a restart ~2 s, identical output.
- Receipt directories are indexed once per process (binding ids and timestamps only, re-read when
  a file changes) instead of parsing every receipt on every request; only the receipts that match
  the returned rows are loaded in full.
- The status service caches its bounded hook-receipt projection per file and projects new files
  in one batched `jq` call instead of one process per file (~300 per request); its prompt list
  dropped from ~3.1 s to ~1.5 s.
- Real place, organisation and person names that earlier releases carried in test samples and
  keyword lists are replaced with example names throughout the repository and its history.

## 6.2.1 — 2026-11-26

6.2.1 brings this repository in line with the running installation it is cut from. Earlier
releases synced selected files only, so components finished after a release cut never shipped —
most visibly the console link map, which fresh installs still showed as the old fixed picture
with editable label boxes. A module-by-module comparison found about 110 files whose code
differed and about 140 files that existed only in the running installation; all of them are now
reviewed and synced, keeping this repository's sanitised wording and its own later fixes.

### What fresh installs now get

- **Data-driven link map ("Prompt journey").** Each prompt's path through the serial spine and the
  parallel user-memory, agent-memory and external-RAG lanes, drawn from its receipts, with
  per-node counts and dimmed nodes for steps without a receipt. Read-only APIs `prompt-trace`,
  `tool-stats` and `host-catalog`; the prompt list covers Claude, Trae, WorkBuddy and Doubao Work.
- **Console:** Bank selection and access notice, exhaustive-search panel, consolidation progress,
  Claude-native prompt verification.
- **API / Worker:** worker leases with fencing (`claim_version`, `lease_expires_at`, heartbeats) so
  two workers cannot both process one operation; runtime identity for API, worker and telemetry;
  an extraction run where every chunk fails is an error, not an empty success.
- **Host adapter:** host-fit and host projection, personal-record search, supplied-material
  handling, scenario form sources and automatic draft/attribution repair, memory envelope, and
  Claude mirror context — 37 modules plus their tests.
- **Guidance:** unit consolidation and corpus-centred semantic thresholds.

### Fixes found during the sync

- **Migration id collision.** 6.2.0 published the halfvec migration as `e2f3a4b5c6d7`, an id the
  worker-lease migration already used. The worker-lease migration keeps `e2f3a4b5c6d7`; halfvec is
  now `f3a4b5c6d7e8` and also adds the lease columns, so a database stamped by 6.2.0 (which ran
  halfvec under the old id) still receives them. Both paths were run on a scratch database.
- **Retention worker lost acknowledgement.** An early "processing" return skipped recovery of a
  submitted batch whose acknowledgement was lost; recovery now runs first.
- **Host traces and isolated installs.** Archived Codex sessions and WorkBuddy traces outside the
  state root are read only for the default install, so tests and second installs no longer count
  this machine's real sessions (`EVOLVING_PROFILE_HOST_ARCHIVED_SESSIONS_ROOT`,
  `EVOLVING_PROFILE_WORKBUDDY_TRACES_ROOT` override).
- `host-adapter/lib/content.py` imports on Python 3.9 again (`from __future__ import annotations`).
- Scenario overview counts automatic AI reports both under the new status and on older
  "waiting for source" rows.

### Verification (2026-11-26)

| Scope | Result |
| --- | --- |
| Host adapter | 2124 passed, 17 skipped (governed-HTTP tests excluded: fastmcp 3 in the test env) |
| Guidance / controller / status / v6 | 162 / 184 / 56 / 24 passed |
| Console | 700 passed; TypeScript and production build pass |
| API (full suite, scratch Postgres) | 5606 passed vs 5568 before the sync; every remaining failure also fails before the sync, fails on the running installation's code, or is timing-dependent under parallel load and passes alone |
| Migrations | fresh install and 6.2.0 upgrade both run on a scratch database |
| Release checks | `release-parity.py`, `release-preflight.py`, `verify-package.sh` (secret and personal-data scan) pass |
| Browser | link map, agent memory and overview pages render against a running install |

### Release process

- `scripts/release-parity.py` compares every module with the source an installation runs and fails
  on any unexplained difference. Paths, personal-data patterns and accepted differences stay in a
  local config that is never committed. See `docs/RELEASING.md`.

## 6.2.0 — 2026-11-24

6.2 is a storage-governance and reliability release. Memory that is never
retrieved no longer occupies vector-index space, raw logs stop growing without
bound, and every space saving is reversible. Retrieval got faster and less
repetitive at the same time, because most of what was removed was noise that
competed for top-k slots.

## Highlights

### Storage governance

- **Hot/warm admission tiering (`v6/memory_tiering.py`, daemon job `memory-tiering`, every 10 min).**
  Low-value units (`recall_demoted`, `assistant_unconfirmed`, `fragment_noise`, unconfirmed
  assistant statements) and duplicates move to a *warm* tier: their embedding and graph links
  leave the HNSW index, while text, provenance, keyword/exhaustive search and `read_source`
  keep working. The embedding is kept in `memory_unit_warm`, so `restore <unit_id>` or
  `restore --reason <r>` puts a unit back.
  Duplicates are exact text matches or cosine ≥ 0.98 **and** identical numbers **and** event
  times within one day — the guard exists because "1,180 rows migrated" and "1,280 rows
  migrated" are different facts with near-identical vectors. The representative keeps the
  evidence: `proof_count` is credited and the merged ids are listed in `merged_duplicates`.
- **Half-precision embeddings (migration `f3a4b5c6d7e8`; published as `e2f3a4b5c6d7` in 6.2.0).** `memory_units.embedding` is stored as
  `halfvec`; per-bank HNSW indexes use `halfvec_cosine_ops`. The table and its vector indexes
  shrink by about half with unchanged ranking. The migration is idempotent, skips pgvector < 0.7,
  and can be declined with `EVOLVING_PROFILE_EMBEDDING_STORAGE=vector` (read by the migration
  and by new-bank index creation, so the two never disagree). `downgrade` restores `vector`.
- **Temporal link cap 20 → 10 per unit.** Retrieval's graph spreading reads the top 10 links per
  unit (`per_source_limit=10`); links ranked beyond that were written and never read.
- **Event-log retention (`v6/events_retention.py`, daemon job `events-retention`, daily).**
  `tool_call` / `tool_result` rows of sessions idle for more than 30 days are serialised,
  compressed (zstd, or gzip when the zstd CLI is absent) and stored as one row in
  `ep_events.tool_event_archive`, so ordinary database backups include them. Rows are deleted
  only after a round-trip, row-count and SHA-256 check. User and assistant messages are never
  touched. The job deletes nothing unless the installed events pipeline carries the
  archived-session guard (see *Upgrade*), and `restore <archive_id>` re-inserts the rows.
- **Research workspace expiry fixed.** Reference manifests older than the 7-day read TTL were
  only swept on the `discover` path; the `user_research` path never swept, so dead manifests and
  their lock files accumulated. Both paths now share one sweep.
- **Recall trace slimming (`host-adapter/lib/trace_slim.py`).** Per-recall trace state stores ids
  and scores instead of full candidate text; full traces are kept for the last three recalls per
  session.
- **Storage benchmark (`v6/storage_bench.py`).** Freezes 30 real prompts and 100 known items on the
  first run and reports latency p50/p95, known-item hit@10 and top-10 overlap between runs, so a
  storage change can be judged on the same questions before and after.
- `admin restore` refreshes `memory_units_bm25` only when that materialized view exists
  (retrieval uses `search_vector` / `search_vector_cjk_v1`; the view was never queried).

### MCP adapter reliability

- **Live code reload.** Hosts keep the stdio MCP server alive for days, so a deploy used to leave
  them answering with old code. The adapter now fingerprints its sources and, *before* serving
  each request, re-executes itself in place when the code changed. stdin/stdout survive `exec`;
  the request being served and any buffered input are handed to the new image, so nothing is
  lost and the host connection is kept. A version that does not compile is not loaded.
  Disable with `EP_MCP_LIVE_RELOAD=0`.
- **Failure audit.** Tool failures record `error_kind`, exception type, a bounded traceback and the
  argument *shape* (types only, never values); argument validation errors are returned as
  JSON-RPC `-32602` instead of a generic error.
- **Schema drift audit.** Calls whose arguments violate the advertised `inputSchema` are recorded in
  `audit/mcp-schema-drift.jsonl` (rule and constraint only, never argument values) without being
  rejected, so declared schemas and server-side validation can no longer drift apart silently.
- `user_recall` now declares the `force_deep` / `facets` rule in its schema (`allOf`) instead of
  only enforcing it server-side.

### Preference consistency

- **One retrieval mode for both preference paths.** The prompt Hook hard-coded
  `semantic_recall="local"` while the MCP `user_preference` tool never passed it, so the same
  question could get different candidates depending on the entry point. Both now read
  `preference_semantic_mode()` from the shared guidance settings (default `local`).
- **Preference storage contract.** SQLite triggers reject a non-object `scope` on insert or update
  (`invalid_guidance_scope`) and make an active revision's payload immutable
  (`unit_revision_immutable`); withdrawals with a note remain allowed. `v6/ontology_hygiene.py`
  now writes a new revision instead of editing one in place. This closes the failure where a
  migration replaced structured `scope` objects with strings and readers crashed.

### Console

- Memory constellations share one visual language across facts, experiences, entities,
  multi-dimensional preferences and agent memory. Preferences show dashed region boxes around
  dimensions; region rings appear only in the overview, not when a single dimension or category
  is selected.
- Every graph view pages with **Load more** and states its window plainly
  ("Showing 240 of 13,609 records") instead of the former "current window … indexed total" text.

## Measured effect

One macOS installation, one personal bank of ~75k units, same prompts and known items before and
after (`v6/storage_bench.py`). The before/after includes all 6.2 changes together.

| Measure | Before | After |
| --- | --- | --- |
| `memory_units` table | 885 MB | 525 MB |
| Vector (HNSW) indexes | 146 MB | 69 MB |
| `ep_events.events` | 440 MB | 204 MB (237 MB of tool rows archived as 16.5 MB) |
| Research workspace | 79 MB | 6 MB |
| Trace write per recall | 4.89 MB | 0.91 MB |
| Recall latency p50 / p95 | 0.221 s / 0.354 s | 0.168–0.181 s / 0.286–0.354 s |
| Known-item hit@10 | 84 / 100 | 87 / 100 |
| Exact duplicates in top 10 | 9.7 % | 0.3 % |
| Low-value units in top 10 | 18.3 % | 0 % |

These are one installation's numbers, not a guarantee for other banks; run the benchmark on
your own data before and after upgrading.

## Upgrade

1. Run the API migrations (`f3a4b5c6d7e8` converts embeddings to `halfvec`; on ~75k units it took
   about 13 s, during which the table is locked). Set `EVOLVING_PROFILE_EMBEDDING_STORAGE=vector`
   *before* migrating to keep 32-bit vectors.
2. Restart the scheduler daemon; `memory-tiering` is scheduled only when a bank is configured
   (`EVOLVING_PROFILE_BANK_ID`). Optionally run `python -m v6.memory_tiering backfill --dry-run`,
   then without `--dry-run`, to tier existing memory once.
3. `events-retention` stays inert (`ledger_guard_missing`) unless your installed
   `events/ledger.py` skips rebuilding sessions listed in `ep_events.pruned_tool_sessions`.
   Without that guard a ledger rebuild of an archived session would delete its ledger rows.
4. Already-running MCP adapters from 6.1 do not have live reload yet; reconnect them once.

Rollback: `alembic downgrade e2f3a4b5c6d7` restores `vector`; `python -m v6.memory_tiering restore
--reason low_value` / `--reason duplicate` returns warm units; `python -m v6.events_retention
restore <archive_id>` re-inserts archived events.

## Known limits

- Warm units are not returned by vector recall by design; keyword and exhaustive search and
  `read_source` still find them.
- Links removed from warm units are re-created only by normal link maintenance after `restore`.
- The events pipeline that builds `ep_events` ledgers is installation-specific and not part of this
  package; see step 3 above.
- The governed HTTP MCP tests require fastmcp 2.x; with fastmcp 3 installed they fail before and
  after this release alike.
