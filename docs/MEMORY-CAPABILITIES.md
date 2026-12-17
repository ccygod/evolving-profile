# What EP can remember

[README](../README.md) · [简体中文](MEMORY-CAPABILITIES-中文.md)

EP turns source material into several kinds of memory with different purposes.
The distinction matters: a project fact answers “what happened?”, a preference
helps decide “how should we collaborate?”, and process experience helps assess
“what approach might work here?”. Original messages and tool evidence remain
the basis for checking the distilled result.

The capabilities below describe the published implementation. They do not imply
that every host captures every source automatically, that a new installation
contains populated memories, or that every request reads every layer. Setup and
host-specific limits remain in the [deployment](DEPLOYMENT.md),
[host](HOST-SETUP.md) and [agent setup](AGENT-SETUP.md) guides.

## User memory: context, preferences and their evidence

| Memory dimension | What is represented | How it helps |
| --- | --- | --- |
| **Facts and states** | Source-backed facts, plans, constraints, corrections and other reported context | Recover an earlier decision or distinguish an old plan from a later correction. |
| **Events and experiences** | Actions, interactions, event context and reported outcomes, with source-role attribution | Reconstruct what occurred without treating an assistant's report as independent verification. |
| **Entities and relationships** | People, organizations, places, projects and concepts, connected to memories and relationships supported by the source | Find related context while keeping similarly named projects and roles distinct. |
| **Temporal and contextual detail** | What, when, where, who and why; occurrence ranges, mention time and available metadata | Check whether a candidate concerns the intended person, stage and period. |
| **Consolidated observations** | Synthesized patterns and learnings derived from accumulated facts | Navigate recurring themes while retaining the distinction between synthesis and source evidence. |
| **Five-dimensional preferences** | Communication, learning, reasoning, collaboration and delivery, with conditions and lifecycle metadata | Adapt the way the agent works to the current task. |
| **Fusion mental models** | Versioned interpretations linking reviewed preference units across dimensions | Consult a broader working model with source references, exceptions and counterevidence. |
| **Scenario context** | Session/Project navigation, goals, constraints, corrections, reported progress and unresolved items in compact, standard and full summaries | Locate the relevant episode before reading more detail. |
| **Original evidence** | Available source text, message locators and bounded Session/Project history | Check exact names, amounts, versions, negations and disputed wording. |

These are product dimensions, not nine interchangeable database fact types.
The Bank stores `world`, `experience` and `observation` memory units. In the
extraction contract, user facts, preferences and constraints use `world`;
assistant actions use `assistant`, which maps to stored `experience`. User
experiences may therefore be represented as world facts about events. The
separate Agent Process Memory store adds execution-specific structure and gates;
it is not merely a renamed Bank `experience` category.

Implementation: [fact extraction](../api/evolving_profile_api/engine/retain/fact_extraction.py),
[Bank models](../api/evolving_profile_api/models.py),
[scenario model](../host-adapter/lib/scenario_model.py) and
[source readback](../api/evolving_profile_api/engine/source_facts.py).

## Preferences: five dimensions, with conditions intact

The Chinese labels match the preference UI. English UI labels are shortened to
Communication, Learning, Reasoning, Collaboration and Delivery.

| Dimension | Chinese UI label | Examples of the information captured |
| --- | --- | --- |
| **Communication & presentation** (`communication`) | 沟通与呈现 | Tone, wording, explanation length, organization and visual presentation. |
| **Learning & understanding** (`learning`) | 学习与理解 | Concrete examples, causal explanations, learning order and review methods. |
| **Analysis & decision-making** (`reasoning`) | 分析与决策 | Evidence requirements, comparison methods, uncertainty and recommendations. |
| **Execution & collaboration** (`collaboration`) | 执行与协作 | Initiative, task boundaries, checkpoints and collaboration behavior. |
| **Quality & delivery** (`delivery`) | 质量与交付 | Verification, acceptance criteria, output format and delivery expectations. |

The extraction contract distinguishes an explicit preference, a reusable explicit
requirement, an inferred pattern and a task-local instruction. A correction,
tradeoff or reason for dissatisfaction can supply evidence; the topic of a task
alone is insufficient. An inferred pattern requires independent source-family
support before publication. A one-task requirement retains its task scope.

