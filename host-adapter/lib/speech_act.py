"""Automatic recall gives answers before old one-off requests, and brings the answer a request got.

When a user asks something again, the closest memory is usually the last time they asked, not what
came of it. For the automatic (hook) recall this module

* moves statements that only asked for something once behind everything else that was admitted
  (nothing is dropped; with a tight budget they are the ones deferred), and
* looks up, for the first few of them, what the assistant reported in the same turn of the same
  session, and adds one such statement each. It stays marked as the assistant's own, unconfirmed.

Asking about one's own earlier words ("what did I ask you about X") leaves the order alone.
What counts as a one-off request is decided in ``speech_act_rules``; the label retention wrote is
used when there is one. EVOLVING_PROFILE_SPEECH_ACT_RANK: on (default) / order (no lookup) / off.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Iterable

from .quiet_failures import note as _note_quiet
from .speech_act_rules import META_KEY, ONE_SHOT, STANDING, classify

ENV_MODE = "EVOLVING_PROFILE_SPEECH_ACT_RANK"
MAX_OUTCOMES = 3
MAX_OUTCOME_CHARS = 600
OUTCOME_DECISION = "qualified_request_outcome"

# Rows from before speaker attribution are mostly the extractor's retelling; only plain speech is judged.
_FIRST_HAND = re.compile(r"^(?!.*(?:用户|助手|助理|智能体|[Aa]gent))(?=.*[你我咱])", re.S)
_ASKS_OWN_WORDS = re.compile(
    r"我.{0,12}(?:说过|问过|提过|讲过|要求过|怎么说|怎么问|怎么提|怎么要求|说的(?:什么|是什么|话)|问的|提的|提了|问了|说了)|"
    r"(?:之前|当时|以前|上次|曾经|最早|历史上).{0,8}(?:让你|叫你|要求你|要你|问你|跟你说|和你说)|"
    r"原话|我的(?:提问|问题|要求|需求|指令)|(?:哪些|什么)(?:要求|需求|问题|指令).{0,6}(?:我|提)|"
    r"\b(?:did i (?:say|ask|tell|request)|i (?:said|asked|told you|requested)|my (?:exact words|earlier (?:question|request)s?))\b", re.I)
_RESULT = re.compile(
    r"已(?:经|完成|修|改|发|写|更|按|把|在|部署|恢复|清|建|提交|整理)|完成|修复|修好|做好|改(?:好|成|为|了)|写(?:好|进|入)了?|"
    r"发现|结论|结果|原因|根因|通过|发布|新增|确认|核对|查(?:到|了)|共\s*\d|没有|仍|剩余|"
    r"\b(?:done|fixed|found|result|completed|passed|released|added|because|root cause)\b", re.I)
_PROGRESS = re.compile(r"正在|接下来|接着|我先|先(?:看|查|读|把)|现在去|准备(?:开始)?|马上|稍等|下一步|需要你(?:同意|确认|授权|提供)|(?:我)?要(?:你|跟你)?确认|对账|[?？]\s*$|\b(?:i'll|let me|going to|now i)\b", re.I)
_ASSISTANT_MARK = re.compile(r"^\s*Assistant statement \(not user-confirmed\):\s*")


def mode(env: dict[str, str] | None = None) -> str:
    value = str((os.environ if env is None else env).get(ENV_MODE) or "on").strip().lower()
    if value in ("0", "off", "false", "no"):
        return "off"
    return "order" if value == "order" else "on"


def delivery_rank(item: object) -> int | None:
    """Where ``arrange`` put this row (0 an outcome it added, 2 a one-off request), None when it left it alone."""
    metadata = item.get("metadata") if isinstance(item, dict) and isinstance(item.get("metadata"), dict) else {}
    admission = metadata.get("_ccy_admission") if isinstance(metadata.get("_ccy_admission"), dict) else {}
    if admission.get("decision") == OUTCOME_DECISION:
        return 0
    return 2 if admission.get(META_KEY) == ONE_SHOT else None


def _marked(item: dict[str, Any]) -> dict[str, Any]:
    metadata = dict(item.get("metadata") or {})
    metadata["_ccy_admission"] = {**(metadata.get("_ccy_admission") or {}), META_KEY: ONE_SHOT}
    return {**item, "metadata": metadata}


def asks_own_words(query: object) -> bool:
    return bool(_ASKS_OWN_WORDS.search(str(query or "")))


def speech_act(item: dict[str, Any]) -> str | None:
    """The stored label, or the same rule applied now to a row that has none."""
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    stored = metadata.get(META_KEY)
    if stored in (ONE_SHOT, STANDING):
        return stored
    if str(item.get("type") or item.get("fact_type") or "") not in ("world", "experience"):
        return None
    if metadata.get("source_role") not in (None, "", "user"):
        return None
    text = str(item.get("text") or item.get("content") or "")
    if not metadata.get("source_role") and not _FIRST_HAND.search(text):
        return None
    return classify(text, metadata.get("model_gist"))


def _position(metadata: dict[str, Any]) -> tuple[str, int] | None:
    """(session, byte offset of the message in its transcript), when retention recorded both."""
    record = metadata.get("source_record")
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except ValueError:
            return None
    if not isinstance(record, dict):
        return None
    session, offset = record.get("session_id"), record.get("byte_offset")
    return (str(session), offset) if session and isinstance(offset, int) else None


def _bigrams(text: str) -> set[str]:
    flat = re.sub(r"\W+", "", text).casefold()
    return {flat[i:i + 2] for i in range(len(flat) - 1)}


def pick_outcome(request: dict[str, Any], rows: Iterable[dict[str, Any]], query: str) -> dict[str, Any] | None:
    """What the assistant reported between this request and the user's next statement, if it reported a result."""
    here = _position(request.get("metadata") or {})
    if here is None:
        return None
    later = []
    for row in rows:
        at = _position(row.get("metadata") or {})
        if at and at[0] == here[0] and at[1] > here[1]:
            later.append((at[1], row))
    next_user = min((offset for offset, row in later if row["metadata"].get("source_role") == "user"), default=None)
    asked_now = _bigrams(query)
    wanted = asked_now | _bigrams(str(request.get("text") or ""))
    best, best_score = None, 0.0
    for offset, row in later:
        body = _ASSISTANT_MARK.sub("", str(row.get("text") or ""))
        if (next_user is not None and offset > next_user) or row["metadata"].get("statement_kind") != "assistant_statement":
            continue
        if not 12 <= len(body) <= MAX_OUTCOME_CHARS or not _RESULT.search(body) or _PROGRESS.search(body):
            continue
        grams = _bigrams(body)
        shared = len(wanted & grams)
        if shared < 2 or len(asked_now & grams) < 2:  # it has to touch the present question too
            continue
        score = shared / (len(body) + 40) ** 0.5
        if score > best_score:
            best, best_score = row, score
    return best


