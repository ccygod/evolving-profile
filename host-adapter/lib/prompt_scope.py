"""Search with what the user asked, not with everything the user pasted.

A long paste (another agent's answer, a log, a table) used to be read as the question itself.
Words inside it chose the kind of search, became the named entities and were cut to the middle-less
480 tokens the search accepts, so one pasted log ran 12 searches in 19 seconds and returned nothing.

``scope`` splits such a prompt into the user's own words and the material. The own words decide the
kind of search. A few key points of the material (labels, headings, titles, bold names, file names)
go along as search words, so the search still knows what the paste is about.

What stays whole:
  * short prompts;
  * a paste that reads like speech. Dictated questions often arrive inside ``<pasted_content>``, so
    the tag alone proves nothing; only the layout of a document, a log or a table does.
A prompt that is only material is searched by its key points, as one plain lookup.

``EP_PROMPT_SCOPE=0`` turns this off.
"""
from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
from dataclasses import dataclass

MARK = "\n粘贴材料要点："
MIN_CHARS = 900             # below this the whole prompt fits into one search
OWN_LINE_CHARS = 300        # an untagged paste keeps this much of its first and last line as own words
POINTS_CHARS = 320
POINT_CHARS = 48
MIN_LAYOUT_LINES = 5

_HOST_BLOCK = re.compile(r"<(system-reminder|task-notification|side-sessions-event|ci-monitor-event)\b[^>]*>.*?(?:</\1\b[^>]*>|\Z)", re.S)
_PASTE = re.compile(r"<(pasted_content|agent-message|bash-stdout|bash-stderr|tool_result)\b[^>]*>(.*?)(?:</\1\b[^>]*>|\Z)", re.S)
# Lines an agent's activity log is made of; they name tools, not the subject.
_LOG = re.compile(r"^\W*(?:Ran|Analyzed|Searched|Edited|Created|Viewed|Explored|Used MCP tool|Read|Listed|Traceback|File \"|at )\b.*$|^\s*(?:\d{4}-\d\d-\d\d[T ])?\d\d:\d\d:\d\d\b.*$")
_LAYOUT = re.compile(r"^\s*(?:#{1,6}\s|\|.*\||```|~~~|---+\s*$|[-*]\s+\*\*|\d+[.、]\s*(?:\*\*|【)|>\s)|\t|\*\*[^*\n]{2,}\*\*|\]\([^)\n]+\)")
_LABEL = re.compile(r"^\W*([\u4e00-\u9fffA-Za-z]{2,8}(?:名称|标题|主题|项目|课题|客户|单位))[：:]\s*(\S.*)$")
_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_NAMED = re.compile(r"《([^》\n]{2,40})》")
_BOLD = re.compile(r"\*\*([^*\n]{2,60})\*\*")
_FILE = re.compile(r"([^\s/\\'\"“”‘’「」（）()\[\]<>|`：:，。]{3,60})\.(?:docx?|xlsx?|pptx?|pdf|md|html?|csv|py|json)\b", re.I)
_DIRECTORY = re.compile(r"/([^\s/'\"“”‘’()\[\]<>|`]*[\u4e00-\u9fff][^\s/'\"“”‘’()\[\]<>|`]*)(?=/)")
_CODE_NAME = re.compile(r"[A-Za-z]{0,8}[\d_]{4,}\w*")   # ids and dated exports name nothing
_MARKUP = re.compile(r"[*`#>|]+|\[([^\]\n]*)\]\([^)\n]*\)")


def enabled() -> bool:
    return os.environ.get("EP_PROMPT_SCOPE", "1").strip() != "0"


@dataclass(frozen=True)
class Scope:
    own: str        # the user's own words; empty when the prompt is only material
    points: str     # key points of the material; empty when nothing was set aside or it names no subject
    original_chars: int

    @property
    def narrowed(self) -> bool:
        return bool(self.points) or len(self.own) < self.original_chars

    @property
    def intent(self) -> str:
        """The text that decides what kind of search this is."""
        return self.own or self.points

    @property
    def text(self) -> str:
        """The text to search and compare with."""
        return f"{self.own}{MARK}{self.points}" if self.own and self.points else self.intent

    def receipt(self) -> dict:
        return {"narrowed": self.narrowed, "material_only": self.narrowed and not self.own,
                "original_chars": self.original_chars, "own_chars": len(self.own), "point_chars": len(self.points)}


def _is_layout(line: str) -> bool:
    return bool(_LOG.match(line) or _LAYOUT.search(line))


def is_material(text: str) -> bool:
    """True when the layout is that of a document, a log or a table rather than of speech."""
    lines = [line for line in text.splitlines() if line.strip()]
    marked = sum(1 for line in lines if _is_layout(line))
    return marked >= MIN_LAYOUT_LINES or (len(lines) >= 3 and marked * 2 >= len(lines))


