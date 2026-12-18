# Knowledge Base Entry (for AI)

> A knowledge base kept as Markdown + Git, holding **structured domain knowledge, methods, and atomic rules**. Preferences, history, and relationships about the user as a person are handled by the memory system and do not belong here.

## 1. Layout
- `meta/`: the index and the metacognition documents ([[curation-guide]], [[anti-regression-rules]]).
- `wiki/`: all compiled content, classified by the frontmatter `type`, not by subfolders.
- `raw/`: source material (excerpts, research originals, snapshots), **read-only**: never edit or delete.
- `inbox/`: proposals blocked by safety checks stay here with the reason.

## 2. Reading
- Ask `kb_search` in full sentences; `kb_read` the full text of hits before drawing conclusions.
- When the base conflicts with current code, measured results, or the user's instruction in this turn, follow the latter and record a conflict signal with `kb_note`.

## 3. Writing
- Write only when the user asks you to capture something; read [[curation-guide]] first.
- Write only through `kb_propose`: proposals take effect automatically and can be undone; never edit `wiki/` directly, never touch `raw/`.
- Metacognition documents accept per-rule patches (`ops`) only, under [[anti-regression-rules]].
- Never write secrets, tokens, other people's private text, or one-off content.

## 4. Logging friction
- When the user corrects you, a document misses a case, or a document conflicts with reality, record it right away with `kb_note` (kind correction / gap / conflict). Once enough signals accumulate, the system reflects and revises the metacognition documents item by item.

## 5. Document fields
Every page under `wiki/` starts with YAML frontmatter containing at least `id`, `type` (concept / method / domain / rule / source / index), `status` (draft / active / stale / superseded), and `sources`.
