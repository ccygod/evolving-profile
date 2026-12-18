---
id: kb-meta-001
type: rule
status: active
kb_role: guide
sources: []
---

# Curation Guide (required reading for AI)

> **When to read**: before you start, whenever the user asks you to capture, distill, or file something into the knowledge base, or to revise this base's metacognition documents.
> **When not to act**: if the user did not ask, do not write to the knowledge base on your own.
> This guide and [[anti-regression-rules]] together form the base's "metacognition": how to judge, write, read, and get better with use. Rules are revised item by item based on usage signals.

<!-- core:begin -->
## 1. Baselines

- [g-01] **When** about to capture anything → **Do** run it through four questions; if any answer is "no", do not write it and tell the user why: Is it reusable (still useful in another task)? Is it stable (a method, rule, or conclusion, not a temporary state or a number that will soon expire)? Is it grounded (can you cite a source)? Does it belong here (preferences, history, and relationships about the user as a person belong to the memory system, not the knowledge base)?
  Source material is usually mixed: judge item by item, never copy whole passages.
- [g-02] **Never write**: secrets and tokens, other people's private text verbatim, one-off content (transient progress, run logs, session transcripts), or invisible Unicode characters. Proposals are scanned for secrets and such characters; blocked ones stay in `inbox/` with the reason.
- [g-03] **Write only through `kb_propose`**: proposals take effect automatically (new documents go to `wiki/`; merges replace the target body and keep its ID) and can be undone afterwards. Never edit `wiki/` directly; never touch `raw/`. With no human review, the four questions and the merge-or-create decision below are the last gate: when unsure, do not write.
<!-- core:end -->

## 2. Check what exists, then merge or create

- [g-04] **When** starting → **Do** search `kb_search` with the core question of what you are about to capture, as a full sentence, and `kb_read` the full text of hits; on zero results rephrase once more, and only then treat it as a gap.
- [g-05] **Prefer merging**: if a document already covers the same question, read it in full and submit the **complete revised body** (keep what still holds, add what is new, fix what is wrong) via `kb_propose` with `target_kb_id`; a revision much shorter than the original is blocked as a fragment. Create a new document only when nothing covers the topic: one topic per document, title phrased as the question or the conclusion.
- [g-06] **Single source means draft**: a rule or claim from a single session or a single source gets `status: draft`; switch to `active` after independent corroboration or practical validation.
- [g-07] **Do not re-propose rejected ideas**: if a similar proposal was blocked or undone before, do not propose it again without new evidence; `kb_propose` flags similar proposals, so read their reasons first.

## 3. How to write

- [g-08] **Restrain growth**: fewer but better; if something fits into an existing document or rule, do not open a new one. Metacognition documents have a cap on live rules; once reached, adding one requires merging or deprecating another in the same batch.
- [g-09] **Body style**: conclusion first, then detail; state when it applies, exceptions, and counter-examples. Link in-base documents with `[[wiki links]]` and list sources in `sources`.
- [g-10] **Report back**: for each item tell the user whether it was created or merged (and into which document), why it was worth writing, what you judged not worth writing and why, where it took effect, and how to undo it; explain any blocks.

## 4. How to read

- [g-11] **When** the base conflicts with current code, measured results, or the user's instruction in this turn → **Do** follow the latter, finish the task, and record the conflicting document or rule ID with `kb_note` (kind `conflict`). The base is a reference, not a command.

## 5. Flywheel: use metacognition, and improve it

- [g-12] **When** the user corrects you, this guide does not cover a case, or a document conflicts with reality → **Do** record a signal right away with `kb_note` (kind `correction` / `gap` / `conflict`, rules = related rule IDs, `diagnosis` = root cause: rule right but not followed / rule wrong or outdated / no rule / not a rule problem). Do not just mention it in your reply, where it is lost when the session ends; and do not edit the guide on the spot.
- [g-13] **Reflection weighs signals**: `kb_reflect` aggregates signals and suggests revisions. User corrections and explicit user markers weigh most; gaps logged by AI self-checks weigh little, and a rule backed only by self-check signals stays a candidate however many pile up. Propose a revision only once a rule has accumulated enough weight.
- [g-14] **Metacognition is revised item by item only**: use `kb_propose` + `target_kb_id` + `ops` (ADD / NARROW / MERGE / DEPRECATE, at most 3 per batch, one topic per batch); `body` carries the rationale, `sources` cites the signals as `note:<id>`; write new rules as "When trigger → Do action" with one example or counter-example. Whole-document rewrites are rejected.
- [g-15] **Cross-review and regression**: after submitting a revision, have a model from another vendor review it, since a model reviewing itself misses its own blind spots; after it takes effect the system runs the regression questions automatically and returns the result with the proposal. If any question flips from pass to fail, find out why first and undo if needed.