def fetch_turns(bank_id: str, document_ids: list[str]) -> list[dict[str, Any]]:
    """Attributed statements stored from the same documents (indexed by document, a few milliseconds)."""
    import psycopg2
    with psycopg2.connect(port=int(os.environ.get("PGPORT", "15432")), dbname=os.environ.get("PGDATABASE", "evolving_profile"),
                          user=os.environ.get("PGUSER", "evolving_profile_admin"), connect_timeout=1,
                          options="-c statement_timeout=400 -c default_transaction_read_only=on") as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id::text, text, fact_type, document_id, chunk_id, mentioned_at::text, occurred_start::text, metadata
                FROM public.memory_units
                WHERE document_id = ANY(%s) AND bank_id = %s AND superseded_by_id IS NULL
                  AND fact_type IN ('world', 'experience') AND metadata ? 'source_record'
                LIMIT 600
                """, (document_ids, bank_id))
            names = ("id", "text", "type", "document_id", "chunk_id", "mentioned_at", "occurred_start", "metadata")
            return [dict(zip(names, row)) for row in cur.fetchall()]


def arrange(query: str, items: list[dict[str, Any]], *, bank_id: str = "", allow_lookup: bool = True,
            rejected: Iterable[dict[str, Any]] = (), blocked: Callable[[dict[str, Any]], bool] = lambda row: False,
            fetch: Callable[[str, list[str]], list[dict[str, Any]]] = fetch_turns) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return ``(items in delivery order, receipt)``. Any failure leaves the given order as it was.

    ``rejected`` rows and rows ``blocked`` says no to are never brought in as an outcome."""
    chosen = mode()
    receipt: dict[str, Any] = {"mode": chosen, "one_shot": 0, "outcomes_added": 0}
    if chosen == "off" or not items:
        return items, receipt
    if asks_own_words(query):
        receipt["skipped"] = "asks_own_words"
        return items, receipt
    try:
        requests = [item for item in items if speech_act(item) == ONE_SHOT]
        if not requests:
            return items, receipt
        marked = {id(item) for item in requests}
        ordered = [item for item in items if id(item) not in marked]
        receipt.update(one_shot=len(requests), one_shot_ids=[str(item.get("id") or "") for item in requests])
    except Exception as quiet_exc:  # noqa: BLE001 - an ordering aid must never cost the recall
        _note_quiet("speech_act.arrange", quiet_exc)
        return items, receipt
    added: list[dict[str, Any]] = []
    if chosen == "on" and allow_lookup and bank_id:
        try:
            asked = [item for item in requests if item.get("document_id") and _position(item.get("metadata") or {})][:MAX_OUTCOMES]
            rows = fetch(bank_id, sorted({str(item["document_id"]) for item in asked})) if asked else []
            known = {str(item.get("id") or "") for item in [*items, *rejected]}
            for item in asked:
                outcome = pick_outcome(item, [row for row in rows if row["id"] not in known], query)
                if outcome is None or blocked(outcome):
                    continue
                known.add(outcome["id"])
                metadata = dict(outcome["metadata"])
                metadata["_ccy_admission"] = {
                    "decision": OUTCOME_DECISION, "request_id": str(item.get("id") or ""),
                    "reason": "同一会话同一轮里助手对该次提问的回报；助手陈述，用户未确认。",
                }
                added.append({**outcome, "metadata": metadata})
        except Exception as quiet_exc:  # noqa: BLE001
            _note_quiet("speech_act.outcomes", quiet_exc)
            receipt["lookup_failed"] = type(quiet_exc).__name__
    receipt["outcomes_added"] = len(added)
    receipt["outcome_ids"] = [row["id"] for row in added]
    return ordered + added + [_marked(item) for item in requests], receipt
