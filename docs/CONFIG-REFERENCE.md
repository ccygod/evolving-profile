# EP 7.0 configuration and switch reference

[简体中文](CONFIG-REFERENCE-中文.md) · [Changelog](../CHANGELOG-7.0.md) · [Architecture](ARCHITECTURE-v7.md)

This lists the switches and settings added in 7.0. "Default" means the code default or the value in the shipped config; where your own runtime config lacks a field, the code default applies.
"If turned off" says how the system behaves with the item off. Boolean environment variables accept `1/true/yes/on` as on (modules differ slightly; the module's own description wins).
For what "data-gated", "shadow" and "off by default" mean see the [changelog](../CHANGELOG-7.0.md#怎么读这份日志).

The authority is the code and the shipped config files. The mechanism registry can be checked with:

```bash
python3 host-adapter/mechanism-registry.py list      # every registered mechanism and its switch
python3 host-adapter/mechanism-registry.py check     # switch without entry / entry without switch / expired without review
```

## 1. API process (environment variables, prefix `EVOLVING_PROFILE_API_`; restart the API and background workers after a change)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `MEMORY_SUPERSESSION_ENABLED` | off | Master switch of the supersession chain: the read path hides superseded old values, `include_superseded` / `as_of` work, source-authority annotation, same-source re-import guard, dependency review, append-only consolidation, the supersession decision attached to the consolidation task | Read and write paths match 6.2; supersession marks already written stay in the database but the read path ignores them |
| `MENTAL_MODEL_ENTRIES` | off | Entry-level, paginated mental models (≤ 10,000 characters per page); a refresh gives the model only the related sections in full | Whole-document refresh, documents byte-identical to 6.2; an over-long document can still fail to refresh |
| `RECALL_CJK_BM25` | off | The keyword arm reads the CJK bigram column (Latin text still by word), ranked by length-normalised `ts_rank` | The keyword arm barely matches a whole Chinese sentence (6.2 behaviour) |
| `NATIVE_CJK_BANKS` | empty (= all banks) | Comma-separated banks that use the CJK column; configured in 6.2 but previously read by no code, effective from 7.0 | Banks outside the list do not use the CJK column |
| `RECALL_CJK_BM25_COLUMN` | `search_vector_cjk_v1` | CJK column name (lower-case letters, digits and underscores only); falls back to `search_vector` with a warning when the column is missing | — |
| `RECALL_VALUE_CHANNEL` | off | Typed-value channel: exact match on amounts, dates, versions, percentages and identifiers, a fifth arm in fusion | No value arm |
| `RECALL_VALUE_CHANNEL_LIMIT` | 200 | Candidate cap per fact type for the value arm | — |
| `RECALL_SEMANTIC_EXACT` | off | The semantic arm uses an exact scan instead of the approximate index | Approximate index: worst-case misses, cheaper at large scale |
| `RECALL_STABLE_ORDERING` | **on** | Ties on equal scores are broken by id (SQL, Python sort, fusion, graph-arm budget truncation) | Tie order may vary between runs, so the same query may return different results |
| `RECALL_FUSION_WEIGHTS` | empty (= plain RRF) | Per-arm weights, for example `graph:0.5,value:1`; arm names are limited to `semantic,bm25,graph,temporal,value`; malformed entries are ignored with a warning; weight 0 drops that arm's votes | Back to equal-weight RRF |
| `RECALL_COVERAGE_REPORT` | off | Adds `coverage` to the recall response: total in scope, candidates per arm, saturated arms, truncation points, whether exhaustive | No coverage information |
| `RECALL_ALIAS_EXPANSION` | off | Query-time alias expansion: entity names and aliases mentioned in the query add their other names to the keyword and value arms (`RECALL_ALIAS_MAX_TERMS`, default 12, caps the added terms). Offline net effect on the author's bank was negative; keep off unless you have measured it | No alias expansion |
| `RECALL_QUERY_REWRITE` | off | When the first pass is weak (top semantic score below `RECALL_QUERY_REWRITE_MIN_TOP_SCORE` 0.89, or fewer than `RECALL_QUERY_REWRITE_MIN_AGREEMENT` 1 shared candidate between the semantic and keyword arms, or fewer than `RECALL_QUERY_REWRITE_MIN_CANDIDATES` 5 candidates), ask the model for `RECALL_QUERY_REWRITE_VARIANTS` (3) rewrites and merge them; `RECALL_QUERY_REWRITE_TIMEOUT` 8 seconds, `RECALL_QUERY_REWRITE_DAILY_CALLS` 300 per day per process; any failure just means no variants | No rewriting, no model call |
| `RECALL_POOL_FOLLOWS_BUDGET` | off | With a pass-through reranker the candidate pool follows the caller's token budget instead of the fixed configured size | Fixed pool size |
| `RECALL_EMBEDDING_GUARD` | off | Before retrieval, compare the bank's stamped embedding-model id with the running model; on mismatch skip the dense arms (semantic, graph, temporal) and say so in the response; an unstamped bank is unchanged. Stamping is an explicit operation (`api/tools/stamp_embedding_model.py`) | No check |
| `RECALL_SUFFICIENCY_SIGNAL` | off | Adds `signals.sufficiency` (`sufficient`/`partial`/`insufficient`/`not_applicable`): whether numeric, time and version asks, and each object in a multi-object question, appear in the returned candidates. Annotation only | No signal |
| `RECALL_CROSS_LAYER_CHECK` | off | Adds `signals.cross_layer` for the first 10 results: fact, observation and source text agree (`consistent`), disagree (`conflict`) or only one layer exists (`single_layer`). Annotation only | No signal |
| `EMBEDDING_MODEL_TAG` | empty | Hand-set tag mixed into the embedding-model id, for when the weights change under the same name | — |

Per-call parameters (not switches): `include_superseded` (boolean, default false) and `as_of` (ISO time; a bare date means 23:59:59+08:00 of that day).

## 2. Read-path delivery and injection (`delivery` section of `config/recall-policy.json`, read by host-adapter)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `delivery.mode` | `annotate` in the shipped config; **`legacy` when your config has no `delivery` section** | `annotate`: annotate, do not reject; `legacy`: the relevance gate rejects low-relevance candidates, first page of 6, byte-identical to 6.2 | Set `legacy` to return to 6.2 behaviour |
| `delivery.annotate.max_results` | 60 | Items on the first page in annotate mode | Fewer items, smaller payload, lower expected hit rate (60 → 40 saves about one third of the payload and an estimated hit rate of ~75% → ~59%; an estimate) |
| `delivery.annotate.api_max_tokens` | 6000 | Token budget requested from the API | — |
| `delivery.annotate.char_budget` | 24000 | Whole-packet character budget; when exceeded, each item is squeezed to no less than `min_item_chars`, none is dropped | — |
| `delivery.annotate.preview_chars` | 1200 | Per-item preview length; when too long the key sentence is kept rather than only the start | — |
| `delivery.annotate.min_item_chars` | 240 | Minimum characters kept per item when squeezing | — |
| `delivery.annotate.compact_rows` | `true` in the shipped config | Fields shared by more than half of the rows move to a header `row_defaults`; repeated document ids and project names become short aliases (full names in the header); times keep only the date | Every row repeats all fields; the payload grows by roughly a third |
| `delivery.annotate.low_confidence_preview_chars` | 120 | Low-confidence candidates show only the key sentence around the matched words, up to this many characters (120 was the shortest value that lost no hit on the author's dev group) | Low-confidence candidates use the full `preview_chars` |
| `delivery.model_tiers` | empty array | Override the delivery mode by normalised model id, e.g. `[{"match": "regex", "mode": "legacy"}]`, first match wins | Everything follows `delivery.mode` |
| `delivery.injection.mode` | `annotate` in the shipped config; `legacy` by default | Per-turn injection layout: stable prefix constant across turns, delivered stable blocks de-duplicated, candidate preferences expanded by relevance | `legacy`: the 6.2 injection |
| Env `EVOLVING_PROFILE_RECALL_DELIVERY_MODE` | unset | Temporarily overrides `delivery.mode` (for evaluation A/B) | — |
| Env `EVOLVING_PROFILE_INJECTION_MODE` | unset | Temporarily overrides `delivery.injection.mode` | — |

## 3. Capability tiers (`config/model-tiers.json`; command line `host-adapter/model-tiers.py`)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `delivery.<strong/medium/weak>.annotate.*` | strong 80 items / 36000 chars / preview 1800; medium 60 / 24000 / 1200; weak 30 / 12000 / 800 | Per-tier delivery parameters; keys are named like `delivery.annotate` | **The read path does not yet take its parameters from the tier; every model currently gets the same delivery** |
| `delivery.<tier>.injection.usage_note` | strong `brief` / medium `standard` / weak `stepwise` | Length of the usage note | Same: not yet wired |
| `delivery.<tier>.injection.route_enforcement` | strong `advisory` / medium and weak `required` | Whether the routing advice is a suggestion or a requirement | Same |
| `delivery.<tier>.injection.expand_low_confidence`, `preference_expand_limit`, `preference_pick` | see file | Whether low-confidence candidates are expanded, how many preferences are expanded and how they are picked | Same |
| `defaults.unidentified` / `defaults.unseen` | `medium` | Default tier for an unidentified model and for a never-seen new model | Set `strong` to be more aggressive |
| `known_models` | provisional tiers by model family (`provisional`) | Static initial tier of known models, with the reason in each `basis`; **not backed by leaderboard data, it is the author's family-level judgement** | Remove to put everything on the default tier |
| `overrides` | empty | Manual tier override; beats known models and leaderboard priors, loses to local comparison | — |
| `prior.enabled` | off | Public-leaderboard prior: sets only the initial tier of a never-seen model and raises a "a stronger model appeared" notice; every source URL and format is **unverified**, check the licence before enabling one by one | No leaderboard fetch |
| `review.auto_apply` | off | Whether the local-comparison tier suggestions are written to `calibration.json` automatically | Suggestions only |
| `review.interval_days` | 30 | Regular review interval | — |

## 4. Mechanism registry and sunset (`config/mechanism-registry.json`)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `sunset.review_days` | 90 | Days without a renewal before a `model_workaround` mechanism is suggested for dormancy | — |
| `sunset.auto_dormant` | off | Put a mechanism to sleep automatically on expiry; when off, only a list is produced | List only; nothing is switched off automatically |
| `mechanisms[*]` | 50 entries | One entry each: shortcoming compensated, class, switch location, tiers on by default, last review, expiry | — |

## 5. Preference governance (`switches` in `guidance/preference_governance.json`; env `EP_PREF_<SWITCH_NAME_UPPERCASE>` overrides; `EP_PREF_GOVERNANCE_CONFIG` points at another file)

| Switch | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `review_provider_error_as_unreviewed` | on | A review gateway failure is recorded as "unreviewed" and can be retried, not as "unsupported" | A candidate hit by a gateway failure counts as rejected |
| `review_mode_scored` | off | Scored review (hard evidence condition + three 0–1 scores, pass at ≥ 0.7); turning it on changes the review signature so cached candidates are re-reviewed once (about 0.95M tokens estimated) | The old "all six must be true" review |
| `review_recheck_queue` | on | A rejected candidate is written to a re-check queue with what is missing | No queue |
| `write_guards` | on | Three write guards: one-off never promoted, "for now" never made permanent, inferred preferences need independent signals | New publications skip these three checks |
| `conflict_auto_supersede` | off | Mark the old entry automatically when a conflict resolves to "supersede" (currently **no caller**, not connected to the publication chain) | — |
| `governance_view_fields` | off | Each read result carries a `governance` field (short statement, conditions, exceptions, scope, tier, dimension, evidence strength, ...) | The field is absent |
| `hard_predicates_always` | off | The read result carries a top-level `hard_predicates` ("forget X" and explicit user prohibitions), exempt from relevance filtering | The field is absent |
| `assistant_compensation_filter` | off | Compensation rules for one assistant are shown only to hosts of that assistant family; life-related preferences stay out of coding hosts | Compensation rules are visible to every host |

## 6. Knowledge-base governance (`governance` section of the knowledge-plane `config.json`; absent keys take their defaults)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `route_enabled` | off | Four-branch routing (supersede, parallel, merge, new), merge ledger, aliases, supersession marks | Proposals are written as before |
| `dedupe_enabled` | off | A new-document proposal covered at least `dedupe_containment` (0.9) by an existing document, with length ≥ `dedupe_min_chars` (40), is rejected automatically | No duplicate rejection |
| `signals_enabled` | on | Usage signals (read, corrected, undone) enter the reflection and ledger, read-only | The reflection has no usage signals |
| `reports_enabled` | on | Read-only reports such as zero-result triage come back with the reflection | The reflection lacks those fields |
| `cadence_enabled` | off | Shadow review-cadence list (by volatility high/medium/low/timeless → 30/90/180/365 days) | No list |
| `contradiction_enabled` | off | Incremental contradiction check after a proposal takes effect; also needs `contradiction_model`, otherwise dry-run only; at most `contradiction_max_calls` (20) model calls per scan | No check |

## 7. Flywheel (`flywheel` section of the knowledge-plane `config.json`; absent keys take their defaults)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `card_enabled`, `reports_enabled`, `sunset_list_enabled`, `resident_list_enabled` | on | Rule-card field reading and validation and read-only reports, the sunset list, the "no comparison on record" list | Those reports are not produced |
| `replay_snapshot_enabled` | on | Replay results carry a frozen snapshot and a three-state reading (fields only; the verdict is unchanged) | Replay results lack those fields |
| `replay_runs` | 3 | Runs per case for a patch comparison | — |
| `gate_enabled` | off | Mechanical veto before a rule revision is merged; when off it still runs and attaches the result to the evidence, but does not block | Never blocks |
| `gate_rule_budget` / `gate_run_tests` / `gate_separation_enabled` | 40 / off / off | Live-entry cap per document; whether to run related tests; "diagnose, draft and audit separated" (decided not to do, switch only) | — |
| `batch_enabled`, `batch_min_signals`, `batch_max_signals`, `cooldown_days` | off, 5, 10, 7 | Batch before editing: no revision suggestion until the batch is large enough | One edit per signal |
| `structural_review_patches`, `structural_review_window_days` | 3, 30 | Patch count within the window at which a structural review is suggested | — |
| `auto_dormant_enabled`, `sunset_days` | off, 90 | Automatic dormancy on expiry (only emits the new state to write back; never writes a file itself) | List only |
| `discover_enabled`, `discover_reask_hours` | off, 48 | Nightly self-discovery (shadow) | No output |
| `inject_audit_enabled` | off | Defect-injection check-up (shadow) | No output |
| `judge_deterministic_first`, `judge_exclude_executor_family`, `judge_rotation_days`, `judge_candidates` | on, on, 7, `["codex-default"]` | Judge discipline: deterministic checks first, judge from a different family than the executor, rotated periodically | — |
| `niche_profile_enabled`, `coalition_prune_enabled` | off | Switches only; turning them on does nothing | — |

## 8. Utility loop (`config/utility.json`)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `replay.nightly_max_turns` / `replay.nightly_max_tokens` | 12 / 400,000 | Nightly replay turns and token cap (summed from expected values, then checked again against actual use at run time) | — |
| `replay.high_leverage_fraction` / `replay.control_fraction` | 0.12 / 0.05 | Share of high-leverage turns and of random controls | — |
| `replay.first_delivery_leverage` | off | Count "a memory's first delivery" as a high-leverage turn; the receipts are too short to tell them apart | — |
| `judge.require_different_family` / `judge.swap_positions` | on / on | The judge must be a different model family from the executor; A/B swapped and judged twice | — |
| `demotion.suggest_enabled` / `demotion.apply_enabled` | on / off | Demotion suggestion list / actually demote (thresholds: ≥ 5 samples, cumulative ≤ -4) | No demotion is applied |
| `thompson_ranking.enabled` (K5) | off | Posterior-sampling ranking with at most 1 exploration slot per turn; also needs `gate_open` and ≥ 3 samples per memory | Ranking unchanged |
| `policy_router.enabled` (K7) | off | Policy routing; records only "what it would have picked" in shadow; needs ≥ 200 shadow decisions and a win over the fixed policy | No routing |
| `arbiter.enabled` (K8) | off | Local tree-model arbiter; training is allowed only with ≥ 500 labels | Not used |
| Env `EP_UTILITY_REPLAY_BASE_URL` / `_API_KEY` / `_MODEL`, `EP_UTILITY_JUDGE_BASE_URL` / `_API_KEY` / `_MODEL` | unset | Model endpoints for replay and judging, read only from the environment, never stored in the repository | `run --execute` cannot run |

## 9. Memory-side evaluation and gate

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `protected_paths` in `config/eval-gate.json` | see file | A commit touching these paths must pass the gate | Empty means nothing is blocked |
| `insufficient_evidence` in `eval-gate.json` | `warn` | Warn only when evidence is insufficient; `block` rejects | — |
| Env `EP_EVAL_AS_OF` | `native` | `native`: pass a question's `as_of` straight to the read path; `post_filter`: the old way, filter by time after retrieval | — |
| Env `EP_SYNTHETIC_TYPE` | set to `eval` by the evaluation process | Marks the traffic as test or evaluation traffic so downstream does not treat it as real user traffic | — |
| Env `EP_EVAL_GATE_PYTHON`, `EP_EVAL_GATE_ARGS` | `python3`, empty | Interpreter and extra arguments used by the commit-hook sample | — |
| Env `EVOLVING_PROFILE_TURN_TRACE` | on (`1`) | Write the turn trace; `0` turns it off | No trace, so the utility loop and passive statistics have no data |
| Env `EVOLVING_PROFILE_TURN_TRACE_ROOT` | `<state root>/audit/turn-traces` | Trace directory | — |

## 10. Episode summaries and proactive memory (`events/`, environment variables)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EP_EPISODE_SIX_COLUMN` | 0 | Session-level summaries use six-column generation and incremental update | The old summary path, unchanged |
| `EP_FORWARD_INTENTS` | 0 | Forward-intent extraction and due-intent retrieval (also needs `events/ddl/002_forward_intents.sql`) | No extraction; `due_intents` returns empty |
| `EP_PROACTIVE_MODE` | `off` | `off` neither judges nor writes; `shadow` records only; `live` may deliver | No judging |
| `EP_PROACTIVE_INTERRUPT` | 0 | Strong interruption (also needs mode `live`), otherwise downgraded to a light briefing | No interruption |
| `EP_PROACTIVE_COOLDOWN_H` / `EP_PROACTIVE_LOG` | 6 / `<state root>/proactive/decisions.jsonl` | Cool-down hours per key / decision-log path | — |
| `EP_HANDOFF_MAX_CHARS` | 1200 | Handoff-card length cap; prohibitions are never truncated | — |
| `EP_SUMMARY_ROOT` | `<state root>/summaries` | Root where the handoff card looks up summaries | — |

## 11. Process memory (host-adapter, environment variables)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO` | **on** (`1`) | Memoised relevance classification for `agent_recall`; output byte-identical | `0`/`false`/`off`/`no` returns to the old behaviour, about 2.5× slower per call |
| `EVOLVING_PROFILE_PROCESS_DISTILL_GATE` | 0 | Distillation gate: at least two independent instances, a failure-to-success contrast, surprise | Module implemented, **not yet wired into the read or write path** |
| `EVOLVING_PROFILE_PROCESS_LOAD_POLICY` | 0 | Load by moment: success experience at task start, troubleshooting experience only when the matching fault appears | Same, not wired |
| `EVOLVING_PROFILE_PROCESS_LAYER_FIELDS` | 0 | New skills are written with `layer`, `skill_lineage`, `skill_version`, `supersedes` | Same, not wired |
| `EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER` | 0 | Whether the read path calls conflict resolution (current instruction > safety and forgetting > environment truth > skill and preference > background) | Same, not wired |

## 12. Operations and reliability

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_TZ` | `Asia/Shanghai` | EP day-boundary time zone (today/this week, budget day cut, injected time) | Another zone moves the "today" boundary; launchd schedules still follow the system zone |
| `EVOLVING_PROFILE_OFFLEDGER_PAUSE_TIERS` | `downgrade,hard_cap` | Budget tiers at which a background model call is refused (`BudgetPaused`, exit code 75) | Removing a tier stops refusing background calls at that tier |
| `EVOLVING_PROFILE_OFFLEDGER_LLM_USAGE` | `<state root>/state/offledger-llm-usage.jsonl` | Usage log of off-process model calls; the API adds it to the same daily total | — |
| `EVOLVING_PROFILE_LLM_PRIORITY_DIR` | `<state root>/state/llm-priority` | Directory of in-flight foreground markers, which background calls yield to | — |
| Daily budget tiers (API settings `warn_tokens`, `downgrade_tokens`, `hard_cap_tokens`) | code defaults 8M, 15M, 25M tokens | Daily background-token guard rails | — |
| `EVOLVING_PROFILE_GUIDANCE_RUN_SECONDS` | 500 | Time budget of one guidance-worker run | — |
| `EVOLVING_PROFILE_PUBLISH_RUN_SECONDS` | 240 | Time budget of the preference-publication review; timeout exits 79, a budget refusal exits 75, every paid review is kept | — |
| `EVOLVING_PROFILE_GUIDANCE_KEEP_RUN_FILES` | unset | `1` keeps the large files a worker run produces (by default they are removed when a run ends) | — |
| `EVOLVING_PROFILE_SOURCE_MAP_CACHE`, `EVOLVING_PROFILE_SOURCE_MAP_CACHE_SECONDS` | unset, 3600 | Path and lifetime of the source-memory cache reused by observation rebuild | Every run fetches every source again |
| `EVOLVING_PROFILE_OBSERVATION_RESULT_CACHE` | `<state root>/guidance-v1/observation-result-cache.json` | Observation-rebuild result cache | — |
| `EVOLVING_PROFILE_HOST_ID`, `EVOLVING_PROFILE_MODEL_ID` | unset | Explicit host and model identifiers; when unidentifiable, `unidentified:<entry name>` is recorded | — |

## 13. Database migrations

| File | Required? | Notes |
| --- | --- | --- |
| `api/evolving_profile_api/alembic/versions/a7c1d2e3f4b5_supersession_columns_in_alembic.py` | Recommended; a no-op on a database that already has the supersession columns | Brings the supersession columns that 6.2.3 added with a stand-alone SQL script into the alembic chain; idempotent; the downgrade is a no-op |
| `events/ddl/002_forward_intents.sql` | Only when `EP_FORWARD_INTENTS` is enabled | Forward-intent tables |
| `events/ddl/003_proactive_decisions.sql` | Only when proactive decisions are logged to the database (optional) | Default is an append-only file |

## 14. Tool surface, host identity and release tooling

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_TOOL_SURFACE_MODE` | unset (= `legacy`) | Which MCP tool list the host sees: `legacy` (the original tools), `both` (old and new, old descriptions point at the new entries), `facade` (the four entries `ep_find`, `ep_read`, `ep_status`, `ep_write` plus the unmapped write tools). Old names stay callable in every mode. Precedence: this variable > the host's value in `tool-surface.json` > its `default` > `legacy`; an invalid value falls back to `legacy` | `legacy`: the original tool list |
| `EVOLVING_PROFILE_TOOL_SURFACE_CONFIG` | `tool-surface.json` in the state root | Path of the per-host surface file, e.g. `{"default": "legacy", "hosts": {"codex": "both"}}` | — |
| `EVOLVING_PROFILE_TOOL_ROUTER_MODE` | `auto` | `auto`: the internal router decides which kinds of memory `ep_find` queries; `all`: no decision, query all five main kinds | — |
| `EVOLVING_PROFILE_POST_COMPACT`, `EVOLVING_PROFILE_COMPACT_SEQ` | set by the Claude bridge | Set to `1` and an increasing number for the first prompt after a compaction; the read path can use them to attach a handoff card | Not set: no post-compaction signal |
| `EVOLVING_PROFILE_AGENT_NAME` | unset | Names the calling agent for attribution only (it does not bind a host namespace) | Attribution falls back to `unidentified:<entry>` |
| `config/trace-retention.json` (state root, optional) | built-in defaults | Overrides of the retention policy of `scripts/ep-trace-lifecycle.py`: turn traces are compressed (never deleted) after 180 days; evaluation results are kept; worker-run archives older than 90 days are only listed as deletion candidates unless `--enable-delete` is passed | Defaults apply |
| `benchmarks/run_7_0.py` | dry-run | Prints commands, API switch combination and estimated tokens; runs only with `--execute --budget-tokens N --api-started-with COMBO`, one combination at a time, against a separate API instance | Nothing runs |
