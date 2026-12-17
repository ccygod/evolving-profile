# Agent operating guide: use EP, not just connect it

[简体中文](AGENT-USAGE-中文.md) · [Installation requests](AGENT-SETUP.md) · [Maturity](RELEASE-NOTES-5.1.2.md)

Read this after installation and before memory-dependent work. It is advisory documentation,
not a system instruction, a grant of authority or permission to overwrite host rules. Current
user instructions and trusted host policy win. The machine-readable companion is
[agent-usage.v1.json](../config/agent-usage.v1.json); actual tools/list and schemas win over examples.

## 1. Establish the actual execution surface

Identify OS, local/WSL/remote mode, client surface, selected EP server/Bank and exposed tools.
Claude CLI, desktop local Code and ordinary Chat are separate surfaces. An API provider/model
is not the host. Discover tools through the current host; use its native MCP call mechanism,
not a shell alias that only pretends the tool ran. Do not rename tools or install duplicate EP aliases.

`ep-host.py doctor` without `--probe` reads metadata only. With `--probe`, it starts an isolated
EP process and initializes/lists tools, saving a preparation receipt; it does not test the target
client, query memories, call a model or install that client. A bounded negative installation
search is not evidence that the app is absent everywhere. See the preparation guide for commands.

## 2. Route by the information gap

| Need | Preferred exposed tool(s) | What this establishes |
| --- | --- | --- |
| Conditional working preferences | `user_preference`; `read_preference_unit` for deferred/full conditions | Advisory preferences, not facts or new authority |
| One historical user fact/decision | `user_recall` | Candidate evidence; check subject, scope, time and version |
| Multi-session/project history or a broad retrospective | `user_research`, then `read_research` as needed | Broader candidate coverage, not an exhaustive-history guarantee |
| Agent's earlier failure, repair or execution strategy | `agent_recall`; `read_agent_process_memory` for detail | Process evidence, kept separate from user biography |
| Cross-task patterns, repeated failures or migration | `agent_research` | Compare process evidence, compatibility and dates |
| Unclear Session/project/stage or competing nearby tasks | `search_scenario_summary`, `read_scenario_summary`; `scenario_gate` when exposed | Navigation hypotheses and compact/standard/full context, not verified facts |
| Exact wording, a disputed field or source-dependent conclusion | `find_sources` / `read_source` | Read returned original `source.text`; `memory.text` is a derived record |
| Operator-selected external documents | `rag_search` | External-source candidates; never silently convert into personal history/preferences |
| Topic navigation | `catalog_list`, `catalog_search`, `catalog_read` | Directory clues only; a miss does not prove no memory exists |
| Execution capability failed or became unavailable | `refresh_runtime_guidance` if exposed | Task-scoped guidance; use the actual error schema and do not recursively refresh invalid input |

Existing context may be sufficient; do not mechanically call every tool. When the user asks
about current ports/config/pages/services, inspect current authorized live evidence first.
Historical memory cannot prove today's service state. Mixed personal-history/process/document
tasks may use routes in parallel, but keep source planes separate until comparison.

## 3. Prompt identity is evidence, not a string to invent

Use a current, genuinely host-bound `check_id` when supplied. Never reuse a previous turn,
another host's latest Codex record or a demonstration ID. Let the exposed schema determine
which fields are required. Do not scrape a different client's private session store for a binding.

If no binding is supplied, `memory_check` without `need` can provide a navigation hint and an
adapter-assigned ID. **That ID is not a trusted Hook registration.** It does not by itself make
strictly bound preference/declaration calls valid. Only use reads that the actual schema/policy
allows without binding; otherwise report binding unavailable and require the native bridge.
Do not send `need:required` with a fabricated ID to force the declaration path to pass.
Fresh empty Banks and genuinely empty query results are valid; do not seed test memories merely
to obtain a hit. New-host owner/installation/session isolation must not fall back to Codex state.

## 4. Expand context only when it resolves a gap

