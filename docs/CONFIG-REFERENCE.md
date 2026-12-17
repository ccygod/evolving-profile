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
| `MENTAL_MODEL_ENTRIES` | off | Entry-level, paginated mental models (≤ 10,000 characters per page); a refresh gives the model only the related sections in full. Prerequisite: run `api/tools/mental_model_paginate.py` once (dry-run first; `--apply --backup FILE --expect-db …` rewrites the structure, `--restore FILE` undoes it) | Whole-document refresh, documents byte-identical to 6.2; an over-long document can still fail to refresh |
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
| `RECALL_EMBEDDING_GUARD` | off | Before retrieval, compare the bank's stamped embedding-model id with the running model; on mismatch skip the dense arms (semantic, graph, temporal) and say so in the response (`signals.embedding_model`); an unstamped bank is unchanged. Prerequisite: stamp the bank first with `api/tools/stamp_embedding_model.py` (dry-run by default; `--apply --expect-db` writes, and the stamp is removable from the bank config) | No check |
| `RECALL_SUFFICIENCY_SIGNAL` | off | Adds `signals.sufficiency` (`sufficient`/`partial`/`insufficient`/`not_applicable`): whether numeric, time and version asks, and each object in a multi-object question, appear in the returned candidates. Annotation only. **Nothing in the shipped host-adapter reads this field yet**, so turning it on changes the response but not what the model is shown | No signal |
| `RECALL_CROSS_LAYER_CHECK` | off | Adds `signals.cross_layer` for the first 10 results: fact, observation and source text agree (`consistent`), disagree (`conflict`) or only one layer exists (`single_layer`). Annotation only, with extra SQL per request; like the sufficiency signal, **not yet read by the host-adapter** | No signal |
| `EMBEDDING_MODEL_TAG` | empty | Hand-set tag mixed into the embedding-model id, for when the weights change under the same name | — |
| `RETAIN_EMBEDDING_GUARD` | off | Write-side twin of `RECALL_EMBEDDING_GUARD`: when the bank is stamped with an embedding model different from the running one, new memories are stored **without** a vector (tagged `ep_embedding_skipped=model_mismatch` so a rebuild can find them) and the vector-to-vector semantic links are skipped; keyword arms, entity links and source read-back still work. Prerequisite: stamp the bank (`api/tools/stamp_embedding_model.py --bank-id … --apply --expect-db …`); an unstamped bank is unchanged | Vectors are always written, whatever the stamp says |
| `DERIVED_LIFECYCLE_FILTER` | off | Memory lists, the graph, node counts and per-document observation counts hide retired observations (superseded or retracted) by default; a request brings them back with `include_superseded=true`. Raw facts and lookups by id are never filtered. Prerequisite: enable it **together with** `MEMORY_SUPERSESSION_ENABLED` (with only the supersession switch on, retracted observations stay visible in lists while the scope counts already hide them), and make every caller that needs history pass `include_superseded=true` (the controller's observation timeline and anchor read-back already do; a console built before 7.0 does not) | Retired observations show as if current again |
| `REFLECT_MM_PAGED` | off | When a mental model is longer than one page, the reflect tool `search_mental_models` returns a table of contents (one summary line per page) plus the best-matching pages; the model then asks for a page; `full=true` still returns the whole document. No prerequisite; most useful together with `MENTAL_MODEL_ENTRIES` | The whole document is returned |
| `WARM_KEEP_COLD` | **on** | A defect fix for the warm tier: a consolidation update of a warm observation no longer writes a fresh vector back into the main table (which turned it hot again while its warm record stayed); the new vector goes to the warm copy. A no-op for units that are not warm. Pair it with the migration `b8d2e4f6a1c3`, whose foreign key removes orphaned warm records | Old behaviour (residual vectors) |
| `LLM_SAMPLING_TABLE`, `LLM_NO_TEMPERATURE_MODELS` | on; `*claude-haiku-5*` | Per-model sampling table: models whose id matches one of the comma-separated glob patterns are called **without** `temperature` (a model family that rejected the parameter used to fail a whole consolidation run). An empty pattern list turns the table off; `LLM_SAMPLING_TABLE=0` disables the mechanism | The parameter is sent to every model |
| `SUPERSESSION_CHAIN` | on | Only matters with supersession on. When a new value would replace a record that is already superseded, the chain is followed to its current end instead of leaving a branch | Old single-step behaviour |
| `SUPERSESSION_HONEST_ACTION` | on | Only matters with supersession on. When the model's verdict is "supersede" but nothing was written (a guard refused it), the decision record says what was actually done instead of repeating the intended verdict | Records show the intended verdict |
| `HOST_ATTRIBUTION` | on | Reads the request headers `X-EP-Host` and `X-EP-Host-Model` (letters, digits and `._:/@+-` only, at most 120 characters) and writes `host_id` / `host_model_id` into `llm_requests.metadata`; asynchronous tasks carry the origin of the request that started them (tasks with no request behind them are tagged `background:<task type>`); adds the read-only `GET …/llm-requests/by-host`. Prerequisite: the calling side has to send the headers (the shipped host-adapter and controller do) | No attribution metadata |
| `AUDIT_SYNTHETIC_MARK` | on | The request header `X-EP-Synthetic: eval` or `hook_probe` adds `synthetic` to the audit row and the LLM-trace row (the request itself runs normally); the audit list endpoints accept `synthetic=exclude\|only`. Other header values are ignored | Test traffic is indistinguishable from real traffic in the audit |
| `TRANSFER_LIFECYCLE` | on | Bank export / import carries the supersession chain, the warm tier, the retired-memory archive and the claim tombstones (archive format v2); see [Export and import](DEPLOYMENT.md#export-import-and-backup) | Export writes the v1 layout and import ignores lifecycle fields |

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
| `delivery.<strong/medium/weak>.annotate.*` | strong 80 items / 36000 chars / preview 1800; medium 60 / 24000 / 1200; weak 30 / 12000 / 800 | Per-tier delivery parameters; keys are named like `delivery.annotate`. **Since 7.0 the read path can take them from the tier, but only when `EVOLVING_PROFILE_MODEL_TIER_DELIVERY` is on (default off, see section 15); with it off every model gets the medium (= current `annotate`) values** | Every model gets the same delivery |
| `delivery.<tier>.injection.usage_note` | strong `brief` / medium `standard` / weak `stepwise` | Length of the usage note | Same: followed only with the tier switch on |
| `delivery.<tier>.injection.route_enforcement` | strong `advisory` / medium and weak `required` | Whether the routing advice is a suggestion or a requirement | Same: followed only with the tier switch on |
| `delivery.<tier>.injection.expand_low_confidence`, `preference_expand_limit`, `preference_pick` | see file | Whether low-confidence candidates are expanded, how many preferences are expanded and how they are picked | Same: followed only with the tier switch on. The weak tier's retrieval parameters were set equal to the medium tier's, because shrinking retrieval for a weak model lost hits on the author's question bank; only presentation differs |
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
| `mechanisms[*]` | 71 entries in this release | One entry each: shortcoming compensated, class, switch location, tiers on by default, last review, expiry | — |

## 5. Preference governance (`switches` in `guidance/preference_governance.json`; env `EP_PREF_<SWITCH_NAME_UPPERCASE>` overrides; `EP_PREF_GOVERNANCE_CONFIG` points at another file)

| Switch | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `review_provider_error_as_unreviewed` | on | A review gateway failure is recorded as "unreviewed" and can be retried, not as "unsupported" | A candidate hit by a gateway failure counts as rejected |
| `review_mode_scored` | off | Scored review (hard evidence condition + three 0–1 scores, pass at ≥ 0.7); turning it on changes the review signature so cached candidates are re-reviewed once (about 0.95M tokens estimated) | The old "all six must be true" review |
| `review_recheck_queue` | on | A rejected candidate is written to a re-check queue with what is missing | No queue |
| `write_guards` | on | Three write guards: one-off never promoted, "for now" never made permanent, inferred preferences need independent signals | New publications skip these three checks |
| `conflict_auto_supersede` | off | Execute a "supersede" verdict of the conflict pairing (below): the old entry's audit state becomes `superseded` (text untouched, reversible). Only has an effect when `conflict_pairing` is on; with this off a "supersede" verdict is downgraded to "pending" and logged as such | Supersede verdicts wait as pending |
| `governance_view_fields` | off | Each read result carries a `governance` field (short statement, conditions, exceptions, scope, tier, dimension, evidence strength, ...) | The field is absent |
| `hard_predicates_always` | off | The read result carries a top-level `hard_predicates` ("forget X" and explicit user prohibitions), exempt from relevance filtering | The field is absent |
| `assistant_compensation_filter` | off | Compensation rules for one assistant are shown only to hosts of that assistant family; life-related preferences stay out of coding hosts | Compensation rules are visible to every host |
| `conflict_pairing` | off | When a new candidate is published, pre-screen it against live preferences (same dimension, overlapping scope, at least `conflicts.min_shared_terms` (3) shared content words, opposite direction); only pairs that pass the screen go to the model (at most `max_pairs_per_candidate` (5) per candidate) for one of `no_conflict` / `coexist` / `supersede` / `pending`. Coexist adds the missing condition to both entries, pending flags both and queues the pair for re-check. Prerequisite: a model entry reachable through the unified call entry and background budget; on budget exhaustion the candidate is deferred, never published with an unjudged conflict. Every landing is written to `guidance-v1/preference-conflicts/decisions.jsonl` for rollback | No pairing; candidates are published as before |
| `signal_evidence_merge` | **on** | At publication, look up outcome signals (corrections, re-asks, re-edits…) of the sessions behind the sources in the signal table (read-only) and write the type, counts and weights into `confidence_inputs.outcome_signals` (`effect_on_verdict: none`: it never changes pass/fail). A missing, locked or unmatched signal table leaves everything as it was | No signal evidence on new publications |
| `signal_affects_promotion` | off | Let those outcome signals count in the situational-to-stable promotion score (see `--step promote` below). Needs `signal_evidence_merge` | Promotion uses the user's own words only |

Other preference settings (same file): `review.min_user_authored` (default **0.5**; in scored review a candidate whose `user_authored` score is below it fails even if the weighted total passes; `0` removes the floor), `review.pass_line` 0.7, `review.min_publish_sources` 2, and `statement_patterns` (the vocabulary of the write guards: temporary, enduring and one-off phrases, plus `negation_prefixes` / `negation_window_chars`, so that "not forever, only this time" is not read as enduring; an empty `negation_prefixes` turns the negation check off).

Batch steps of `guidance/preference_backfill.py` (all dry-run by default, `--apply` writes, every batch has a journal appended and fsynced per record and can be undone with `--rollback <batch>`; add `--step` to choose): `scope` (fill scope fields; `--with-model` for the part rules cannot decide), `adjudicate` (pending re-check entries), `classify` (re-classify the dimension, 8 classes), `promote` (promote situational entries that now have enough independent evidence), `rereview` (sample re-review of past candidates; add `--with-model` to actually send, otherwise it only prints structure and a token estimate). Read-only tools: `preference_effectiveness.py` (per preference: how often a correction followed its injection, with the always-on ones flagged as having no control turns), `preference_signals.py`.

## 6. Knowledge-base governance (`governance` section of the knowledge-plane `config.json`; absent keys take their defaults)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `route_enabled` | off | Four-branch routing (supersede, parallel, merge, new), merge ledger, aliases, supersession marks | Proposals are written as before |
| `dedupe_enabled` | off | A new-document proposal covered at least `dedupe_containment` (0.9) by an existing document, with length ≥ `dedupe_min_chars` (40), is rejected automatically. A **merge** proposal is judged by its added sentences (those of the revised text that are absent from the target, compared line by line; a sentence counts as already known when at least `dedupe_sentence_containment` (0.8) of its 4-character pieces occur in one line): a revision with deletions or rewrites passes; no added sentence means an empty revision; added sentences that all exist in other live documents mean a pure duplicate; one genuinely new sentence passes. A rejection says which document and section it duplicates | No duplicate rejection |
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
| `known_failing_anchors`, `known_failing_anchors_max` in `eval-gate.json` | see file; 5 | Anchor questions known to fail for a long time; each entry needs an `id`, a `registered` date and a `reason`, more than the maximum is a configuration error. A listed anchor that also failed in the last baseline only warns (and warns "can be removed" when it passes); an anchor **not** on the list that fails, a listed anchor that passed in the baseline and now fails, or no baseline at all, still blocks | An empty list: every failing anchor blocks |
| Env `EP_EVAL_AS_OF` | `native` | `native`: pass a question's `as_of` straight to the read path; `post_filter`: the old way, filter by time after retrieval | — |
| Env `EP_SYNTHETIC_TYPE` | set to `eval` by the evaluation process | Marks the traffic as test or evaluation traffic so downstream does not treat it as real user traffic | — |
| Env `EP_EVAL_GATE_PYTHON`, `EP_EVAL_GATE_ARGS` | `python3`, empty | Interpreter and extra arguments used by the commit-hook sample | — |
| Env `EVOLVING_PROFILE_TURN_TRACE` | on (`1`) | Write the turn trace; `0` turns it off | No trace, so the utility loop and passive statistics have no data |
| Env `EVOLVING_PROFILE_TURN_TRACE_ROOT` | `<state root>/audit/turn-traces` | Trace directory | — |

## 10. Episode summaries and proactive memory (`events/`, environment variables)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EP_EPISODE_SIX_COLUMN` | 0 | Session-level summaries use six-column generation and incremental update | The old summary path, unchanged |
| `EP_FORWARD_INTENTS` | 0 | Forward-intent extraction after a session summary is written (deterministic: only plans that carry a time phrase in the user's own words) and the due-intent lookup `intents.due_for`. Storage is an append-only file by default; the database tables (`events/ddl/002_forward_intents.sql`) are needed only with `EP_FORWARD_INTENTS_STORE=db`. **The shipped read path does not call `due_for` yet**, so intents are collected but not surfaced to the model | No extraction; `due_for` returns empty |
| `EP_FORWARD_INTENTS_LLM` | 0 | After the summary, run one more model call to extract plans that have no time phrase (event-triggered ones such as "after the tests pass"); tokens are counted in the same run budget. Needs `EP_FORWARD_INTENTS` | Only the deterministic extraction |
| `EP_FORWARD_INTENTS_STORE`, `EP_FORWARD_INTENTS_FILE` | `file`, `<state root>/intents/forward-intents.jsonl` | `file`: append-only jsonl, no tables; `db`: the DDL-backed store | — |
| `EP_EPISODE_ROLLUP`, `EP_EPISODE_ROLLUP_LLM` | 0, 0 | After session-level summaries, recompute the affected day, week and project summaries deterministically from the six-column fields (idempotent by input hash; old-format summaries can only be rolled up in a degraded form). `_LLM` adds an optional model step that merges different wordings of one thing across sessions | No roll-up |
| `EP_HANDOFF_RAW_FALLBACK` | **1** | When a session has no summary, build a minimal handoff card from the raw events (deterministic, no model call, marked degraded, about 1.5 s hard limit); `0` returns "not found" as before | No card without a summary |
| `EP_SCHEDULE_STATE_DIR` | `<state root>/state/summarize-schedule/` | State of the summary scheduler (`seen.json`, `runs.jsonl`, locks); a dry-run creates nothing | — |
| `EP_PROACTIVE_MODE` | `off` | `off` neither judges nor writes; `shadow` records only; `live` may deliver | No judging |
| `EP_PROACTIVE_INTERRUPT` | 0 | Strong interruption (also needs mode `live`), otherwise downgraded to a light briefing | No interruption |
| `EP_PROACTIVE_COOLDOWN_H` / `EP_PROACTIVE_LOG` | 6 / `<state root>/proactive/decisions.jsonl` | Cool-down hours per key / decision-log path | — |
| `EP_HANDOFF_MAX_CHARS` | 1200 | Handoff-card length cap; prohibitions are never truncated | — |
| `EP_SUMMARY_ROOT` | `<state root>/summaries` | Root where the handoff card looks up summaries | — |

## 11. Process memory (host-adapter, environment variables)

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_PROCESS_RELEVANCE_MEMO` | **on** (`1`) | Memoised relevance classification for `agent_recall`; output byte-identical | `0`/`false`/`off`/`no` returns to the old behaviour, about 2.5× slower per call |
| `EVOLVING_PROFILE_PROCESS_DISTILL_GATE` | 0 | Distillation gate on `promote_skill`: at least two independent instances (distinct sessions), a failure-to-success contrast, surprise. A candidate that does not pass is **not** promoted (the call returns `held_by_distill_gate` with the reasons), its sources stay where they are, and every verdict is appended to `<store>.distill-gate.jsonl`. Prerequisite: without a surprise judge the gate keeps everything in the intermediate layer, so set `EVOLVING_PROFILE_PROCESS_DISTILL_SURPRISE=off` (default `required`) to use the instance and contrast tests alone; and note that the contrast test needs write-side pairs of a failing receipt followed by an independently verified pass, which most existing records lack, so expect few or no promotions until that data exists | Skills are promoted as before |
| `EVOLVING_PROFILE_PROCESS_DISTILL_PAIR_TIERS` | `strict` | Which failure-to-success pairs count as contrast evidence: `strict` (same session, an independently verified success after the failure), `tool` (the same tool succeeded within an hour), `tool_weak` (generic execution tools whose two records cannot be shown to be the same thing); comma-separated | Only `strict` pairs count |
| `EVOLVING_PROFILE_PROCESS_LOAD_POLICY` | 0 | In the `agent_recall` / `agent_research` results: at task start only success experience is offered; in a recover/diagnose phase, troubleshooting experience is picked by the failure signature, and the count of rows left out is reported | Results unchanged, byte for byte |
| `EVOLVING_PROFILE_PROCESS_LAYER_FIELDS` | 0 | New skills and patterns are written with `layer`, `skill_lineage`, `skill_version`, `supersedes`; the previous version is kept untouched and `rollback_to_version` marks later versions `rolled_back` (never deletes; idempotent). There is no tool-level entry for the rollback yet | No version fields |
| `EVOLVING_PROFILE_PROCESS_CONFLICT_ORDER` | 0 | Attaches the conflict-resolution order (current instruction > safety and forgetting > environment truth > skill and preference > background) and a `source_class` to the process-experience prompt pack. The function that actually resolves a set of claims exists but the read path does not call it | No order note |
| `EVOLVING_PROFILE_PROCESS_JOURNAL` | 0 | Appends new process records to `records.journal.jsonl` instead of rewriting the whole `records.json` on every tool call (one write drops from seconds on a large store to well under a millisecond). Reads merge the journal and the base file; the journal is folded back into `records.json` when it passes 8 MiB (`EVOLVING_PROFILE_PROCESS_JOURNAL_COMPACT_BYTES`), on `host-adapter/process-journal.py compact` and on any whole-store write. Prerequisites: schedule `process-journal.py compact` nightly; run it before any script that reads `records.json` directly; back up the journal together with the base file; older code that does not know the journal sees only the base | Records are written to `records.json` as before; an existing journal is still read and folded back at the next whole write |
| `EVOLVING_PROFILE_PROCESS_TMP_SWEEP` (`…_AGE_S`, 3600) | **on** | A crash can leave a half-written `process-memory-*.tmp`; temporary files older than an hour that no process holds open are **moved** (never deleted) to `quarantine-tmp/`, which keeps at most 5 files for at most 7 days | Stale temporary files stay where they are |
| `EVOLVING_PROFILE_PROCESS_SEARCH_VIEW` | 0 | Builds a derived sqlite view beside `records.json` that leaves raw tool receipts out of the retrieval surface (the originals stay in `records.json` and remain readable by pointer) and serves `agent_recall`; with `EVOLVING_PROFILE_PROCESS_PRERANK` (default 0) also reorders within a tier by term rarity. The view is a derived artifact: rebuild it with `process-search-view.py build` after a restore | Retrieval reads the full store |
| `EVOLVING_PROFILE_PROCESS_TRUST_ROUTING` | 0 | `record_trajectory` / `record_process_observation` put records from untrusted origins (web text, third-party messages, assistant self-reports, unverified tool output) into `records.untrusted.json`; default retrieval sees only the trusted store; `confirm_untrusted` promotes a record only with independent verification evidence | Everything goes to the trusted store |
| `EVOLVING_PROFILE_PROCESS_STAGED_WRITES` | 0 | A staging log (`process_staging`) whose commit goes through the merged read and the whole-store write; **not connected to the default write path**, so turning it on changes nothing by itself | — |
| `EVOLVING_PROFILE_CONTEXT_INDEX_CACHE` | **on** | `read_context_index_cached` keeps up to 8 parsed context indexes in memory, keyed by (mtime, size, inode), dropped after 5 idle minutes; files over 512 MB are not cached. The context navigation uses it; the controller's scenario follow-up does not call it in this release. A large index costs roughly a gigabyte of resident memory while cached | Every read parses the file |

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
| `EVOLVING_PROFILE_RETAIN_FAILED_QUEUE` | **on** | When a retain submission fails in `retention_worker.py` or `retain.py`, a replayable copy of the payload is queued under `<state root>/retain-failed/pending/` (directory mode 700, files 600; one entry per bank + document + dedupe key, so repeats only count attempts). Replay with `scripts/retain_failed_queue.py list \| replay [--apply] \| abandon \| status`; replay first asks the API whether the operation already completed and only re-sends on a 404. Prerequisite: the module is installed in the state `bin` directory (without it the queue is skipped silently) | No queue; a failed submission is retried by the existing retention queue only |
| `EVOLVING_PROFILE_SPOT_CHECK` | off | Enables `scripts/ep-spot-check.py` (stratified random sample of recent turns for your own yes/no judgement: good, irrelevant, harmful, missed). Without the variable the tool exits 3 and reads nothing | Tool refuses to run |
| `EVOLVING_PROFILE_RANDOM_AUDIT` | off | Lets `scripts/ep-random-audit.py plan --apply` append a hash-selected 5 % of high-confidence candidates (score ≥ 0.8) to an audit queue that holds ids and the confidence basis, never candidate text; without `--apply` the tool only reports. Does not touch the read path | Report only |
| `EP_STATUS_PROJECTION_TEXT`, `EP_STATUS_PROJECTION_MAX_BYTES` | `on`, 98304 | The status service's 7.0 projections show a truncated one-line text per item; `off` leaves ids only. Each projection is capped (halving the longest list and setting `truncated: true`) | Ids only |

## 13. Database migrations

| File | Required? | Notes |
| --- | --- | --- |
| `api/evolving_profile_api/alembic/versions/a7c1d2e3f4b5_supersession_columns_in_alembic.py` | Recommended; a no-op on a database that already has the supersession columns | Brings the supersession columns that 6.2.3 added with a stand-alone SQL script into the alembic chain; idempotent; the downgrade is a no-op |
| `api/evolving_profile_api/alembic/versions/b8d2e4f6a1c3_memory_unit_warm_in_alembic.py` | Recommended; idempotent | Brings the warm-tier table into the alembic chain (created only when absent) and adds `memory_unit_warm.unit_id → memory_units.id ON DELETE CASCADE` as `NOT VALID`, so new deletes cascade while rows that are already orphaned are tolerated until `api/tools/clean_warm_tier.py --apply` has marked them. Downgrade drops only the constraint, never the table. Requires `a7c1d2e3f4b5` first |
| `events/ddl/002_forward_intents.sql` | Only with `EP_FORWARD_INTENTS` **and** `EP_FORWARD_INTENTS_STORE=db` | Forward-intent tables; not idempotent (a second run fails with "already exists" and rolls back whole); undo with `DROP TABLE` on the three tables |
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

## 15. Read-path wiring: host limit, tiers, post-compaction handoff (environment variables of the hook / MCP processes)

These were implemented in the first 7.0 lines and connected to the read path later. Hooks start a fresh process each time, so a change applies at the next turn; the MCP adapter picks it up when the host reconnects.

| Name | Default | What it does | If turned off |
| --- | --- | --- | --- |
| `EVOLVING_PROFILE_HOST_FIT_DEGRADE` | **on** | When one turn's injection would exceed the host's limit, shrink it in a fixed order instead of letting the host truncate it blindly: already-delivered stable blocks become one-line markers, then the older four compression steps, then task-state values, low-confidence previews (down to the key sentence), preferences listed by id only, fewer candidates (lowest confidence first), and only last a hard cut at a line boundary. The binding header, the handoff card and the routing tail are never dropped, and a closing line says how many candidates were not expanded and can be read with a tool. The limit comes from `limits.inline_context_chars` in `config/host-capabilities.v1.json` (or a built-in table); the result is guaranteed not to exceed it | The older four steps only (no guarantee of staying under the limit) |
| `EVOLVING_PROFILE_HOST_FIT_UNKNOWN_LIMIT` | 9000 | Character limit assumed for a host whose limit is not in the capability matrix. **This is a default-on behaviour change: a host that could take more is trimmed to this limit until you fill in its real value in the matrix.** `0` means no limit for unknown hosts | `0`: unknown hosts are not limited |
| `EVOLVING_PROFILE_MODEL_TIER_DELIVERY` | off | Take the delivery parameters (item count, character budget, preview length, usage-note length, route wording, how many preferences to expand, whether low-confidence candidates are expanded) from the model's capability tier (`config/model-tiers.json`; the model id is normalised first and an unrecognised model gets the medium tier, which equals the current `annotate` values). Prerequisite: the host has to pass a model id (hooks of a host that does not will land on medium). The turn trace records `delivery_tier`, `tier_layer`, `tier_basis`, `tier_model` | Every model gets the `annotate` values |
| `EVOLVING_PROFILE_MODEL_TIER_FORCE` | empty | `strong`, `medium` or `weak` forces that tier and counts as the tier switch being on; for evaluation runs | — |
| `EVOLVING_PROFILE_RECALL_POLICY_PATH` | the shipped policy file | Read another `recall-policy.json` (for example a copy written by `model-tiers.py calibrate`) without touching the real one | The shipped file |
| `EVOLVING_PROFILE_POST_COMPACT_HANDOFF` | **on** | On the first prompt after a context compaction (the Claude bridge sets `EVOLVING_PROFILE_POST_COMPACT`; Codex reports `source=compact`) inject a handoff card from `events/handoff.py` right after the fixed prefix: goal, prohibitions (never truncated), decisions, progress, next steps, rejected paths. With no session summary the card is built from raw events and marked degraded (`EP_HANDOFF_RAW_FALLBACK`). If the module cannot be found or fails, nothing is injected and nothing breaks | No card (the delivered-block bookkeeping is still reset) |
| `EVOLVING_PROFILE_HOOK_ROUTE_ALIGN` | **on** | When the hook's routing hint says "recall" or "research" but the internal tool router sees a preference or process-experience intent, the hint names `user_preference` or `agent_recall` instead; the reply keeps the original verdict as `probe_route` | The original hint |
| `EVOLVING_PROFILE_PREFIX_TURN_SPLIT` | **on** | Moves lines that change every turn (the knowledge plane's "this turn" line, the navigation map's entity/topic/pending counters) out of the byte-stable prefix into the middle section, so the prefix stays identical across turns | No split |
| `EP_UTILITY_ANNOTATE` | **on** | Adds a compact `utility_hint` to each candidate when a utility credit store exists (annotation only: no filtering, no re-ordering). No store means no connection is opened | No hint |
| `EVOLVING_PROFILE_MCP_CLIENTINFO_HOST` | off | Whether the MCP `initialize.clientInfo` name may be used to infer the host. Off: it is only recorded in the `mcp_initialize_prepared` receipt (the name-to-host mapping has no log evidence yet) | Recorded only |
| Request headers `X-EP-Host`, `X-EP-Host-Model`, `X-EP-Synthetic` | sent | The shared client library and the controller send them on every API request; `X-EP-Synthetic` only for evaluation or probe traffic. The API side is `HOST_ATTRIBUTION` / `AUDIT_SYNTHETIC_MARK` (section 1); the MCP host fallback is `unidentified:mcp_controller` instead of `unknown` | An API with those switches off ignores the headers |
| `EVOLVING_PROFILE_TOOL_SURFACE_MODE` (section 14) | `legacy` | With `both` or `facade` the hook's usage note is replaced by the short four-entry contract and the routing hints use the new names (`both` adds the old names); `legacy` is byte-identical to before. **Not recommended to switch yet: a four-entry query that merges channels returned superseded old values on the author's question bank, see [KNOWN-LIMITATIONS.md](KNOWN-LIMITATIONS.md)** | `legacy` |
| `EP_STRIP_REMINDER_REQUIRES_DELIVERY` | off | The shared host-block stripper (`host-adapter/lib/host_block_strip.py`, used by the Codex and WorkBuddy readers and the Claude desktop converter) always removes a leading EP or `system-reminder` block, and removes an EP block in the middle or at the end of a message only when it matches this session's delivery record (a delivered `check_id`, or the whole-block hash). `system-reminder` blocks the host appends have no delivery record, so by default they keep the older rule (stripped wherever they start a line, except inside code fences). Setting `1` puts them under the delivery rule too, so a sample you paste on purpose is kept; the cost is that host-appended reminders in the middle of a message are then no longer removed from what is recorded | Older rule for `system-reminder` |

Also in this release, with no switch: the "first prompt after compaction" signal of the Claude bridge, an unclosed leading block no longer drops the user's message, and a message counts as a compaction-continuation summary by the host's `isCompactSummary` flag (its opening sentence only counts right after a compaction boundary) and is then not recorded as the user's words.