def key_points(material: str, *, opening: bool = False) -> str:
    """What the material is about, in its own words and at most ``POINTS_CHARS`` long.

    ``opening`` puts the first line in front; with no words of the user's own it names the subject.
    """
    lines = [line for line in material.splitlines() if line.strip() and not _LOG.match(line)]
    body = "\n".join(lines)
    if "%" in body:
        body = urllib.parse.unquote(body)
    found = lines[:1] if opening else []
    found += [m.group(2) for m in map(_LABEL.match, lines) if m]
    found += _DIRECTORY.findall(body)[:4]
    found += _NAMED.findall(body)
    found += [m.group(1) for m in map(_HEADING.match, lines) if m]
    found += _FILE.findall(body)
    found += _BOLD.findall(body)
    if len(found) < 3:  # plain text: its opening and its end usually name the subject
        found += lines[:2] + lines[-1:]
    points: list[str] = []
    used = 0
    for raw in found:
        value = " ".join(_MARKUP.sub(lambda m: m.group(1) or " ", raw).split()).strip(" ，。；：:、“”\"'")[:POINT_CHARS]
        if len(value) < 2 or _CODE_NAME.fullmatch(value) or any(value in kept for kept in points):
            continue
        shorter = next((i for i, kept in enumerate(points) if kept in value), None)
        if shorter is not None:  # the longer name says more
            used += len(value) - len(points[shorter])
            points[shorter] = value
            continue
        if used + len(value) > POINTS_CHARS:
            break
        points.append(value)
        used += len(value) + 1
    return "；".join(points)


def _split_untagged(text: str) -> tuple[str, str]:
    """The first and last line of an untagged paste are where the user speaks."""
    lines = text.splitlines()
    filled = [i for i, line in enumerate(lines) if line.strip()]
    if len(filled) < 4:
        return text, ""
    ends = [i for i in (filled[0], filled[-1]) if not _is_layout(lines[i])]
    own = [lines[i].strip()[:OWN_LINE_CHARS] if i == filled[0] else lines[i].strip()[-OWN_LINE_CHARS:] for i in ends]
    return "\n".join(own), "\n".join(line for i, line in enumerate(lines) if i not in ends)


def scope(prompt: str) -> Scope:
    text = str(prompt or "").strip()
    whole = Scope(text, "", len(text))
    if not enabled() or len(text) < MIN_CHARS or MARK in text:
        return whole
    said = _HOST_BLOCK.sub("\n", text).strip()
    material: list[str] = []

    def set_aside(match: re.Match) -> str:
        if not is_material(match.group(2)):
            return "\n" + match.group(2).strip() + "\n"
        material.append(match.group(2))
        return "\n"

    own = _PASTE.sub(set_aside, said).strip()
    if len(own) >= MIN_CHARS and is_material(own):
        own, rest = _split_untagged(own)
        material.append(rest)
    points = key_points("\n".join(material), opening=not own) if material else ""
    if not points and (not material or not own):  # a bare activity log names no subject: the own words are enough
        return whole
    return Scope(own, points, len(text))


def plan_scoped(build, query: str, context: dict, compact) -> dict:
    """Plan from the user's own words, then let the first search and the admission see the key points too.

    ``build(query, context)`` makes the plan and ``compact(text)`` bounds one search text.
    """
    original = str(context.get("full_prompt") or query or "")
    scoped = scope(original)
    if not scoped.narrowed:
        return build(query, context)
    raw = context.get("raw_user_prompt")
    # The Hook guessed its routing hints from the whole message, paste included.
    hints = {**dict(context.get("contextual_intent") or {}), "routing_hints": {}}
    narrowed = {**context, "full_prompt": scoped.intent, "raw_user_prompt": scoped.intent,
                "contextual_intent": hints, "material_only": not scoped.own}
    plan = build(scoped.intent, narrowed)
    plan["full_prompt"] = scoped.text
    # Two pastes with the same short question are two different requests.
    plan["query_fingerprint"] = hashlib.sha256(original.strip().encode("utf-8")).hexdigest()[:16]
    plan["_whole_prompt"] = original
    if raw:
        plan["raw_user_prompt"] = raw
    # Every search carries the key points: "anything useful in this reply?" alone matches everything.
    widened = [compact(scoped.text + text[len(scoped.intent):] if text.startswith(scoped.intent) else text)
               for text in plan.get("queries") or []]
    if widened:
        plan["queries"] = [text for text, _ in widened]
        plan["query_metrics"] = [metric for _, metric in widened]
    plan["prompt_scope"] = scoped.receipt()
    return plan


def whole_prompt(plan: dict, query: str) -> str:
    """The unscoped text, for the user's standing rules: matching their keywords is local and instant,
    and a rule about what the paste contains applies although the user did not repeat the words."""
    return str(plan.get("_whole_prompt") or query)