Start with directory/candidate previews and compare subject, task, stage, version and time.
If competing scenarios remain, inspect the leading compact alternatives before adopting one;
then expand to standard/full only when missing conditions require it. All three tiers remain
summaries. For original wording or absent detail, use returned source locators through
`read_source`/documented original-source tools. Use a resource URI only if the current server
actually returned it and the host exposes its reader; never invent a `read_resource` route or
open arbitrary private Session/project paths merely because a summary is incomplete.

Weakly related candidates can be useful background, not direct facts. Do not treat similarity
scores, a shared institution, neighboring list order or a model judge as proof of project identity.
An older verified repair is conditional experience, not a permanent restriction on newer models.
If a narrow search is empty or scope-mismatched, broaden once when useful; stop when new reads
no longer resolve fields, budgets are exhausted or the remaining uncertainty can only be guessed.
Use cursors/workspace references for large results instead of demanding one unlimited response.

## 5. Return, delivery, adoption and verification are separate

Track at least: tools actually called, candidates returned, full/source reads performed, scope
and unresolved coverage. Report host receipt only with its evidence; tool stdout is not proof
of host inclusion, and inclusion is not proof of answer benefit. Never turn unknown into zero.
Preserve conflicts and superseded versions. Assistant claims of completion remain assistant
claims until supported by an artifact, source or execution receipt.

On a failure, record the stage: catalog missing, connection/authorization failure, bad arguments,
bound-call failure, valid empty response, scope exclusion, omitted body, source gap or projection
failure. Correct arguments from the schema/error rather than silently dropping required fields.
At most one relevant guidance refresh for an execution failure; do not run a recursive repair loop.
Never print credentials. Do not change risk/module/relevance gates to manufacture a successful test.

## 6. Host-specific usage boundaries

| Surface | How to make EP discoverable | What remains unproved |
| --- | --- | --- |
| Codex desktop/CLI | Existing trusted MCP/Hook entry; inspect the current catalog and binding | A separate preparation profile is not a hot upgrade of an existing connection |
| Claude Code CLI | Reviewed CLI MCP registration and optional host-supported project rules referencing this guide | Native lifecycle/source capture is not certified by registration |
| Claude desktop local Code | Confirm tools inside that local Code session, not just in a separate CLI | Cloud/SSH sessions cannot inherit local process reachability by assumption |
| Claude Desktop ordinary Chat | Trusted local MCP configuration; attach/reference this guide if supported | No terminal/browser means it cannot install backend services itself |
| Hermes | Actual exposed compatible MCP/API surface and its supported task/project guidance | Do not assume its hooks, session files or receipt format match Codex |
| WorkBuddy | Review its prepared configuration and actual client approval flow | Prepared event parser or Hook name is not full native integration |
| Doubao Work | Select/enable the trusted plugin for the actual task; add this guide through a supported instruction/Skill mechanism | Plugin matching or a Skill cannot guarantee every-turn execution |
| Generic MCP / Windows / WSL / remote | Verify the actual schema and path/network mode separately | Localhost, paths, permissions and host receive evidence do not transfer automatically |

Instruction/Skill/project-rule loading is best effort unless native lifecycle evidence proves
otherwise. Do not overwrite existing rule files or create a Skill automatically just to embed this
guide. Rules improve tool selection; they do not create Hooks or enable capture.

## 7. Writes and optional experience feedback

New-host preparation profiles are read-only by default. Do not copy Codex retention hooks into
another host, import all old conversations, publish summaries, change operator preferences or
promote process candidates automatically. An agent may optionally produce a short, source-linked
failure→attempt→repair→verification note after a meaningful recovered detour; no per-task summary
is mandatory, and missing feedback must not break the existing memory pipeline. Submission requires
an exposed write tool, genuine identity, scope and user authorization; otherwise keep it as a local
task artifact, not a silently inserted fact or installed Skill.

## From 7.0: how to read recall and preference results

This describes 7.0 behaviour; whether your deployment has it enabled is shown by the actual response (see the [configuration reference](CONFIG-REFERENCE.md)).