A structured preference carries applicability and exceptions, its intended
effect on action, global/domain/project/task scope, polarity, stability or
method sensitivity, evidence references and source families. Support and
contradiction counts, recency inputs, revisions and supersession make changes
inspectable. A source quote retains its original wording even when the canonical
preference text corrects a supported speech-transcription error.

The console offers dimension, graph, table and timeline views, review states and
manual correction of text, applicability and exceptions. Correction does not
erase the need to check the source or grant broader execution authority.

Fusion mental models combine active preference revisions into sections with
applicability, exceptions, counterevidence and references. The atomic
cross-dimensional model contract requires supporting references across at least
two dimensions, plus a mechanism, confidence and last verification time. These
models are revisable interpretations for collaboration, not proof of personality
or a license to override the current request. This preference-fusion layer is
distinct from general Bank observation synthesis.

Implementation: [preference extraction](../guidance/extract_raw_preference_candidates.py),
[validation and source contracts](../guidance/schemas.py),
[model publication](../guidance/models.py),
[preference UI](../console/src/components/preference-view.tsx) and
[dimension/model graph](../console/src/lib/preference-graph.ts).

## Additions from 7.0: supersession, annotation and preference tiers

- **Facts have a life cycle.** The 7.0 supersession chain lets a new value supersede an old one: the old record points to the new one, default retrieval hides the old value, and history questions open it with `include_superseded` or `as_of`.
  Every memory carries a source level (stated by the user, confirmed by the user, system-inferred, assistant statement not confirmed by the user, external-text paraphrase, legacy data); a paraphrase never gains rank and a newer statement of lower authority cannot supersede an older one of higher authority.
  Raw records are append-only and never physically deleted. The capability is behind a switch and off by default in code; see the [configuration reference](CONFIG-REFERENCE.md).
- **Recall annotates instead of rejecting wholesale.** When enabled, low-relevance candidates are kept and ranked after the rest, each with confidence, source level, time, downgrade reason and a supersession or conflict note;
  confidence is an annotation combining literal relevance and source, **not a correctness score**, and the choice is left to the model that uses it.
- **Preferences have three scope tiers.** Stable (across projects), situational (per project or task), transient (one session, never stored); an inferred preference needs two or more independent signals to enter the stable tier,
  and goes to the situational tier when in doubt. Beyond the original five dimensions the governance view also labels "autonomy and delegation", "epistemics and anti-sycophancy" and "mode switching and hard red lines" (the original category field is unchanged and the labels are absent from read results by default).
  "Forget X" and explicit user prohibitions can be returned separately as "hard predicates". A compensation rule written to correct one assistant's past failure names its target assistant.
