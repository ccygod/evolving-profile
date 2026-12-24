"""Mental models as a paged, entry-level review view (EP 7.0 M2, E4).

A mental model is a summary for people and models to read, not a source of truth that is
rewritten wholesale. This module adds three things on top of :mod:`.structured_doc`, none of
which needs a schema change (everything lives in ``mental_models.structured_content``):

* **entries** — every block is an entry with a stable id; it may carry ``sources`` (memory ids),
  ``confirmed_at`` and ``review`` (see :class:`.structured_doc.Block`);
* **pages** — the document is cut into pages of at most :data:`PAGE_MAX_CHARS` characters on
  section boundaries (a section larger than a page is split between blocks, and a block larger
  than a page between lines), with a table of contents. Pages are computed from the structure
  at read time, so they never go stale and the stored markdown keeps its exact form;
* **focused delta input** — a delta refresh sends the model the outline of the whole document
  (section ids, headings, entry ids with a short preview) plus the full text of only the
  sections most related to the new facts, bounded to one page. The model can still address any
  section by id; it just cannot be handed — and asked to reproduce — a 100k-character document.
  That is what made refreshes time out and overrun the output cap (E8).

Switch: ``EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES`` (default off). With it off, nothing here
is called by the refresh and the documents are byte-identical to before.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from .structured_doc import Block, Section, StructuredDocument, cited_ids, render_document, render_section

PAGE_MAX_CHARS = 10_000
FOCUS_MAX_CHARS = 10_000
PREVIEW_CHARS = 60
ENV_FLAG = "EVOLVING_PROFILE_API_MENTAL_MODEL_ENTRIES"


def entries_enabled() -> bool:
    return os.environ.get(ENV_FLAG, "").strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- pages


@dataclass
class Page:
    number: int  # 1-based
    section_ids: list[str]
    headings: list[str]
    markdown: str
    continued: bool = False  # starts in the middle of a section

    @property
    def chars(self) -> int:
        return len(self.markdown)


def _split_long_text(text: str, limit: int) -> list[str]:
    """Cut one fragment into pieces of at most ``limit`` chars, on line ends where possible."""
    if len(text) <= limit:
        return [text]
    out: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:  # a single overlong line: hard cut
            if cur:
                out.append(cur.rstrip("\n"))
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            out.append(cur.rstrip("\n"))
            cur = ""
        cur += line
    if cur:
        out.append(cur.rstrip("\n"))
    return [p for p in out if p]


def _heading_line(section: Section) -> str:
    return f"{'#' * section.level} {section.heading}" if section.heading else ""


def paginate(doc: StructuredDocument, max_chars: int = PAGE_MAX_CHARS) -> list[Page]:
    """Pages of at most ``max_chars`` characters each (always, whatever the input)."""
    pages: list[Page] = []
    cur_parts: list[str] = []
    cur_ids: list[str] = []
    cur_heads: list[str] = []
    cur_cont = False

    def size(parts: list[str]) -> int:
        return len("\n\n".join(parts))

    def flush() -> None:
        nonlocal cur_parts, cur_ids, cur_heads, cur_cont
        if cur_parts:
            pages.append(Page(len(pages) + 1, cur_ids, cur_heads, "\n\n".join(cur_parts), cur_cont))
        cur_parts, cur_ids, cur_heads, cur_cont = [], [], [], False

    for section in doc.sections:
        rendered = render_section(section).strip("\n")
        if size(cur_parts + [rendered]) <= max_chars:
            cur_parts.append(rendered)
            cur_ids.append(section.id)
            cur_heads.append(section.heading)
            continue
        flush()
        if len(rendered) <= max_chars:
            cur_parts, cur_ids, cur_heads = [rendered], [section.id], [section.heading]
            continue
        # a section larger than a page: split between blocks (and inside a block if needed);
        # every continuation page repeats the heading, marked "(cont.)"
        head = _heading_line(section)
        limit = max(200, max_chars - len(head) - 12)
        pieces = [piece for block in section.blocks for piece in _split_long_text(block.text, limit)]
        first_page = True
        for piece in pieces:
            if cur_parts and size(cur_parts + [piece]) > max_chars:
                flush()
            if not cur_parts:
                h = head if first_page else (f"{head} (cont.)" if head else "")
                cur_parts = [h] if h else []
                cur_ids, cur_heads, cur_cont = [section.id], [section.heading], not first_page
                first_page = False
            cur_parts.append(piece)
        flush()
    flush()
    return pages


def table_of_contents(doc: StructuredDocument, pages: list[Page] | None = None) -> list[dict[str, Any]]:
    pages = pages if pages is not None else paginate(doc)
    return [
        {"page": p.number, "chars": p.chars, "sections": [{"id": i, "heading": h} for i, h in zip(p.section_ids, p.headings)], "continued": p.continued}
        for p in pages
    ]


def render_toc_markdown(doc: StructuredDocument, pages: list[Page] | None = None) -> str:
    lines = []
    for entry in table_of_contents(doc, pages):
        heads = "; ".join(s["heading"] or "(intro)" for s in entry["sections"])
        lines.append(f"- p.{entry['page']}: {heads}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- entries


def count_entries(doc: StructuredDocument) -> dict[str, int]:
    blocks = [b for s in doc.sections for b in s.blocks]
    items = sum(len(re.findall(r"^\s{0,3}(?:[-*+]|\d+[.)])\s", b.text, re.M)) for b in blocks)
    return {
        "sections": len(doc.sections),
        "entries": len(blocks),
        "list_items": items,
        "with_sources": sum(1 for b in blocks if b.sources),
        "needs_review": sum(1 for b in blocks if b.review),
    }


def attribute_entries(
    before: StructuredDocument, after: StructuredDocument, source_ids: list[str], when: datetime | None = None
) -> int:
    """Stamp new or changed entries of ``after`` with the refresh's sources and time (in place).

    An entry whose id and text are unchanged keeps its metadata. Anything new or rewritten loses its
    review mark and gets the ids its text cites. When it cites none of this refresh's facts there is no
    telling which of them it rests on, so all of them are recorded too: a source too many costs a needless
    review, a missing one hides that the entry is outdated.
    """
    when_s = (when or datetime.now(UTC)).isoformat()
    supporting = {str(i) for i in source_ids}
    old = {(s.id, b.id): b.text for s in before.sections for b in s.blocks}
    stamped = 0
    for section in after.sections:
        for block in section.blocks:
            if old.get((section.id, block.id)) == block.text:
                continue
            cited = cited_ids(block.text)
            block.sources = sorted(cited) if cited & supporting else (sorted(cited) + sorted(supporting - cited))[:200]
            block.confirmed_at = when_s
            block.review = None
            stamped += 1
    return stamped


def release_entries(doc: StructuredDocument, handled_ids: set[str]) -> bool:
    """After a correction pass: entries stop citing ``handled_ids``, and lose the review mark if they cited one.

    The pass has looked at every entry with those facts in hand, so one it left standing was judged not to
    depend on them. True when anything changed.
    """
    touched = False
    for section in doc.sections:
        for block in section.blocks:
            if handled_ids.intersection(block.sources):
                block.sources = [i for i in block.sources if i not in handled_ids]
                block.review = None
                touched = True
    return touched


def mark_entries_for_review(doc: StructuredDocument, superseded_ids: set[str], reason: str) -> list[str]:
    """Flag every entry citing a superseded memory (in place). Returns the entry ids flagged."""
    flagged = []
    for section in doc.sections:
        for block in section.blocks:
            if block.review is None and superseded_ids.intersection(block.sources):
                block.review = reason[:300]
                flagged.append(block.id)
    return flagged


def clear_review_batch(doc: StructuredDocument, batch_id: str) -> int:
    cleared = 0
    for section in doc.sections:
        for block in section.blocks:
            if block.review and block.review.endswith(f"@{batch_id}"):
                block.review = None
                cleared += 1
    return cleared


# --------------------------------------------------------------------------- focused delta input


def _bigrams(text: str) -> set[str]:
    t = re.sub(r"\s+", "", text.lower())
    return {t[i : i + 2] for i in range(len(t) - 1)}


@dataclass
class FocusedInput:
    document_json: str  # what the delta prompt embeds as "the current document"
    focus_section_ids: list[str]
    chars: int
    outline_sections: int = 0
    notes: list[str] = field(default_factory=list)


def focused_document_json(
    doc: StructuredDocument, facts_text: str, max_chars: int = FOCUS_MAX_CHARS
) -> FocusedInput:
    """The bounded view of ``doc`` a delta refresh shows the model.

    Shape: ``{"version", "sections": [...], "outline": [...]}``. ``sections`` holds the full
    text of the sections most related to ``facts_text`` (character-bigram overlap), up to
    ``max_chars`` of rendered text; ``outline`` lists every other section with its id, heading
    and entry ids with a short preview, so the model can still add to or remove from them by id.
    """
    import json

    target = _bigrams(facts_text)
    scored = []
    for idx, section in enumerate(doc.sections):
        body = render_section(section)
        grams = _bigrams(body)
        score = len(target & grams) / (1 + len(grams) ** 0.5) if grams else 0.0
        scored.append((score, idx, section, len(body)))
    chosen: set[int] = set()
    used = 0
    for score, idx, section, n in sorted(scored, key=lambda x: (-x[0], x[1])):
        if n > max_chars:
            continue  # never inline a section that alone exceeds the page budget
        if used + n > max_chars:
            continue
        chosen.add(idx)
        used += n
    full = []
    rest: list[Section] = []
    for idx, section in enumerate(doc.sections):
        if idx in chosen:
            full.append(
                {
                    "id": section.id,
                    "heading": section.heading,
                    "level": section.level,
                    "blocks": [{"id": b.id, "text": b.text} for b in section.blocks],
                }
            )
        else:
            rest.append(section)
    # The outline shrinks until it fits one page too: previews, then shorter previews, then ids.
    outline: list[dict[str, Any]] = []
    for preview in (PREVIEW_CHARS, 24, 0, -1):
        outline = [
            {
                "id": section.id,
                "heading": section.heading,
                "level": section.level,
                **(
                    {"entries": len(section.blocks)}
                    if preview < 0
                    else {"blocks": [({"id": b.id, "preview": b.text[:preview]} if preview else b.id) for b in section.blocks]}
                ),
            }
            for section in rest
        ]
        if len(json.dumps(outline, ensure_ascii=False, separators=(",", ":"))) <= max_chars:
            break
    payload = {"version": doc.version, "sections": full, "outline": outline}
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return FocusedInput(
        document_json=text,
        focus_section_ids=[doc.sections[i].id for i in sorted(chosen)],
        chars=len(text),
        outline_sections=len(outline),
    )


FOCUS_NOTE = (
    "\n\nNOTE ON THE DOCUMENT ABOVE: it is a bounded view. \"sections\" are shown in full; "
    "\"outline\" lists the remaining sections with entry ids and a short preview only. You may "
    "target any section or entry id from either list, but only rewrite (replace_block / "
    "replace_section_blocks) text you can see in full. Never re-emit the whole document; emit the "
    "smallest set of entry-level operations."
)


def render_page(doc: StructuredDocument, number: int, max_chars: int = PAGE_MAX_CHARS) -> Page | None:
    pages = paginate(doc, max_chars)
    return pages[number - 1] if 1 <= number <= len(pages) else None


# --------------------------------------------------------------------------- reflect reads
#
# reflect's ``search_mental_models`` used to hand over whole documents (the largest is ~100k
# characters). With ``EVOLVING_PROFILE_API_REFLECT_MM_PAGED`` on it returns a table of contents with
# a short summary per page and the pages that best match the query; the model then asks for a page
# (``mental_model_id`` + ``page``). Whole-document reads stay available as ``full=true``.

ENV_REFLECT_PAGED = "EVOLVING_PROFILE_API_REFLECT_MM_PAGED"
SUMMARY_CHARS = 120
HIT_PAGES = 2


def reflect_paged_enabled() -> bool:
    return os.environ.get(ENV_REFLECT_PAGED, "").strip().lower() in ("1", "true", "yes", "on")


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip().lstrip("#-*+ ").strip()
        if line:
            return line
    return ""


def page_summaries(doc: StructuredDocument, pages: list[Page] | None = None) -> list[dict[str, Any]]:
    """One entry per page: number, size, headings and a short preview of the page's first line."""
    pages = pages if pages is not None else paginate(doc)
    out = []
    for p in pages:
        body_lines = [ln for ln in p.markdown.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        preview = _first_line(body_lines[0]) if body_lines else ""
        out.append(
            {
                "page": p.number,
                "chars": p.chars,
                "headings": [h or "(intro)" for h in p.headings],
                "summary": preview[:SUMMARY_CHARS],
            }
        )
    return out


def hit_pages(pages: list[Page], query: str, limit: int = HIT_PAGES) -> list[int]:
    """Page numbers whose text overlaps the query most (character bigrams), best first; ties by page."""
    q = _bigrams(query)
    if not q:
        return []
    scored = []
    for p in pages:
        overlap = len(q & _bigrams(p.markdown))
        if overlap:
            scored.append((-overlap / len(q), p.number))
    scored.sort()
    return [number for _, number in scored[:limit]]


__all__ = [
    "reflect_paged_enabled",
    "page_summaries",
    "hit_pages",
    "PAGE_MAX_CHARS",
    "Page",
    "paginate",
    "table_of_contents",
    "render_toc_markdown",
    "render_page",
    "count_entries",
    "attribute_entries",
    "mark_entries_for_review",
    "clear_review_batch",
    "focused_document_json",
    "entries_enabled",
    "render_document",
    "Block",
]
