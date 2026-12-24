"""Find the parts of a user-role message that the user supplied but did not say.

A user turn often carries material next to the user's own words: a pasted
document, a spreadsheet dump, command output, another agent's report. Stored as
a "user statement" it becomes independent user testimony, and later stages count
it as evidence of what the user believes or prefers. The spans returned here are
treated like quotations: still stored and retrievable, but not testimony.

Structure decides, never the topic:
  * fenced code blocks, complete ``<tag>...</tag>`` blocks, table and
    tab-separated rows are material wherever they appear;
  * in a long, many-line message the body is a paste, and only a short opening
    and closing paragraph are kept as the user's own words, together with the
    lines that are plainly spoken ("对吧", "你看", "我觉得"): dictation tools
    break long speech into many lines too, and the longest instructions of the
    user were filed as somebody else's text for it.
"""
from __future__ import annotations

import re

# A typed message is rarely both this long and this many lines; a paste is.
LONG_MESSAGE_CHARS = 1500
LONG_MESSAGE_LINES = 15
# In such a message the user's own request is a short paragraph at either end.
OWN_WORDS_PARAGRAPH_CHARS = 300

_FENCE = re.compile(r"(?ms)^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$")
_ELEMENT = re.compile(r"(?s)<([A-Za-z][\w.-]*)(?:\s[^<>]*)?>.*?</\1>")
_ROW = re.compile(r"(?m)^(?:[ \t]*\|.*\|[ \t]*|[^\n\t]*\t[^\n]*)$")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")


# Speech has these all over; of 90 long messages read on 2026-12-23 no pasted answer or document had them in number.
_SPOKEN = re.compile(r"对吧|是吧|明白吧|就是说|然后呢|呃|嗯|啊(?=[，,。！\s]|$)|呢(?=[，,？?])|吧(?=[，,。？?])|我觉得|我感觉|你看|你再|咱们?|那个|我现在|我想")
_MARKUP = re.compile(r"^\s*(?:#{1,6} |[-*•●⏺└├│>] ?|\*\*|\||[A-Za-z_]+[:=]|(?:Ran|Analyzed|Read|Edited|Searched) )")
SPOKEN_PER_1000 = 4.0
SPOKEN_GAP_LINES = 3  # plain lines between two spoken ones belong to the same speech


def _spoken_ranges(text: str) -> list[list[int]]:
    """Stretches of a long message that somebody said rather than pasted."""
    lines, start = [], 0
    for line in text.split("\n"):
        if line.strip():
            count = 0 if _MARKUP.match(line) else len(_SPOKEN.findall(line))
            lines.append((start, start + len(line), count, bool(_MARKUP.match(line))))
        start += len(line) + 1
    groups: list[list[int]] = []
    for index, (_a, _b, count, _m) in enumerate(lines):
        if not count:
            continue
        between = lines[groups[-1][1] + 1:index] if groups else []
        if groups and len(between) <= SPOKEN_GAP_LINES and not any(marked for *_x, marked in between):
            groups[-1][1] = index
        else:
            groups.append([index, index])
    if groups:  # a plain line or two before the first and after the last word of the speech
        if groups[0][0] <= SPOKEN_GAP_LINES and not any(marked for *_x, marked in lines[:groups[0][0]]):
            groups[0][0] = 0
        if len(lines) - 1 - groups[-1][1] <= SPOKEN_GAP_LINES and not any(marked for *_x, marked in lines[groups[-1][1]:]):
            groups[-1][1] = len(lines) - 1
    out = []
    for first, last in groups:
        said = lines[first:last + 1]
        hits = sum(count for _a, _b, count, _m in said)
        if hits >= 3 and 1000 * hits / sum(b - a for a, b, *_ in said) >= SPOKEN_PER_1000:
            out.append([said[0][0], said[-1][1]])
    return out


def _without(ranges: list[list[int]], kept: list[list[int]]) -> list[list[int]]:
    for a, b in kept:
        ranges = [part for start, end in ranges for part in ([start, min(end, a)], [max(start, b), end]) if part[1] > part[0]]
    return ranges


def _merge(ranges: list[list[int]]) -> list[list[int]]:
    merged: list[list[int]] = []
    for start, end in sorted(r for r in ranges if r[1] > r[0]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _paragraphs(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        spans.append((start, match.start()))
        start = match.end()
    spans.append((start, len(text)))
    return [(a, b) for a, b in spans if text[a:b].strip()]


def supplied_material_ranges(text: str) -> list[list[int]]:
    """Character ranges of ``text`` that are supplied material, merged and sorted."""
    value = str(text or "")
    ranges = [[m.start(), m.end()] for pattern in (_FENCE, _ELEMENT) for m in pattern.finditer(value)]
    ranges += [[m.start(), m.end()] for m in _ROW.finditer(value) if m.group(0).strip()]
    if len(value) >= LONG_MESSAGE_CHARS and value.count("\n") + 1 >= LONG_MESSAGE_LINES:
        paragraphs = _paragraphs(value)
        own = set()
        for index in (0, len(paragraphs) - 1):
            if paragraphs and paragraphs[index][1] - paragraphs[index][0] <= OWN_WORDS_PARAGRAPH_CHARS:
                own.add(index)
        body = [[a, b] for index, (a, b) in enumerate(paragraphs) if index not in own]
        ranges += _without(body, _spoken_ranges(value))
    return _merge(ranges)
