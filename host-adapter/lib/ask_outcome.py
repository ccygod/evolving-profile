"""What came of an old request, delivered on the line under the request.

The closest memory to a question is often the last time the user asked it. ``speech_act`` brings the
answer along when retention happened to extract one as a memory of its own, which is rare. The work
ledger keeps the final answer of every finished turn, so this module looks the turn up there (same
session, the user's own words found in that turn's request) and quotes the opening of its answer.

The quote is the assistant's own report: it is labelled so, never replaces the user's words, takes only
room that is left in the packet, and is left out when the answer opens with nothing but an
acknowledgement or a state that has long passed ("still running"). Only requests the relevance judge
put close to the prompt get one. Requests that already got an outcome from ``speech_act`` are skipped, and so is the
running session, whose turns the reader has seen.

EVOLVING_PROFILE_ASK_OUTCOME: on (default) / off.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Iterable

from .bare_command import names_something
from .memory_background import OUTCOME_FIELD as FIELD
from .quiet_failures import note as _note_quiet
from .speech_act import OUTCOME_DECISION, _PROGRESS, _RESULT, asks_own_words
from .speech_act_rules import META_KEY, STANDING

ENV_KEY = "EVOLVING_PROFILE_ASK_OUTCOME"
MAX_ITEMS = 4
# Bare requests (the user's own words, no answer known) were half of what was delivered and most of what was
# beside the point. The limits were picked on 236 labelled items; statements among them are why it is not lower.
MAX_BARE = 3
BARE_ANYWAY = 0.8
MAX_CHARS = 150
MIN_SCORE = 0.3  # judge score of the request itself; below it the answer was mostly beside the point
MIN_QUOTE_CHARS = 10  # shorter words ("go on") are in many turns
KEY_CHARS = 60
# An answer opens with what the message opened with. Words from deep inside a long message would be paired
# with the answer to something else.
NEAR_START_CHARS = 120
SHORT_REQUEST_CHARS = 220

_REPEATED = "Source repetition (not new user testimony):"
_FENCE = re.compile(r"```.*?(?:```|$)", re.S)
_INSIGHT = re.compile(r"`?★ Insight.*?(?:─{5,}`?|$)", re.S)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_SENTENCE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")
_ACK = re.compile(r"^(?:好的?|明白了?|收到|对|是的|可以|没问题|了解了?|懂了|ok)[，,。！!\s]*", re.I)
# True only while it was written: "still running", "not live yet", "I will wait for the notice".
_PENDING = re.compile(r"正在|在跑|已排队|还在|还没|尚未|仍在|等.{0,12}(?:完成|结果|通知|回来|结束)|跑完.{0,4}我|(?:还)?差最后|需要你|需要您|\b(?:still running|not yet|waiting for)\b", re.I)
_CJK = re.compile(r"[\u4e00-\u9fff]")


def enabled(env: dict[str, str] | None = None) -> bool:
    value = str((os.environ if env is None else env).get(ENV_KEY) or "on").strip().lower()
    return value not in ("0", "off", "false", "no")


def _flat(text: object) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _sessions(value: object) -> list[str]:
    if isinstance(value, str) and value.startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    values = value if isinstance(value, list) else str(value or "").split(",")
    return [str(v).strip() for v in values if str(v).strip()]


def _admission(item: Any) -> dict[str, Any]:
    metadata = item.get("metadata") if isinstance(item, dict) and isinstance(item.get("metadata"), dict) else {}
    value = metadata.get("_ccy_admission")
    return value if isinstance(value, dict) else {}


def close_enough(item: Any) -> bool:
    """Only a request the relevance judge put close to this prompt; unscored ones go without."""
    score = _admission(item).get("judge_score")
    return isinstance(score, (int, float)) and score >= MIN_SCORE


def request_key(item: Any) -> tuple[str, list[str]] | None:
    """(the user's words without whitespace, candidate sessions) for a statement of the user's, else None."""
    metadata = item.get("metadata") if isinstance(item, dict) and isinstance(item.get("metadata"), dict) else {}
    if metadata.get("source_role") != "user" or metadata.get(META_KEY) == STANDING:
        return None
    said = str(metadata.get("source_quote") or item.get("text") or "").replace(_REPEATED, "")
    words = _flat(said)[:KEY_CHARS]
    sessions = _sessions(metadata.get("session_ids"))
    if len(words) < MIN_QUOTE_CHARS or not sessions or words.startswith("/") or not names_something(said):
        return None  # "go ahead, do not ask me" and a bare path fit many turns
    return words, sessions


def gist(answer: object, *, chinese: bool = True) -> str:
    """The opening result of a final answer in at most ``MAX_CHARS``, or "" when it opens with none."""
    text = _LINK.sub(r"\1", _INSIGHT.sub("", _FENCE.sub("", str(answer or ""))))
    kept: list[str] = []
    size = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("|", "#", "<")) or set(line) <= set("-=─*_` "):
            continue
        line = re.sub(r"^(?:[-*•>]\s+|\d+[.、)]\s*)+", "", line)
        line = re.sub(r"\*\*|__|`", "", line)
        for part in _SENTENCE.findall(line):
            part = _ACK.sub("", part.strip())
            if _PENDING.search(part) or len(part) < (3 if kept else 6) or (not kept and _PROGRESS.search(part) and not _RESULT.search(part)):
                continue
            if size + len(part) > MAX_CHARS:
                if not kept:
                    kept.append(part[:MAX_CHARS - 1].rstrip("，,、 ") + "…")
                return _finish(kept, chinese)
            kept.append(part)
            size += len(part)
    return _finish(kept, chinese)


def _finish(parts: list[str], chinese: bool) -> str:
    while parts and parts[-1].endswith(("：", ":")):  # announces a list that is not quoted
        parts = parts[:-1]
    text = "".join(parts).strip()
    if len(text) < 12 or (chinese and not _CJK.search(text)):
        return ""
    return text


_EXTRACTED = re.compile(r"\bInvolving: |\bWhen: |^【|^(?:用户|助手)[^，。]{0,12}(?:要求|认为|表示|确认|明确|决定|希望|询问|指出|已)")


def is_bare(item: Any) -> bool:
    """The user's own words with no answer under them (a fact written from them is not)."""
    metadata = item.get("metadata") if isinstance(item, dict) and isinstance(item.get("metadata"), dict) else {}
    return (metadata.get("source_role") == "user" and not metadata.get(FIELD) and metadata.get(META_KEY) != STANDING
            and not _EXTRACTED.search(str(item.get("text") or "")))


def hold_bare(items: list[dict[str, Any]], query: str) -> tuple[list[dict[str, Any]], list[str]]:
    """``items`` without the bare requests past ``MAX_BARE``, and the ids held back; order is kept."""
    if not enabled() or asks_own_words(query):
        return items, []
    score = lambda item: _admission(item).get("judge_score")
    bare = [i for i in items if is_bare(i) and isinstance(score(i), (int, float)) and score(i) < BARE_ANYWAY]
    held = {id(i) for i in sorted(bare, key=lambda i: -score(i))[MAX_BARE:]}
    return [i for i in items if id(i) not in held], [str(i.get("id") or "") for i in items if id(i) in held]


def fetch_answers(keys: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    """Finished turns of those sessions whose request contains one of the quotes."""
    import psycopg2
    sessions = sorted({s for _, group in keys for s in group})
    with psycopg2.connect(port=int(os.environ.get("PGPORT", "15432")), dbname=os.environ.get("PGDATABASE", "evolving_profile"),
                          user=os.environ.get("PGUSER", "evolving_profile_admin"), connect_timeout=1,
                          options="-c statement_timeout=400 -c default_transaction_read_only=on") as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT w.session_id, q.words, left(w.final_answer, 3000)
                FROM ep_events.work_ledger w
                CROSS JOIN LATERAL (SELECT regexp_replace(w.user_request, '\\s+', '', 'g') AS said) r
                JOIN unnest(%s::text[]) AS q(words)
                  ON strpos(r.said, q.words) BETWEEN 1 AND CASE WHEN length(r.said) <= %s THEN length(r.said) ELSE %s END
                WHERE w.session_id = ANY(%s) AND w.status = 'completed' AND w.final_answer <> ''
                ORDER BY w.turn_seq
                """, (sorted({words for words, _ in keys}), SHORT_REQUEST_CHARS, NEAR_START_CHARS, sessions))
            return [dict(zip(("session_id", "words", "answer"), row)) for row in cur.fetchall()]


def attach(items: list[dict[str, Any]], *, session_id: str = "",
           fetch: Callable[[list[tuple[str, list[str]]]], Iterable[dict[str, Any]]] = fetch_answers) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """``items`` in the same order, up to ``MAX_ITEMS`` requests carrying ``metadata[FIELD]``, and a receipt."""
    receipt: dict[str, Any] = {"enabled": enabled(), "asked": 0, "attached_ids": []}
    if not receipt["enabled"] or not items:
        return items, receipt
    try:
        answered = {str(_admission(item).get("request_id") or "") for item in items
                    if _admission(item).get("decision") == OUTCOME_DECISION}
        wanted = {}
        for index, item in enumerate(items):
            key = request_key(item) if close_enough(item) else None
            if key and str(item.get("id") or "") not in answered and session_id not in key[1]:
                wanted[index] = key
        receipt["asked"] = len(wanted)
        if not wanted:
            return items, receipt
        found: dict[tuple[str, str], str] = {}
        for row in fetch(list(wanted.values())):
            found.setdefault((row["session_id"], row["words"]), row["answer"])
        out = list(items)
        for index, (words, sessions) in wanted.items():
            answer = next((found[(s, words)] for s in sessions if (s, words) in found), None)
            text = gist(answer, chinese=bool(_CJK.search(words))) if answer else ""
            if not text:
                continue
            out[index] = {**items[index], "metadata": {**items[index]["metadata"], FIELD: text}}
            receipt["attached_ids"].append(str(items[index].get("id") or ""))
            if len(receipt["attached_ids"]) >= MAX_ITEMS:
                break
        return out, receipt
    except Exception as quiet_exc:  # noqa: BLE001 - an explanation must never cost the recall
        _note_quiet("ask_outcome.attach", quiet_exc)
        receipt["lookup_failed"] = type(quiet_exc).__name__
        return items, receipt