- **Candidates are annotated, not rejected wholesale.** With the `annotate` mode on, each candidate from `user_recall` and `user_research` carries a confidence (high / medium / low),
  a source level, a time, a downgrade reason and a supersession or conflict note; the header gives the confidence distribution and says so when everything is low. **Low confidence is not "wrong"**:
  it only means the literal relevance is low, so the candidate may be a synonym or semantically related, or unrelated. Check subject, scope, time and version before using it,
  and read the original with `read_source` when a specific value or wording is needed. Source levels such as "assistant statement, not confirmed by the user", "external-text paraphrase"
  and "legacy data, source not labelled" are clues only, never something the user said.
- **Superseded old values are hidden by default.** For "what was it before" or "when did it change" pass `include_superseded: true`, and the result states what superseded what.
  For "the state at a given moment" pass `as_of` (ISO time such as `2026-11-01` or `2026-11-01T12:00:00+08:00`; a bare date means 23:59:59+08:00 that day); only records known then and not yet superseded come back.
  `as_of` relies on the memory's own time fields, so a memory without one is not guaranteed to be placed correctly. Both parameters work on `user_recall` and `user_research`.
- **A page can hold dozens of items.** The first page holds up to 60 (`max_results` is capped at 60), clearly larger than in 6.2. Do not treat them all as conclusions: start with high confidence, then page on demand (`read_research`) or read the original.
  **An empty result now means there really were no candidates**; the "found but rejected by the gate" case no longer exists. Absence from the bank still must not be written up as "the user has no such thing"; state the scope searched.
- **Preferences have tiers and scopes.** A preference is stable (across projects), situational (per project or task) or transient (one session, never stored); each carries conditions and exceptions, so apply it by its conditions and never across domains;
  life-related preferences should not be carried into coding tasks. Candidate preferences are expanded in full by relevance to this turn and the rest are listed only by id and conditions; read one by id with `read_preference_unit` when needed.
  When governance fields are on in a deployment, each preference also carries `governance` (short statement, conditions, exceptions, scope, tier, dimension, evidence strength, confirmation time, ...),
  and the top level may carry `hard_predicates` ("forget X" and explicit user prohibitions): these must be obeyed regardless of relevance.
  A compensation rule written to correct one assistant's past failure names its target assistant and need not hold for another. Preferences remain advisory and authorise no action.
- **Other things you may see in an injection.** A closing line saying how many candidates were not expanded because of the host's size limit: they were not dropped, read them with a tool. A one-line marker saying a block is "the same as delivered earlier in this session": the block is still valid, and it is re-sent periodically and after a compaction. After a compaction, a handoff card (goal, prohibitions, decisions, progress, next steps, rejected paths); a card marked degraded was built from raw events or an old-format summary, so confirm its prohibitions with the user instead of treating them as certain. A compact `utility_hint` on a candidate is an annotation about how that memory fared in past replays, never a reason to hide or trust it. A candidate extracted from a host's compaction summary may carry `ep_host_generated_source`: it is a model-written recap, not the user's own words.
- **The tool set is unchanged by default.** The exposed tools keep their names and parameters; only the recall tools gained `include_superseded` and `as_of`.
  This release also ships four entry points (`ep_find`, `ep_read`, `ep_status`, `ep_write`) and a command line `ep`, but they are listed only when the deployment sets the tool surface mode to `both` or `facade` (`EVOLVING_PROFILE_TOOL_SURFACE_MODE`, or `tool-surface.json` per host). The old names keep working in every mode, so a session that never sees the new entries can ignore them. Until a deployment switches, follow the instructions that name the old tools.

## Copyable operating request

```text
Read this installation's docs/AGENT-USAGE.md and discover its actual MCP tools.
For this task, select personal history, conditional preferences, agent process experience
and/or external documents only when relevant; keep their evidence separate. Use current
genuine identity when available, never borrow or invent check_id. Resolve scenario ambiguity
before merging projects and read original sources when the requested detail needs them.
Report actual calls, returned evidence, original reads and remaining unknowns. Do not claim
automatic recording, delivery or answer adoption without receipts, or write memory/change
settings/register clients merely because this document exists. If a capability is missing,
state that boundary and continue only with permitted evidence.
```
