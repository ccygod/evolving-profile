---
id: kb-meta-002
type: rule
status: active
kb_role: anti_regression
sources: []
---

# Anti-Regression Rules

> Baselines for how all knowledge and rules in this base evolve, including revisions to the metacognition documents ([[curation-guide]] and this one). The goal is an upward spiral, not drift.

<!-- core:begin -->
## 1. Baselines

- [r-01] **Three-layer separation against overfitting**: keep cross-model, cross-project principles apart from snapshots of a specific model or tool (always with a verification time) and from single-project specifics (case material only, never promoted to global rules).
- [r-02] **Revise item by item, never rewrite whole documents**: metacognition documents accept only per-rule patches (add / narrow / merge / deprecate, at most 3 per batch); the system moves the original text of narrowed or deprecated rules into a "history" section at the end. Rules in the core section are revised the same way, but because their reach is largest, the rationale and evidence must be stronger.
- [r-03] **Everything is undoable; evidence is never physically deleted**: each change that takes effect is its own commit and can be undone in one step; signal logs and `raw/` source material are append-only, so every rollback has a trail.
<!-- core:end -->

## 2. Revision thresholds

- [r-04] **Adding a rule has the highest bar**: cited signals are first folded into independent evidence units (same host, same day counts once), and a new rule passes only once the evidence gate is met; a single correction does not create a new rule unless it touches a hard line (data destruction, fabrication), in which case mark the patch `severity: hard`. Single-source observations stay candidates and are not promoted.
- [r-05] **Narrow, merge, or deprecate before adding**: every change must point to a concrete signal or case. When most signals say "the rule is right but was not followed", do not add another rule — it will not be followed either; narrow the existing rule into something more actionable, or move it to where the action happens (tool return values, hook reminders).
- [r-06] **Never loosen existing gates**: you may tighten, add exceptions, or add counter-examples; loosening an existing rule requires a written rationale grounded in an explicit instruction from the user.

## 3. Verification and evolution

- [r-07] **Changes must not make things worse**: run the regression questions after every revision; the hit rate must not drop. If a question flips from pass to fail, find out why first and undo if needed.
- [r-08] **Constraint rules record the model weakness they patch**: any rule that makes decisions for the model or limits how it works states which model weakness it compensates for; when switching primary models, review these as a group, and narrow or deprecate those whose original failure no longer reproduces.
- [r-09] **Hardening ladder**: **When** a rule keeps failing even though it is followed, or a violation is costly → **Do** escalate step by step: document rule → hook reminder → tool argument validation or commit guard; guards that replay shows are no longer needed step back down. Keep the total number of deterministic hard constraints small; merge before adding. Counter-example: adding a new block for every mistake until false positives get the whole thing switched off.
- [r-10] **Grow from real pain**: the worst decay of a knowledge base is not too few rules but rules and fields so heavy that nobody maintains it; start with the minimal structure, add guards only for real pain points, and retire stale patches regularly.
