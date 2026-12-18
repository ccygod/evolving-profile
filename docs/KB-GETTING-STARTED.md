# Knowledge base: starting from zero

EP's knowledge base (the knowledge plane) mounts **your own** Markdown folders (Git-versioned): methods, long-form domain notes and rules. It is separate from EP's memory: memory is about *you* (preferences, history); the knowledge base holds structured knowledge and the rules of how work gets done.

A fresh install has no knowledge base. The console's Knowledge page shows an onboarding panel, the hooks inject nothing about the knowledge base, and `kb_status` returns `empty: true` plus setup instructions. Nothing errors and nothing points at someone else's documents.

## Three steps

1. Pick an empty folder for your primary library, e.g. `~/Documents/my-kb`.
2. Initialise it:

   ```bash
   ep kb-init ~/Documents/my-kb --lang en  # English starter
   ep kb-init ~/Documents/my-kb            # Chinese starter (default)
   # without the ep launcher: python3 host-adapter/ep-cli.py kb-init <folder>
   ```

   Or fill in the folder in the onboarding panel on the console's Knowledge → Overview tab.
3. Work with any AI host as usual; say "save this to the knowledge base" when something is worth keeping.

Initialisation creates the skeleton (`meta/` `wiki/` `raw/` `inbox/`), `AGENTS.md`, an index page, a starter *curation guide* (15 rules) and *anti-regression rules* (10 rules); runs `git init` and one commit; registers the folder as the primary mount (as a reference mount if a primary already exists); seeds a few starter regression questions when the golden set is empty; and builds the index. It is **idempotent**: existing files are never overwritten, only missing ones are added and the skipped ones are listed; an already registered folder is not registered twice.

## What happens afterwards, automatically

- **Retrieval**: the hook tells the AI that the library has relevant documents; the AI decides whether to call `kb_search` / `kb_read`.
- **Capture**: the AI reads the curation guide (worth keeping? merge or new?) and writes with `kb_propose`. After the secret scan and pre-commit checks the proposal **takes effect automatically** and can be undone for 24 hours in the console. No review by you.
- **Friction signals**: user corrections, gaps in the guide and conflicts with reality are logged with `kb_note`.
- **Automatic reflection**: once enough signals accumulate (5 by default), one model drafts per-rule patches (numbered entries only, never whole-document rewrites), a model from another family reviews them, and patches that pass the evidence gate, rule budget and mechanical checks take effect; they can be undone for 7 days. You keep only the undo.
- **Regression**: the golden questions re-run after every revision; revisions that lower the hit rate are reverted automatically.

## How the meta documents are found (role resolution)

The flywheel needs to know which document is the curation guide and which is the anti-regression rulebook. EP hard-codes no library names or document ids; it resolves roles in this order (`ep kb-roles` prints the result and what is missing):

1. `roles` in the knowledge-plane config: `{"guide": {"mount": ID, "kb_id" or "path": ...}, "anti_regression": {...}, "extra_meta_docs": [...], "evidence_docs": [{"kb_id", "topic"}]}`.
2. Front matter `kb_role: guide | anti_regression | evidence` (the starter templates use this).
3. Conventions: a numbered document in the primary mount's `rules_docs`, a file named like a guide / anti-regression rulebook, or documents whose entries use the `g-` / `r-` prefixes; files in a reference mount's `rules_docs` named like an anti-regression or evolution rulebook are registered as that library's own rules (revised by its own process, never by automatic reflection); evidence documents default to the other documents cited by the two meta documents.

Unresolved roles appear in `roles.missing` (and at the top of the console's Flywheel tab). Every feature degrades gracefully: no "read the guide first" reminder, and the reflection instructions say what is missing.

## Already have a Markdown library?

- Use it as the primary: `ep kb-init <existing folder>` only adds what is missing and never overwrites; once the guide and rules are in place the flywheel runs. Your files stay as they are.
- Search only, no writes by EP: add it as a reference mount in Knowledge → Settings (`role: reference`, `write_mode: own_process`).

## Console tabs

With no library the console keeps only Overview (onboarding), Structure (generic explanation), Flywheel (empty-state note), Logs and Settings; Browse, Graph, Search, Hot docs, Review & undo, Health, Index, Retrieval quality, Governance and EP links appear once a library exists.
