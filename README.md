# Evolving Profile

<div align="center">

[![Version](https://img.shields.io/badge/version-7.1.0-0ea5e9?style=flat-square)](VERSION)
[![License: MIT](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE)
[![PersonaMem-32K](https://img.shields.io/badge/PersonaMem--32K-94.6%25-10b981?style=flat-square)](benchmarks/README.md)
[![LongMemEval-S](https://img.shields.io/badge/LongMemEval--S-91.7%25-06b6d4?style=flat-square)](benchmarks/README.md)
[![100% Local-First](https://img.shields.io/badge/100%25-Local--First-6366f1?style=flat-square)](#architecture)
[![MCP Ready](https://img.shields.io/badge/MCP-Live%20Reload-f59e0b?style=flat-square)](host-adapter)

### **Say Goodbye to Toy Memory That Only Stores Summaries — Give Every AI You Use a Real Local Brain, Built for Hard Battles**

**94.6% PersonaMem-32K · 164ms Recall · 75K-Scale Governance · Zero Bytes Uploaded to the Cloud**<br/>
*Put your agents into a real high-pressure workflow and flat summaries / vector RAG / endless `MEMORY.md` files hit four walls: **incomplete recall**, **imprecise writing**, **token blowouts**, and **no lessons learned**. Evolving Profile 6.2 breaks all four with **7 engineered combos** — shared across Claude Code, Claude Desktop, OpenAI Codex, Antigravity, Trae, WorkBuddy & Doubao Work.*

> **Why power users switch to EP on day one:** **94.6% (35/37)** strictly blind on PersonaMem-32K (**100%** across 4 core categories) · **91.7% (11/12)** on LongMemEval-S · **164.5 ms** median recall · **100% original-source attribution (`read_source`)** · battle-tested on **75,000+ real production memories** with **-52.7%** smaller HNSW indexes and **18.3% → 0%** low-value noise. ([Reproduce every number →](benchmarks/README.md))

[🌐 Official Site](https://ccygod.github.io/evolving-profile/) · [▶ YouTube (EN)](https://youtu.be/f6iqlIRkDe0) · [📺 Bilibili (中文)](https://www.bilibili.com/video/BV1ya15z2EYG) · [简体中文](README-中文.md) · [Quick Start](#ep-quick-start) · [7 Combos](#five-dimensional-preferences) · [75K Benchmarks](#production-proven-at-75k-units)

<br/>

![Evolving Profile — Local-First Memory, 5D Preferences & Agent Experience Control Plane](docs/assets/ep-social-preview.png)

</div>

### 🎬 Official Launch Film (5 min · English — Plays Inline)

https://github.com/user-attachments/assets/4cf22d95-1d7a-4c70-b912-2e69eb123347

<details>
<summary><b>🇨🇳 中文官方发布片（5 分钟完整版 · 点击展开在线播放）</b> · Full 1080p HD downloads in <a href="https://github.com/ccygod/evolving-profile/releases/tag/v6.2.2">v6.2.2 Release</a></summary>

https://github.com/user-attachments/assets/57920547-6132-49bd-9d5d-4fc6e2414db6

</details>

---

## Why Evolving Profile?

Most cross-agent memory tools squeeze conversations into flat summaries, dump keywords into a vector database, or keep growing one endless `MEMORY.md`. That works for simple Q&A—until real high-pressure work hits **four shared dead ends**:

1. **Incomplete recall** — Ask *"List every client project I built in the last 3 months"* and vector top-k misses half of them.
2. **Imprecise, AI-sounding writing** — A flat `"user likes concise"` tag can't combine your nuanced writing habits with the tangled web of you, your company, clients, and the current project.
3. **Token blowouts** — Traditional memory only has two settings: a thin summary or 10,000 words of raw transcript.
4. **No lessons learned** — When an agent spends two hours climbing out of a pit, the next session or next tool falls right back in.

**Evolving Profile (EP 7.0)** breaks all four walls with **7 engineered combos** running 100% locally on your machine:

| The 7 Combos of EP (from 6.2, all carried into 7.0) | What It Replaces | What Changes in Practice |
| :--- | :--- | :--- |
| **01. Master Router + Layered Maps** | Blindly dumping memories into context | Scans topic map, preference map & task state first — **fewest tokens, most complete & cleanest memory** |
| **02. 5D Conditional Preferences** | Flat `"user likes concise"` note | Real-time extraction across **5 dimensions** with explicit conditions, **`hard_guardrail`** & exceptions |
| **03. 3-Layer Scenario Summaries** | Binary thin summary vs raw transcript | **Compact → Standard → Full** on-demand expansion + `read_source` on the exact key line |
| **04. Entity Graph + Bi-Temporal Facts** | Flat vector chunks that contradict | Weaves people, company, clients & projects with `valid_from` / `superseded_by` — old facts stamped obsolete |
| **05. Tiered Retrieval (`Recall` + `Research`)** | Vector top-k only | **164 ms `Recall`** for single-point lookups; **`Research` + exhaustive paging** for 100%-coverage inventories |
| **06. Independent Agent Process Memory** | Mixing debug logs into user facts | Stores failure triggers, fix paths & **independent verification evidence** — `"it's fixed"` without proof is stamped unverified |
| **07. Full-Path Visual Trace Graph** | Memory black box | Live **Prompt Journey** map shows every route, hit, filtered noise, injected packet & token cost in 0.5s |

---

<a id="whats-new-7-0"></a>

## What's new in 7.0

6.2 made memory "complete and retrievable". 7.0 answers three questions that could not be answered before: did the memory we delivered make the result better? Is a change a real improvement or evaluation noise? When should something in the bank retire?
This release does not add features for their own sake; it builds the ruler first and then uses it to change the read and write paths.

- **Self-built evaluation and statistical admission**: one command runs your own question bank through the real read path with a naive baseline, reporting dev, holdout, out-of-bank, anchor and trap groups separately; a full run costs zero model tokens.
  A "real improvement" must meet a paired statistical rule (at least 6 fixed with 0 broken, or 8 fixed with at most 1 broken), not "a few points higher on average". See the [evaluation guide](docs/EVALUATION.md).
- **Read path: annotate, do not reject**: low-relevance candidates are no longer rejected wholesale; they are kept and annotated with confidence, source level, time and downgrade reason, and the choice is left to the model.
  Measured on the author's single-user machine against a self-built question bank (not extrapolable; no absolute scores are published): the source-hit rate on dev, holdout and anchors rose from roughly four in ten to about three in four, and "candidates found but none returned" fell to zero;
  the price is a median payload about six times larger; a second round (compact rows, shorter previews for low-confidence candidates) brought it back to about 60% of the first annotate version, still above the 12,000-character target.
- **Write path with a life cycle**: supersession chain (`include_superseded`, `as_of`), source authority, re-import guard, append-only consolidation, paged mental models.
  On the author's machine exact-duplicate memories were marked superseded, with no physical deletion and per-batch rollback; the first batches were rolled back as a whole and redone under new rules (grouping key includes the tag scope, the latest re-affirmation time is recorded).
- **Retrieval**: CJK full text, a typed-value channel, fusion correction, exact scan and stable ordering, all behind switches (off in the shipped code, switched on in the author's environment). With them on, source-hit on the same question bank rose on dev, holdout and anchors alike. A second retrieval round (alias mining, query rewriting, embedding-model check, sufficiency and cross-layer signals) ships **off**, and its effect is not measured.
- **Preferences, knowledge base, episode summaries, process memory, utility and flywheel**: governance layers and shadow features, mostly off by default; every mechanism that "decides for the model" is registered in the
  [mechanism registry](config/mechanism-registry.json), stating which model shortcoming it compensates for, how to turn it off and when it is reviewed.
- **Tool convergence**: four entry points (`ep_find`, `ep_read`, `ep_status`, `ep_write`), an internal router that decides which kinds of memory to query, a local command line `ep`, and a compatibility layer ship in this release, **off by default**: the exposed tool surface stays `legacy` (the original tool names and parameters, unchanged) until you set it to `both` or `facade`. In `facade` mode the tool list plus instructions shrink from 14,466 to 1,804 tokens on a managed host (tokenizer count; round two folded every write tool into `ep_write`). On the author's question bank, calling `ep_find` returned the same hits as the old tools question by question, with a smaller payload (about three quarters of the direct call) and a slightly higher P90 latency (within 1.5×). Host cut-over, and the global instruction files that still name the old tools, are not done in this release.
- **Hosts and release tooling**: a machine-readable host capability matrix, model and host attribution headers, a post-compaction signal from the Claude bridge, per-host probes, a config contract with a migration script; `release-check`, a rollback plan generator, an injection-chain probe, backup coverage for the new state, retention policy and a reproducible public-benchmark runner (no public benchmark score is included yet).

**Evidence boundary**: all numbers above come from the author's single-user machine and a self-built bank, with no third-party reproduction; a hit rate measures "the expected source appears in the returned candidates", not "the model answered correctly";
the holdout and anchor groups are small, so the intervals are wide. The utility loop does not yet have enough samples to show memory making results better or worse. For the full account, migration notes and every switch default see
**[CHANGELOG-7.1.md](CHANGELOG-7.1.md)** (latest), [CHANGELOG-7.0.md](CHANGELOG-7.0.md), the [7.0 architecture](docs/ARCHITECTURE-v7.md) and the [configuration reference](docs/CONFIG-REFERENCE.md).

> On the "164 ms Recall" figure above: that is retrieval-call time in the PersonaMem-32K benchmark environment. On the author's real read path (including MCP adaptation and result shaping)
> the end-to-end p50 with 7.0 annotation on is about one third higher than before. The two numbers are measured differently; do not substitute one for the other.

---

<a id="five-dimensional-preferences"></a>

## 6 Engineering Highlights

### 1. Five-Dimensional Conditional Preferences (Not a Flat "Likes" List)
Human preferences are conditional—how you want a quick bug fix explained is not how you want an executive report written. EP distills cross-session behavior and corrections into **5 structured dimensions**:

1. **Communication & Presentation** — structure, tone, formatting, evidence style
2. **Learning & Comprehension** — explanation depth, analogies, causal-first breakdowns
3. **Analysis & Decision-Making** — ranked recommendations, explicit trade-offs, boundary-first framing
4. **Execution & Collaboration** — pre-task scoping, verification gates, skill/tool routing
5. **Quality & Delivery** — review checklists, layout rules, regression acceptance

Every preference unit carries explicit **`conditions`**, **`exceptions`**, **`scope_level`** (`global` / `project_scoped` / `task_local`), and **`enforcement`** (`hard_guardrail` / `default_policy` / `soft_style`), backed by SQLite triggers enforcing **immutable active revisions**.

### 2. Three Memory Planes + Bi-Temporal Entity State
EP never mixes unverified guesses with confirmed facts or agent debugging logs:
- **User Memory Plane**: Long-term facts, experiences, observations, plus **bi-temporal `entity_state`** (`valid_from` / `valid_to` / `superseded_by`) so mutable project/service status never conflicts with immutable historical facts.
- **5D Preference Plane**: Active, reviewed, conditional collaboration rules projected per prompt.
- **Reusable Agent Experience Plane**: What the agent tried, why it failed, how it recovered, and whether recovery was verified.

Candidates are **navigated first** via a lightweight topic catalog and **expanded on demand** via `read_source`—cutting prompt token waste while keeping every claim traceable.

### 3. One Local Brain Across 6+ AI Hosts
One local Bank can be fed and queried simultaneously by **Codex**, **Claude Code CLI**, **Claude Desktop (Cowork/local sessions)**, **Antigravity**, **Trae**, **WorkBuddy**, **Doubao** and **Doubao Work** (plus **Hermes** and any standard MCP client). Since 6.2.7 every one of these hosts also gets turn-by-turn scenario summaries, not just Codex and Claude. Host-adaptive bridges automatically tag `origin_agent`, strip noisy tool/thinking dumps, and keep only human-visible signal.

### 4. Production-Proven Storage & Retrieval Governance (`v6.2`)
<a id="production-proven-at-75k-units"></a>
Measured on a real macOS installation with **~75,000 memory units** using the built-in reproducible benchmark (`v6/storage_bench.py`, frozen prompts & known items before/after):

| Metric | Before `6.2` | After `6.2` | Impact |
| :--- | :---: | :---: | :--- |
| **`memory_units` table** | 885 MB | **525 MB** | **-40.7%** (`halfvec` + hot/warm tiering) |
| **HNSW vector indexes** | 146 MB | **69 MB** | **-52.7%** (pgvector 0.8 `halfvec_cosine_ops`) |
| **Exact duplicates in Top-10** | 9.7% | **0.3%** | **-96.9% noise** (numeric + temporal guard) |
| **Low-value units in Top-10** | 18.3% | **0%** | **Zero unconfirmed clutter in vector top-k** |
| **Recall latency (p50 / p95)** | 0.221s / 0.354s | **0.168s / 0.286s** | **Faster + cleaner ranking** |
| **Known-item Hit@10** | 84 / 100 | **87 / 100** | **Higher accuracy at half the index size** |
| **`ep_events.events` tool logs** | 440 MB | **204 MB** | **237 MB archived → 16.5 MB zstd (100% reversible)** |
| **Trace write per recall** | 4.89 MB | **0.91 MB** | **-81.4% I/O overhead** |

> *Run `python -m v6.storage_bench` on your own bank to reproduce before/after numbers. Full methodology in [CHANGELOG-6.2.md](CHANGELOG-6.2.md). Reproducible **PersonaMem-32K** & **LongMemEval-S** isolated benchmarks (`ep_sota` = cheap local ingestion + multi-facet recall + chronological `read_source` readback): **94.6% (35/37)** strictly blind on **PersonaMem-32K** with a frontier host agent (**100%** on Preference Evolution 9/9, New Ideas 6/6, Preference Recs 5/5 & Generalizing 4/4 at **164.5 ms** p50) and **91.7% (11/12)** on **LongMemEval-S** (**100%** on 5/6 categories at **102.5 ms** p50, **100%** source attribution) — full runners & raw JSONs in [benchmarks/](benchmarks/README.md).*

![Evolving Profile 6.2.2 — Verified Production Governance & PersonaMem-32K Benchmarks](docs/assets/ep-benchmarks-summary.png)

### 5. Interactive Web Console: Linear/Obsidian Dual-Theme Workspace, Constellations & 0.5s Prompt Journey
- **Independent Dual-Theme Workspace**: Warm Alabaster light mode + Deep Obsidian dark mode, collapsible 3-plane grouped navigation (`Memory Planes` · `Retrieval & Sources` · `Observability & Ops`), segmented pill sub-tabs, and a dot-grid memory constellation canvas.
- **Data-Driven "Prompt Journey" Link Map**: Inspect any prompt's exact path across the serial spine and parallel User Memory / Agent Memory / External RAG lanes, with per-node receipt counts (loads in **0.5–0.7s**).
- **Unified Memory & Preference Constellations**: Explore facts, experiences, entities, `hard_guardrail` preferences, and dimmed warm/low-value nodes with full click-to-source traceability.

| Light Mode (Warm Alabaster) | Dark Mode (Deep Obsidian) |
| :---: | :---: |
| ![Evolving Profile 6.2 Web Console — Light Mode](docs/assets/ep-console-light.png) | ![Evolving Profile 6.2 Web Console — Dark Mode](docs/assets/ep-console-dark.png) |

### 6. Zero-Downtime Local Kernel
- **Live-Reloading MCP Server**: Stdio MCP adapter fingerprints its own source and reloads in place via `exec` without dropping active host connections (`EP_MCP_LIVE_RELOAD=0` to disable), paired with JSON-RPC `-32602` validation, failure audit, and `mcp-schema-drift.jsonl`.
- **Unified Local Model Router (`:12095`)**: OpenAI-compatible gateway across 6 scopes (`default`, `context`, `retain`, `consolidation`, `reflect`, `guidance`) with circuit breaking and provider failover.
- **Zero-Shell Pure-Python Scheduler (`:12096`)**: 13 unified background jobs + file-watcher wakeups across macOS, Windows, and Linux.
- **Hardware-Adaptive Postgres 18 / pgvector 0.8 Auto-Tuner** (`v6/pg_autotune.py`): Computes RAM/CPU-safe settings and enables `hnsw.iterative_scan = 'relaxed_order'`.

---

<a id="architecture"></a>

## Architecture

```mermaid
flowchart LR
    subgraph Hosts["AI Hosts (Shared Local Brain)"]
        H1["Claude Code / Desktop"]
        H2["OpenAI Codex"]
        H3["Antigravity / Trae / MCP"]
    end

    subgraph ControlPlane["Evolving Profile 7.0 Control Plane (127.0.0.1)"]
        MCP["Live-Reload MCP & Hook Bridge<br/>Prompt Binding · Schema/Failure Audit"]
        CTRL["QueryController (:12079)<br/>Navigate-First · Budgeted Recall · Readback"]
        PREF["5D Preference Engine (SQLite)<br/>Conditions · Guardrails · Immutable Revisions"]
        ROUTER["Local Model Router (:12095)<br/>6 Scopes · Failover · Circuit Breaker"]
        DAEMON["Pure-Python Daemon (:12096)<br/>13 Jobs · Tiering · Retention · Hygiene"]
    end

    subgraph Storage["EP Storage Engine (PostgreSQL 18 + pgvector 0.8 halfvec)"]
        API["Memory API (:8888)<br/>Retain · Recall · Reflect"]
        DB["PostgreSQL + halfvec HNSW<br/>User Facts · Entity State · Agent Experience · Warm Archive"]
    end

    UI["Web Console (:9999)<br/>Constellations · Prompt Journey · Config"]

    Hosts <--> MCP
    MCP <--> CTRL
    CTRL <--> PREF
    CTRL <--> API
    DAEMON --> API
    DAEMON --> DB
    API <--> ROUTER
    API <--> DB
    UI <--> API
    UI <--> CTRL
```

---

<a id="ep-quick-start"></a>

## Quick Start

### Requirements
- **Python 3.11+**, [`uv`](https://docs.astral.sh/uv/), **Node.js 20.9+**, `npm`, and `git`
- **PostgreSQL + pgvector** (pgvector 0.8+ recommended for `halfvec` & iterative HNSW scan)
- Your own Chat + Embedding API provider credentials (no hosted lock-in)

### 1. Clone & Install (macOS / Linux / Windows PowerShell)

```bash
git clone https://github.com/ccygod/evolving-profile.git
cd evolving-profile
uv run --python 3.11 scripts/install.py --mode local
```

On **Windows PowerShell** (no WSL required):
```powershell
.\scripts\install.ps1
```

> Pass `--no-autostart` / `-NoAutostart` for build-only installation. Use `--dry-run` to preview without writing files.

### 2. Configure `.env`
Fill your database and model provider settings in the generated `.env` (see [api/README.md](api/README.md)). Use the same Bank ID across API, Controller, and host config.

### 3. Start API & Web Console

```bash
# Terminal 1 — Memory API
uv run --project api --env-file .env evolving-profile-api --host 127.0.0.1 --port 8888 --workers 1

# Terminal 2 — Web Console
node --env-file=.env console/bin/cli.js --hostname 127.0.0.1 --port 9999 --api-url http://127.0.0.1:8888
```

Open **`http://127.0.0.1:9999`** to create your Bank and explore the Console. For full Controller, Hook, Daemon, and Host MCP setup, follow **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)** and **[docs/HOST-SETUP.md](docs/HOST-SETUP.md)**.

<a id="ep-agent-setup"></a>

<details>
<summary><strong>Let your AI agent set it up for you (copy-paste prompts for Claude, Codex, Hermes…)</strong></summary>

| Host | One-sentence request |
| :--- | :--- |
| **Codex desktop / CLI** | Use this EP checkout, read `docs/DEPLOYMENT.md` and `docs/AGENT-USAGE.md`, start backend/UI, register EP once, and verify actual reads + permitted capture. |
| **Claude Code CLI** | Follow `docs/DEPLOYMENT.md` and `docs/host-integrations/CLAUDE-DESKTOP-CLI.md`, start local backend/UI, register stdio MCP with `claude mcp add`, and verify a real read. |
| **Claude Desktop** | Connect this Chat to my running local EP using `docs/HOST-SETUP.md` and verify live read tools. |
| **Antigravity / Hermes / Other MCP** | Read `docs/AGENT-SETUP.md` and `docs/AGENT-USAGE.md`, register the governed stdio MCP server, and run a real `user_recall` / `user_preference` verification. |

Full per-host checklists: **[docs/AGENT-SETUP.md](docs/AGENT-SETUP.md)** · Day-to-day agent rules: **[docs/AGENT-USAGE.md](docs/AGENT-USAGE.md)**.

</details>

---

## Scope, Privacy & Honest Boundaries

- **Single-user, local-first by design**: Services bind to `127.0.0.1` for one person on their own machine. Do not expose local ports publicly without your own authentication/network boundary.
- **Evidence discipline**: Memory candidates, scenario summaries, and process patterns are navigation leads—not automatically verified external facts. Always use `read_source` when exact names, numbers, or contracts matter.
- **Full technical walkthrough & verification details**: Read the complete **[Deep Dive (English)](docs/DEEP-DIVE.md)**, **[Release Ledger](docs/RELEASE-LEDGER.md)**, **[Changelogs (6.2 / 6.1 / 6.0)](CHANGELOG-6.2.md)**, and **[v6 Architecture](docs/ARCHITECTURE-v6.md)**.

---

## Documentation Index

- **Setup**: [Deployment Guide](docs/DEPLOYMENT.md) · [Host Setup](docs/HOST-SETUP.md) · [Claude Desktop & CLI](docs/host-integrations/CLAUDE-DESKTOP-CLI.md) · [Local Setup & Rollback](docs/LOCAL-SETUP.md)
- **Agents**: [Agent Setup Prompts](docs/AGENT-SETUP.md) · [Agent Operating Guide](docs/AGENT-USAGE.md) · [Memory Capabilities](docs/MEMORY-CAPABILITIES.md)
- **Engineering**: [CHANGELOG 7.1](CHANGELOG-7.1.md) · [CHANGELOG 7.0](CHANGELOG-7.0.md) · [Architecture v7](docs/ARCHITECTURE-v7.md) · [Configuration reference](docs/CONFIG-REFERENCE.md) · [Evaluation guide](docs/EVALUATION.md) · [Architecture v6](docs/ARCHITECTURE-v6.md) · [CHANGELOG 6.2](CHANGELOG-6.2.md) · [CHANGELOG 6.1](CHANGELOG-6.1.md) · [CHANGELOG 6.0](CHANGELOG-6.0.md) · [Deep Dive](docs/DEEP-DIVE.md)
- **Governance**: [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Attribution Notice](NOTICE.md) · [MIT License](LICENSE)

---

## License & Acknowledgments

Released under the [MIT License](LICENSE). Early storage primitives originated from MIT-licensed upstream work; full attribution and third-party notices are preserved in [NOTICE.md](NOTICE.md).

<div align="center">
If Evolving Profile saves you from repeating yourself to AI agents, consider giving it a ⭐ on GitHub!
</div>
