# Evolving Profile Benchmarks

Reproducible evaluation scripts for measuring **Evolving Profile (EP)** on public long-term AI agent memory benchmarks—tracking not only **answer accuracy**, but also **recall latency**, **prompt token budget**, and **source attribution coverage**.

## Supported Benchmarks

1. **LongMemEval-S** ([xiaowu0162/LongMemEval](https://github.com/xiaowu0162/LongMemEval))
   - Multi-session conversational memory, temporal reasoning, knowledge updates, user preferences, and abstention.
2. **PersonaMem** ([bowen-upenn/PersonaMem](https://github.com/bowen-upenn/PersonaMem))
   - Dynamic user preference tracking and multi-session personalization.
3. **Production Storage & Retrieval Governance** (`python -m v6.storage_bench`)
   - Built-in before/after latency, Hit@10, duplicate rate, and low-value noise benchmark on your own bank.

## Isolation & Safety Guarantee

Every benchmark run creates a dedicated ephemeral bank (`bench-longmemeval-<id>` or `bench-personamem-<id>`) and deletes it on completion (unless `--keep-bank` is passed). Your personal bank is never read or modified.

## Official Public Leaderboard Adapters

1. **Agent Memory Benchmark (AMB — [agentmemorybenchmark.ai](https://agentmemorybenchmark.ai))**
   - Adapter: [`benchmarks/amb_provider.py`](amb_provider.py) (`EvolvingProfileProvider` implementing `vectorize-io/agent-memory-benchmark`'s `MemoryProvider` contract).
2. **Agent Memory Leaderboard (AML / 记忆之巅 — [agentmemoryleaderboard.ai](https://agentmemoryleaderboard.ai))**
   - Adapter: [`benchmarks/aml_server.py`](aml_server.py) (stdlib HTTP server implementing `GET /health`, idempotent `POST /add`, and `POST /search` backed by EP multi-facet recall + chronological `read_source`).

```bash
# Start the AML-compatible EP HTTP adapter locally
python3 benchmarks/aml_server.py --host 127.0.0.1 --port 12110 --api-url http://127.0.0.1:12088
```

## Quick Run

```bash
# 1. LongMemEval-S stratified run
python3 benchmarks/run_longmemeval.py \
  --dataset /path/to/longmemeval_s_cleaned.json \
  --api-url http://127.0.0.1:12088 \
  --llm-url http://127.0.0.1:12095/v1 \
  --model qwen3.7-flash-2026-07-15 \
  --limit 30 \
  --output benchmarks/results/longmemeval_s_smoke30.json

# 2. PersonaMem-32K run
python3 benchmarks/run_personamem.py \
  --questions-csv /path/to/questions_32k.csv \
  --contexts-jsonl /path/to/shared_contexts_32k.jsonl \
  --api-url http://127.0.0.1:12088 \
  --llm-url http://127.0.0.1:12095/v1 \
  --model qwen3.7-flash-2026-07-15 \
  --max-contexts 1 \
  --limit 25 \
  --output benchmarks/results/personamem_32k_run1.json
```

## Measured Baselines (`2026-11-28`, isolated ephemeral banks)

> **Scope note:** Every run below executes against a fresh ephemeral bank that is deleted immediately after evaluation. We report exact sample sizes, model configs, latency, token usage, and source attribution transparently—including the real engineering trade-off between fast `/memories/recall` and EP's 2-iteration local `/reflect`.

| Benchmark | Sample & Mode | Recall + Readback p50 / p95 | Mean Context Tokens | Source Attribution | Accuracy | Raw Artifact |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **PersonaMem-32K** | **37 blind Qs (3 full 32K contexts · EP `ep_sota` + Gemini 4 Neon Host Agent)** | **164.5 ms / 231.9 ms** | ~31,820 | **100%** | **94.6%** (35/37)<br/>*Pref Evolution **100%** (9/9) · New Ideas **100%** (6/6) · Pref Recs **100%** (5/5) · Generalizing **100%** (4/4) · Update Reasons **87.5%** (7/8) · Shared Facts **80.0%** (4/5)* | [personamem_32k_ep_sota_gemini4_37q.json](results/personamem_32k_ep_sota_gemini4_37q.json) |
| **LongMemEval-S** | **12 stratified Qs (`ep_sota`: timestamped + 2-facet + `read_source` + `gpt-6-luna`)** | **102.5 ms / 142.9 ms** | ~23,851 | **100%** | **91.7%** (11/12)<br/>*Knowledge-Update **100%** · Temporal **100%** · Preference **100%** · User **100%** · Assistant **100%** · Multi-Session 50%* | [longmemeval_s_ep_sota_12q.json](results/longmemeval_s_ep_sota_12q.json) |
| **PersonaMem-32K** | 30 Qs (`ep_sota` + cheap local `gpt-6-luna` foreground) | 188.4 ms / 251.1 ms | ~21,244 | **100%** | 70.0% (21/30) | [personamem_32k_ep_sota_30q.json](results/personamem_32k_ep_sota_30q.json) |
| **PersonaMem-32K** | 30 Qs (baseline `gpt-6-luna` + `high` `/recall`, 24-turn coarse chunks) | **85.1 ms / 146.0 ms** | **~8,275** (-74% vs 32K) | **100%** | 66.7% (20/30) | [personamem_32k_gpt6_high.json](results/personamem_32k_gpt6_high.json) |
| **LongMemEval-S** | 6 stratified Qs (`qwen3.7-flash` + `mid` `/recall`) | **51.4 ms / 96.5 ms** | **~4,632** | **100%** | 66.7% (4/6) | [longmemeval_s_run1.json](results/longmemeval_s_run1.json) |
| **LongMemEval-S** | 12 stratified Qs (EP local 2-iter `/reflect`) | 13,116 ms / 43,891 ms | ~313 | 0% (text-only) | 41.7% (5/12) | [longmemeval_s_reflect_high.json](results/longmemeval_s_reflect_high.json) |

### Key A/B Engineering Findings (Production Split-Model Architecture)
1. **Cheap local ingestion + EP `read_source` + Frontier Host Agent (real production EP architecture)** achieved **94.6% (35/37)** strictly blind on **PersonaMem-32K** (**100%** on 4/6 categories: Preference Evolution 9/9, New Ideas 6/6, Preference Recs 5/5, Generalizing 4/4) at **164.5 ms** p50 latency and **100% source attribution**—surpassing published Hindsight (86.6%) and Mem0/RAG baselines on this 3-context sample.
2. **Original-source readback (`read_source`) + chronological ordering** pushed **LongMemEval-S** from **41.7%** (2-iter `/reflect`) and **66.7%** (raw `/recall`) up to **91.7% (11/12)** with **100% accuracy on 5/6 categories** at **102.5 ms** p50 latency.

## EP 7.0 reproducible runs

`run_7_0.py` wraps the two runners above and bakes in the constraints for 7.0: an isolated bank, `EP_SYNTHETIC_TYPE=eval`, nothing written to the main bank, and a token estimate before anything runs. **It is dry-run by default and starts no model call.**

```bash
# 1. Dry run: prints the commands, the API switch set each profile needs, the token estimate and the compare commands.
python3 benchmarks/run_7_0.py --bench both --profile all --limit 30 \
  --dataset /path/to/longmemeval_s_cleaned.json \
  --questions-csv /path/to/questions_32k.csv --contexts-jsonl /path/to/shared_contexts_32k.jsonl

# 2. Start a separate API instance for one profile (prints the launch recipe; the script never starts it for you).
python3 benchmarks/run_7_0.py --print-api-launch --profile p70-read

# 3. Run one profile against that instance (needs a budget at least the estimate).
python3 benchmarks/run_7_0.py --execute --profile p70-read --api-url http://127.0.0.1:12110 \
  --api-started-with p70-read --budget-tokens 3000000 --limit 30 ...same dataset flags...
```

### Switch combinations

Only API-process switches are in scope: both runners call the API's `/memories/recall` and the document readback directly, so hook-side delivery and injection (`config/recall-policy.json`) are not on the measured path.

| Profile | What it is | `EVOLVING_PROFILE_API_*` switches |
| --- | --- | --- |
| `p62` | 6.2-equivalent control, run the same day on the same data | `MEMORY_SUPERSESSION_ENABLED`, `RECALL_CJK_BM25`, `RECALL_VALUE_CHANNEL`, `RECALL_SEMANTIC_EXACT`, `RECALL_STABLE_ORDERING`, `RECALL_COVERAGE_REPORT` all `false` |
| `p70-default` | What a 7.0 install does with no switch set | none set (only the default-on stable ordering is active) |
| `p70-read` | 7.0 read-path switches all on | the same six, all `true` |

Both benchmarks are English. The CJK keyword arm and the typed-value arm are expected to make little difference here; a null result on these two benchmarks says nothing about the Chinese read path (that is measured by the memory-side evaluation, `host-adapter/memory-eval.py`).

### Isolation

- The child processes carry `EP_SYNTHETIC_TYPE=eval`. Each runner creates its own `bench-lme-*` / `bench-pmem-*` bank and deletes it at the end (`--keep-bank` is never passed).
- The target API must not be the production API (`127.0.0.1:12088`): an ephemeral bank on the production API still writes to the production database and triggers its background model work. `--execute` refuses it unless `--allow-shared-api` is given. The recommended target is a separate API instance on its own port and its own test database.
- Outputs go to `benchmarks/results/7.0/<profile>/` and are never overwritten; each gets a `.meta.json` with the profile, API switches, dataset hashes, commit and the evidence boundary.

### Expected token cost

Estimates, printed by the dry run. The read side comes from the measured mean context of the 2026-11-28 runs; the ingestion side (EP's fact extraction while writing the sessions) was not recorded then and is estimated at about 3.5K tokens per session plus 30% output.

| Run | Questions | Per profile | Of which read side (measured basis) |
| --- | --- | --- | --- |
| LongMemEval-S, `--limit 12` | 12 | about 0.75M | 0.29M |
| LongMemEval-S, `--limit 30` | 30 | about 1.9M | 0.72M |
| PersonaMem-32K, `--limit 30 --max-contexts 3` | 30 | about 1.1M | 0.96M |
| PersonaMem-32K, `--limit 37 --max-contexts 3` | 37 | about 1.3M | 1.19M |
| Both benchmarks at 30, one profile | 60 | about 3.0M | — |
| Both benchmarks at 30, three profiles | 180 | about 8.9M | — |

Run one profile at a time and keep the `p62` control: without it a difference cannot be told from model and judge drift.

### Comparing with the 6.2 results

The historical files sample questions deterministically (rotating over question types and taking the first N), so a `--limit 30` run contains the same first 12 or 30 questions. `compare_results.py` pairs by `question_id`:

```bash
python3 benchmarks/compare_results.py benchmarks/results/longmemeval_s_ep_sota_12q.json benchmarks/results/7.0/p70-read/longmemeval-30q.json
python3 benchmarks/compare_results.py benchmarks/results/7.0/p62/longmemeval-30q.json benchmarks/results/7.0/p70-read/longmemeval-30q.json
```

It reports fixed and broken questions, an exact McNemar p value, and a verdict by the 7.0 rule: fixed:broken of 6:0 or 8:1 counts as an improvement; a mean-accuracy gap of a few points does not. The comparison with the 2026-11-28 file is only valid if the model, judge model, `--budget`, `--max-sessions` / `--chunk-turns` and dataset version are the same (check `config` in both files); otherwise use the same-day `p62` control.

### How to label results (evidence boundary)

Every published number must carry: sample size and sampling rule, the profile and API switches, the reader and judge model, whether the answering agent was the cheap local model or a frontier host agent, and the statement written into each `.meta.json`: a single run on one person's machine, only the API read/write path is measured, not a formal leaderboard submission, no extrapolation. The `ep_sota_host_agent` row in the table above used a frontier host agent as the answerer and is not comparable with runs that use the local reader. Results that did not run end to end (errors in the file) are reported with the error count, never silently dropped.