- For measurements and the evidence boundary see [CHANGELOG-7.0.md](../CHANGELOG-7.0.md#证据边界).

## Agent memory: from execution evidence to reusable experience

| Record or workflow | What it preserves | Reuse boundary |
| --- | --- | --- |
| **Raw trajectories and process events** | Available execution/tool metadata, source locators, task context and observed returns | A tool returning successfully is not proof that the task succeeded. |
| **Process observations** | Descriptions of execution behavior associated with source traces | An observation is evidence to assess, not a published strategy. |
| **Process drafts and failure episodes** | Failure signatures, attempted repairs and supporting traces | Drafts and historical candidates retain their evidence and maturity status. |
| **Repair patterns** | A repeated repair shape derived from verified episodes | Pattern promotion requires multiple verified episodes. |
| **Reusable process strategies** | Strategies derived from replicated patterns, with prerequisites, repair actions and verification | The internal record kind is `skill`; it does not automatically install a host Skill. |
| **Capability observations** | Independently verified results for a model/version, task family and phase | A result for one task family or phase is not a general model ranking. |
| **Migration and revalidation** | Transfer scope, environment/model fingerprints, drift and revalidation history | Model/tool changes require evidence for reuse; compatibility constraints apply when supplied. |
| **Task-level assistance** | Explicitly requested hints, recommendations, scaffolds or guards | The current agent still decides applicability and adoption. |

The process contract records nine execution phases: **understand, plan, retrieve,
act, observe, verify, recover, deliver and reflect**. Records can also carry task
archetypes and process-dimension tags, model/version information, environment and
modality/capability fingerprints, prerequisites, outcomes, counterevidence,
verification evidence, derivation links and creation/update time. The schema has
a versioned dimension-registry marker; process tags are extensible strings, not
a claim that every possible cognitive skill has a certified extractor.

Maturity separates observed, diagnosed, repaired, verified, replicated,
generalized and deprecated records. Historical strategy candidates can remain
in shadow status pending independent verification. Rollout supports shadow,
canary, publication and rollback with evaluation gates. Records requiring
revalidation or marked deprecated are excluded from normal process recall.

This supports adaptation through remembered experience and measured reuse. It
does not update model weights, guarantee autonomous improvement, or establish
that a historical repair will work with a new model and environment.

Implementation: [process contracts, promotion and compatibility](../host-adapter/lib/process_memory.py),
[evaluation gates](../host-adapter/lib/process_memory_evaluation.py),
[bounded trajectory capture and tool routes](../host-adapter/evolving_profile_controller_mcp.py) and
[Agent Memory UI](../console/src/components/agent-memory-view.tsx).

## Retrieval, original evidence and receipts

User Recall/Research and Agent Recall/Research serve their respective memory
planes. Scenario summaries help choose the right context; exact claims may
need original source readback. `compact → standard → full` expands navigation
detail within budgets. Even a full summary is not a complete transcript or
proof that every historical correction was preserved.

Optional external RAG searches operator-selected files using lexical/vector
retrieval, reciprocal-rank fusion and optional reranking. External documents
remain document evidence, with their own indexing and compatibility controls;
they do not become personal preferences or past execution experience simply
because a search returns them.

The evidence chain keeps **candidate discovery, admission, return, observed
delivery, original-source reading and confirmed answer adoption** separate.
Source references support provenance, while receipts describe observable events.
Neither alone proves present-day truth or answer quality. Missing attribution,
unavailable sources, unknown model identity and unmeasured delivery must remain
visible as limitations. Current requests, time, source revision and model/tool
applicability still need to be checked before using remembered material.

See [the README workflow](../README.md) for the task-level view
and [release evidence and limits](RELEASE-NOTES-5.1.1.md) for the current package.

## More from 7.0: summaries, handoff, proactive memory and process-memory housekeeping

- **Episode summaries have a fixed shape.** With six-column generation on, a session summary has six fields (what the user is trying to keep true, decisions with reasons, evidence anchors, paths that were rejected, blockers and next steps, time and progress state); an update touches only the entries it changes; a summary that fails the anchor check is retried once with the problem list and otherwise marked `schema_incomplete`. Day, week and project summaries can be rolled up deterministically from them. A scheduler (`events/summarize_pending.py`) generates missing summaries within a budget; old-format summaries stay and only roll up in a degraded form.
- **Handoff cards.** After a context compaction the first prompt receives a card (goal, prohibitions that are never truncated, decisions, progress, next steps, rejected paths). Without a summary EP builds a smaller card from the raw events, marks it degraded and does no model call; such a card is a hint, and prohibitions in it should be confirmed with the user.
- **Forward intents and proactive memory.** Plans the user dated in their own words are extracted from summaries into an append-only store and can be looked up when due; a proactive decision function chooses among staying silent, preloading, a short briefing (at most three items) and an interruption (separately switched), and records every decision, including "do not speak", in shadow mode. The hook side is wired (`host-adapter/lib/forward_entry.py`): it calls them only when `EP_FORWARD_INTENTS` or `EP_PROACTIVE_MODE` is set in the host hook process environment, and due intents are injected as a separate small block (`shadow` only logs the decision); both are unset by default, so by default nothing is surfaced to the model.
- **Process memory.** Writes can go to an append-only journal instead of rewriting the whole store each time; an optional derived view keeps raw tool receipts out of retrieval; skills can carry version fields and be rolled back by version; a distillation gate and a trust partition decide what may become a skill; the loading policy gives success experience at task start and troubleshooting experience only when the matching fault appears. All of these are off by default; what each needs is in the [configuration reference](CONFIG-REFERENCE.md).
- **Preferences**: conflict pairing, outcome-signal evidence, promotion from the situational to the stable layer and a read-only effectiveness report were added; see [ARCHITECTURE-v7.md](ARCHITECTURE-v7.md#11-preferences-second-round) and the limits in [KNOWN-LIMITATIONS.md](KNOWN-LIMITATIONS.md).
