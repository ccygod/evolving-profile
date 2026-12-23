"""Deterministic author/span verification for host conversation retention.

The model selects a witness; source bytes determine its author and authority.
This module makes no semantic claim that a source quote is a confirmed fact.
"""

import difflib
import hashlib
import json
import os
import re
from typing import get_args

from pydantic import ConfigDict, Field, create_model

from .speech_act_rules import META_KEY as SPEECH_ACT_KEY
from .speech_act_rules import classify as classify_speech_act


HOST_HOOK_BATCH_SUFFIX = "-hook-token-batch"


def is_host_hook_batch(metadata) -> bool:
    """A host transcript batch, whatever the host: the legacy hook path labels every
    host ``codex-hook-token-batch`` and retention_worker labels it ``<host>-hook-token-batch``.
    Matching only the codex spelling let other hosts' batches skip both guards below."""
    source = (metadata or {}).get("source")
    return isinstance(source, str) and source.endswith(HOST_HOOK_BATCH_SUFFIX)


def requires_attribution(metadata):
    return (metadata or {}).get("source_attribution_required") == "role_quote_v1" or is_host_hook_batch(metadata)


def source_messages(chunk):
    try:
        messages = json.loads(chunk)
        if isinstance(messages, list) and all(isinstance(m, dict) and "role" in m for m in messages):
            return messages
    except (ValueError, TypeError):
        pass
    rows = []
    # Keep compatibility with legacy queue fragments whose provenance was
    # embedded in ``[role: ...; key: value]`` rather than a separate
    # source_record line.  Both forms are authoritative source envelopes.
    pattern = (
        r"(?m)^(?:\[source_record:\s*(\{[^\n]*\})\]\n)?"
        r"\[role:\s*(user|assistant)(?:;\s*([^\]]*))?\]\n"
        r"([\s\S]*?)\n\[\2:end\](?:\n|$)"
    )
    matches = list(re.finditer(pattern, chunk))
    for match in matches:
        record = json.loads(match.group(1)) if match.group(1) else {}
        for part in (match.group(3) or "").split(";"):
            if ":" not in part:
                continue
            key, value = part.split(":", 1)
            key, value = key.strip(), value.strip()
            if key and value and key not in record:
                record[key] = value
        rows.append({"role": match.group(2), "content": match.group(4), "source_record": record})
    if rows:
        return rows

    # Compatibility with the older manual-recovery writer which omitted the
    # role terminator and relied on the next role header as the boundary.
    header = re.compile(
        r"(?m)^(?:\[source_record:\s*(\{[^\n]*\})\]\n)?"
        r"\[role:\s*(user|assistant)(?:;\s*([^\]]*))?\]\n"
    )
    headers = list(header.finditer(chunk))
    for index, match in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(chunk)
        body = chunk[match.end() : end].strip()
        body = re.sub(r"\n\[(?:user|assistant):end\]\s*$", "", body).strip()
        if not body:
            continue
        record = json.loads(match.group(1)) if match.group(1) else {}
        for part in (match.group(3) or "").split(";"):
            if ":" not in part:
                continue
            key, value = part.split(":", 1)
            key, value = key.strip(), value.strip()
            if key and value and key not in record:
                record[key] = value
        rows.append({"role": match.group(2), "content": body, "source_record": record})
    return rows


def validate_write_policy(chunk, metadata):
    metadata = metadata or {}
    host_source = is_host_hook_batch(metadata)
    policy_version = metadata.get("retention_write_policy")
    if not host_source and policy_version != "per_turn_v1":
        return
    if policy_version != "per_turn_v1":
        raise RuntimeError("knowledge_write_policy_missing_for_legacy_host_source; scoped_recovery_required")
    messages = source_messages(chunk)
    if not messages:
        raise RuntimeError("knowledge_write_source_messages_missing")
    for message in messages:
        policy = message.get("write_policy") or {}
        if policy.get("version") != 1 or policy.get("knowledge_allowed") is not True:
            raise RuntimeError("knowledge_write_permission_missing_or_prohibited")


def attribution_schema(prompt, response_schema, metadata):
    if not requires_attribution(metadata):
        return prompt, response_schema
    base = get_args(response_schema.model_fields["facts"].annotation)[0]
    required = list((base.model_config.get("json_schema_extra") or {}).get("required", []))
    witness = create_model(
        "SourceAttributedFact",
        __base__=base,
        __config__=ConfigDict(
            json_schema_extra={"required": [*required, "source_role", "source_quote", "source_message_index"]}
        ),
        source_role=(str, Field(description="Exact original role: user or assistant. Never infer user acceptance.")),
        source_quote=(
            str,
            Field(description="Nonempty exact substring of one original message text, supporting this fact."),
        ),
        source_message_index=(int, Field(description="Zero-based index of the original message in this chunk.")),
        source_quote_ref=(str | None, Field(default=None, description="Optional exact source selector from SOURCE_QUOTE_CATALOG. If selected, source_quote must be empty or exactly its text; keep its role and message index.")),
    )
    schema = create_model("SourceAttributedResponse", facts=(list[witness], ...))
    instruction = (
        "\nSOURCE AUTHORITY: Every fact must cite source_role, source_message_index and source_quote. "
        "Use exact original message text, never nearby user prompts or assistant paraphrases. "
        "Assistant advice is an unconfirmed assistant proposal, never a user rule. "
        "Quoted or recalled old records are repetitions of their original evidence, not new user testimony. "
        "If no original source witness supports a fact, omit it. Return facts: [] when nothing qualifies. "
        "Never insert ellipses, join nonadjacent spans, or rewrite a source_quote. "
        "When a retry provides SOURCE_QUOTE_CATALOG, select its source_quote_ref and set source_quote to empty "
        "instead of retyping; its source_role and source_message_index must still match.\n"
        "USER TURNS: what the user decided, corrected, limited, prioritised or chose matters most in a conversation. "
        "Keep each such statement as its own fact, also when it is short, sits next to a question, or longer "
        "assistant reports surround it. A short reply that answers the assistant message right before it "
        "(an option letter, a number, 'adopt all of them') is a decision, not filler: quote the reply and say in "
        "'what' which option or value it settles. A bare go-ahead that settles nothing is still omitted.\n"
        "NAMES: write names of products, models, tools, files and commands exactly as the source does; the output "
        "language rule never translates them.\n"
    )
    return prompt + instruction, schema


def verbatim_witnesses(chunk, metadata):
    messages = source_messages(chunk)
    if not messages:
        raise ValueError("source_messages_missing_for_attributed_chunks")
    return [
        verify_attribution(
            chunk,
            {"source_message_index": index, "source_quote": _text(message), "source_role": message.get("role")},
            metadata,
        )
        for index, message in enumerate(messages)
        if _text(message).strip()
    ]


def _text(message):
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or b.get("output_text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") not in ("tool_use", "tool_result")
        )
    return ""


QUOTE_PATTERN = r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"|`[^`]*`|(?m:^\s*>.*$)'


def is_source_message(message):
    return message.get("role") in ("user", "assistant") and (
        "write_policy" in message or "source_fragment" in message or "source_record" in message
    )


def _fragment_checksum(fragment):
    payload = {key: value for key, value in fragment.items() if key != "witness_sha256"}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _origin_group(record, role, original_digest):
    origin = {
        key: record[key]
        for key in ("transcript_path", "byte_offset", "raw_line_sha256", "session_id", "turn_id", "message_id")
        if record.get(key) is not None
    }
    locator = json.dumps(origin, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(f"{locator}\0{role}\0{original_digest}".encode()).hexdigest()


def _fragment_origin(message):
    text = _text(message)
    digest = hashlib.sha256(text.encode()).hexdigest()
    record = message.get("source_record") or {}
    fragment = message.get("source_fragment")
    if fragment is not None:
        if (
            not isinstance(fragment, dict)
            or fragment.get("version") != 1
            or fragment.get("role") != message.get("role")
        ):
            raise ValueError("source_original_fragment_role_invalid")
        start, end, total = (fragment.get(k) for k in ("start", "end", "original_length"))
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (start, end, total)) or not (
            0 <= start <= end <= total
        ):
            raise ValueError("source_original_fragment_span_invalid")
        if end - start != len(text) or fragment.get("content_sha256") != digest:
            raise ValueError("source_original_fragment_content_changed")
        if not fragment.get("original_content_sha256"):
            raise ValueError("source_original_fragment_witness_missing")
        if (
            fragment.get("witness_sha256") != _fragment_checksum(fragment)
            or record.get("original_message_start") != start
            or record.get("original_message_end") != end
            or record.get("original_message_length") != total
            or record.get("original_message_content_sha256") != fragment["original_content_sha256"]
        ):
            raise ValueError("source_original_fragment_witness_changed")
        if fragment.get("evidence_group_id") != _origin_group(
            record, message.get("role"), fragment["original_content_sha256"]
        ):
            raise ValueError("source_original_evidence_group_changed")
        return fragment
    start = record.get("original_message_start", 0)
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise ValueError("source_original_message_offset_invalid")
    if start and (not record.get("original_message_content_sha256") or not record.get("original_message_length")):
        raise ValueError("source_original_message_witness_missing")
    original_digest = record.get("original_message_content_sha256") or digest
    total = record.get("original_message_length", len(text))
    if isinstance(total, bool) or not isinstance(total, int) or start + len(text) > total:
        raise ValueError("source_original_message_length_invalid")
    ranges = record.get("original_message_quoted_ranges")
    if (start or total != len(text)) and ranges is None:
        raise ValueError("source_original_quote_scope_missing")
    if record.get("original_message_end", start + len(text)) != start + len(text):
        raise ValueError("source_original_message_end_invalid")
    if not start and total == len(text) and original_digest != digest:
        raise ValueError("source_original_message_content_changed")
    if ranges is None:
        ranges = [[m.start(), m.end()] for m in re.finditer(QUOTE_PATTERN, text)]
    if not isinstance(ranges, list) or any(
        not isinstance(r, list)
        or len(r) != 2
        or any(isinstance(v, bool) or not isinstance(v, int) for v in r)
        or not 0 <= r[0] <= r[1] <= total
        for r in ranges
    ):
        raise ValueError("source_original_quote_scope_invalid")
    group = _origin_group(record, message.get("role"), original_digest)
    return {
        "version": 1,
        "role": message.get("role"),
        "start": start,
        "end": start + len(text),
        "original_length": total,
        "content_sha256": digest,
        "original_content_sha256": original_digest,
        "evidence_group_id": group,
        "quoted_ranges": ranges,
    }


def fragment_source_message(message, start, end):
    """A bounded view of one original witness, preserving absolute text offsets."""
    text = _text(message)
    if not 0 <= start <= end <= len(text):
        raise ValueError("source_fragment_requested_span_invalid")
    origin = _fragment_origin(message)
    absolute_start, absolute_end = origin["start"] + start, origin["start"] + end
    content = text[start:end]
    fragment = {
        **origin,
        "start": absolute_start,
        "end": absolute_end,
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "quoted_ranges": [r for r in origin.get("quoted_ranges", []) if r[0] < absolute_end and absolute_start < r[1]],
    }
    fragment["witness_sha256"] = _fragment_checksum(fragment)
    record = {
        **(message.get("source_record") or {}),
        "original_message_start": absolute_start,
        "original_message_end": absolute_end,
        "original_message_length": origin["original_length"],
        "original_message_content_sha256": origin["original_content_sha256"],
    }
    return {**message, "content": content, "source_record": record, "source_fragment": fragment}


def iter_source_fragments(message, max_chars):
    """Split only source text; authority fields stay intact.

    A provenance envelope can be larger than the normal extraction chunk (for
    example, a long quote catalog or many exact ranges). In that case a hard
    failure would discard an otherwise valid source record. Expand only the
    transport budget for this source witness; the caller still batches the
    resulting fragment and the text itself remains bounded by the envelope.
    """
    text = _text(message)
    start = 0
    while start < len(text):
        budget = max_chars
        candidate = None
        while candidate is None:
            low, high = start + 1, len(text)
            while low <= high:
                middle = (low + high) // 2
                row = fragment_source_message(message, start, middle)
                serialized = json.dumps([row], ensure_ascii=False)
                if len(serialized) <= budget:
                    candidate = serialized
                    low = middle + 1
                else:
                    high = middle - 1
            if candidate is None:
                # Metadata is evidence, so do not trim it to fit a smaller
                # chunk. Increase only this witness's envelope budget, with a
                # finite ceiling to avoid an unbounded memory allocation.
                if budget >= 131072:
                    raise ValueError("source_envelope_exceeds_chunk_budget")
                budget = min(131072, budget * 2)
        yield candidate
        start = json.loads(candidate)[0]["source_fragment"]["end"] - _fragment_origin(message)["start"]

def source_quote_catalog(chunk):
    """Bounded retry selectors bound to exact chunk bytes and author/span.

    Selectors are transport aids, not facts. Keep quotation boundaries separate
    so an old quote cannot inherit authority from adjacent user prose. Missing
    entries retain the existing exact-quote route, never fuzzy matching.
    """
    digest = hashlib.sha256(chunk.encode()).hexdigest()
    catalog = {"schema": "source-quote-catalog.v1", "chunk_sha256": digest,
               "coverage": "partial", "entries": []}
    for index, message in enumerate(source_messages(chunk)):
        if message.get("role") not in ("user", "assistant"):
            continue
        text = _text(message)
        origin = _fragment_origin(message)
        points = {0, len(text)}
        points.update(match.end() for match in re.finditer(r"\n", text))
        for lower, upper in origin.get("quoted_ranges", []):
            points.update((max(0, min(len(text), lower - origin["start"])),
                           max(0, min(len(text), upper - origin["start"]))))
        cuts = sorted(points)
        for lower, upper in zip(cuts, cuts[1:]):
            for start in range(lower, upper, 320):
                end = min(start + 320, upper)
                if not text[start:end].strip():
                    continue
                entry = {"id": f"{digest}:{index}:{start}:{end}",
                         "source_message_index": index, "source_role": message["role"],
                         "start": start, "end": end, "text": text[start:end]}
                catalog["entries"].append(entry)
                if len(catalog["entries"]) > 128 or len(json.dumps(catalog, ensure_ascii=False)) > 12000:
                    catalog["entries"].pop()
                    return catalog
    catalog["coverage"] = "full"
    return catalog


def _quote_repair_enabled():
    return os.environ.get("EVOLVING_PROFILE_API_QUOTE_REPAIR", "1").strip().lower() not in ("0", "false", "off", "no")


_QR_MIN_RATIO = 0.90
_QR_MARGIN = 0.10
_QR_MAX_QUOTE = 1500
_QR_MAX_TEXT = 80000
# `cat -n` style line numbers pasted into messages ("\n118\t..."): the model drops them when retyping a quote. Snapping onto such a
# span would store verbatim-but-polluted text (38 of 47 snaps in the first replay), so those stay rejected as before.
_QR_LINE_NO = re.compile(r"(?:^|\n)[ \t]*\d{1,6}\t")


def _best_verbatim_span(quote, text):
    """Closest span of `text` to `quote`: (ratio, span) or (0.0, None). Deterministic, no model, span is always a substring."""
    if len(quote) > _QR_MAX_QUOTE or len(text) > _QR_MAX_TEXT:
        return 0.0, None
    anchor = difflib.SequenceMatcher(None, quote, text, autojunk=False).find_longest_match(0, len(quote), 0, len(text))
    if anchor.size < 6:
        return 0.0, None
    pad = max(8, len(quote) // 4)
    lo = max(0, anchor.b - anchor.a - pad)
    hi = min(len(text), anchor.b - anchor.a + len(quote) + pad)
    window = text[lo:hi]
    blocks = [b for b in difflib.SequenceMatcher(None, quote, window, autojunk=False).get_matching_blocks() if b.size >= 4]
    if not blocks:
        return 0.0, None
    span = window[blocks[0].b : blocks[-1].b + blocks[-1].size].strip()
    if not span or not (0.8 <= len(span) / len(quote) <= 1.25):
        return 0.0, None
    return difflib.SequenceMatcher(None, quote, span, autojunk=False).ratio(), span


def _repair_source_quote(messages, index, role, quote):
    """None = nothing to repair or not safely repairable (caller keeps the original fail-closed behaviour);
    otherwise (index, quote, resolution). Only messages of the CLAIMED role are ever considered."""
    if not _quote_repair_enabled() or role not in ("user", "assistant"):
        return None
    if messages[index].get("role") == role and quote in _text(messages[index]):
        return None
    same = [(i, _text(m)) for i, m in enumerate(messages) if m.get("role") == role]
    exact = [i for i, t in same if quote in t]
    if len(exact) == 1:
        return exact[0], quote, {"kind": "exact_quote_index_corrected", "model_index": index}
    if exact:
        return None
    scored = []
    for i, t in same:
        ratio, span = _best_verbatim_span(quote, t)
        if span is not None and ratio >= _QR_MIN_RATIO:
            scored.append((ratio, i, span))
    scored.sort(key=lambda row: row[0], reverse=True)
    if not scored or (len(scored) > 1 and scored[0][0] - scored[1][0] < _QR_MARGIN):
        return None
    ratio, i, span = scored[0]
    if _text(messages[i]).count(span) != 1:
        return None
    if _QR_LINE_NO.search(span) and not _QR_LINE_NO.search(quote):
        return None
    return i, span, {"kind": "snapped_to_verbatim_span", "model_index": index, "similarity": round(ratio, 4),
                     "model_quote_sha256": hashlib.sha256(quote.encode()).hexdigest()}


def _locate_quote_without_index(messages, role, quote):
    """A missing/out-of-range index is only a pointer: find the one message that holds the quote.

    Source bytes decide, never the model: the quote must occur verbatim in exactly one message
    (of the claimed role when one was given), and the role returned is that message's own role.
    Near-verbatim quotes are left to the normal repair path once an index exists.
    """
    if not _quote_repair_enabled() or not isinstance(quote, str) or not quote.strip():
        return None
    pool = [
        (i, m) for i, m in enumerate(messages)
        if m.get("role") in ("user", "assistant") and (role not in ("user", "assistant") or m.get("role") == role)
    ]
    hits = [(i, m.get("role")) for i, m in pool if quote in _text(m)]
    return hits[0] if len(hits) == 1 else None


#: Facts whose source could not be proved are kept, labelled, at the lowest authority
#: (PRD principle: annotate at the gate, do not silently drop). Off restores fail-closed.
ENV_KEEP_UNVERIFIED = "EVOLVING_PROFILE_API_RETAIN_KEEP_UNVERIFIED"
UNVERIFIED_PREFIX = "Unverified extraction (source not matched): "


def keep_unverified_enabled():
    return os.environ.get(ENV_KEEP_UNVERIFIED, "1").strip().lower() not in ("0", "false", "off", "no")


def unverified_witness(raw_fact, reason):
    """Metadata for a fact the verifier rejected, or None when it must still be dropped.

    The text stays the model's own ``what`` (prefixed by the caller), so nothing here claims
    to be a quotation; ``ep_source_authority=system_inferred`` puts it below every attributed
    row, so it can never supersede or outrank a proved statement.
    """
    if not keep_unverified_enabled():
        return None
    claimed = raw_fact.get("source_role")
    quote = raw_fact.get("source_quote")
    metadata = {
        "source_role": "unverified",
        "statement_kind": "unverified_extraction",
        "independent_user_evidence": "false",
        "source_attribution_status": "unverified",
        "source_attribution_error": str(reason),
        "ep_source_authority": "system_inferred",
        "ep_source_authority_basis": "retain:unverified_source",
    }
    if claimed in ("user", "assistant"):
        metadata["claimed_source_role"] = claimed
    if isinstance(quote, str) and quote.strip():
        metadata["claimed_source_quote"] = quote[:500]
    return None, "experience", metadata


#: The extractor already writes one self-contained sentence per fact ("what", with names, project and
#: dates resolved). Attribution replaces the stored text with the source quote, which often cannot be
#: understood or found on its own ("这个字都看不清了"). The sentence is kept beside the quote: a search
#: and reading aid, labelled as the model's paraphrase, never evidence and never the memory's text.
ENV_KEEP_GIST = "EVOLVING_PROFILE_API_RETAIN_KEEP_GIST"
META_GIST = "model_gist"
GIST_MAX_CHARS = 400


# The extractor fills the "where" field with a placeholder when there is no place; that is not a place.
_NO_PLACE = re.compile(
    r"(?:n\s*/?\s*a|none|null|unknown|not (?:applicable|specified|mentioned)|不适用|无|没有|未知|不详|未(?:提及|说明|指明|明确|提供|指定))"
    r"(?:\s*[（(:：,，。].*)?",
    re.I | re.S,
)


def gist_enabled():
    return os.environ.get(ENV_KEEP_GIST, "1").strip().lower() not in ("0", "false", "off", "no")


def gist_metadata(what, where=None):
    """``{model_gist: ...}`` for a verified quote, or ``{}`` when the model wrote nothing usable."""
    if not gist_enabled() or not isinstance(what, str) or not what.strip():
        return {}
    text = what.strip()
    place = where.strip() if isinstance(where, str) else ""
    if place and place not in text and not _NO_PLACE.fullmatch(place):
        text = f"{text}（{place}）"
    return {META_GIST: text[:GIST_MAX_CHARS]}


def speech_act_metadata(witness, gist=None):
    """``{speech_act: ...}`` when a user statement clearly only asked for something once, or set a lasting rule.

    Decided from the wording and the paraphrase the extractor wrote anyway, without another model call;
    ``{}`` whenever it is not clear. Automatic recall puts one-off requests behind what came of them.
    """
    text, _, metadata = witness
    if metadata.get("source_role") != "user":
        return {}
    act = classify_speech_act(text, (gist or {}).get(META_GIST))
    return {SPEECH_ACT_KEY: act} if act else {}


def with_gist(text, metadata):
    """The text search indexes are built from: the stored text plus its gist, unchanged without one."""
    gist = (metadata or {}).get(META_GIST)
    return f"{text}\n{gist}" if gist else text


def verify_attribution(chunk, raw_fact, metadata):
    """Return canonical text/type/metadata, or reject an unproved source alias."""
    if not requires_attribution(metadata):
        return None
    messages = source_messages(chunk)
    index = raw_fact.get("source_message_index")
    quote = raw_fact.get("source_quote")
    role = raw_fact.get("source_role")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(messages):
        located = _locate_quote_without_index(messages, role, quote)
        if located is None:
            raise ValueError("source_message_index_missing_or_invalid")
        index, role = located
    quote_repair = None
    # Quote repair is deterministic and source-byte based, so it is safe to
    # attempt even when the model supplied a selector.  A stale selector must
    # not disable the existing exact/near-verbatim repair path.
    if isinstance(quote, str) and quote.strip():
        fixed = _repair_source_quote(messages, index, role, quote)
        if fixed is not None:
            index, quote, quote_repair = fixed
    message = messages[index]
    text = _text(message)
    if (
        role != message.get("role")
        and message.get("role") in ("user", "assistant")
        and _quote_repair_enabled()
        and isinstance(quote, str)
        and quote.strip()
        and quote in text
    ):
        # The bytes say who spoke: an exact quote from an assistant message is an assistant
        # statement whatever role the model claimed. Correcting downward (or upward to the
        # true author) never launders authority; it only records the real speaker.
        quote_repair = {"kind": "role_corrected_from_source", "model_role": role, "model_index": index}
        role = message.get("role")
    if role not in ("user", "assistant") or role != message.get("role"):
        raise ValueError("source_role_mismatch")
    selector = raw_fact.get("source_quote_ref")
    selected = None
    selector_repair = None
    if selector is not None:
        if not isinstance(selector, str):
            if isinstance(quote, str) and quote.strip() and quote in text:
                selector_repair = {"kind": "invalid_selector_type_ignored_exact_quote", "model_selector": selector}
            else:
                raise ValueError("source_quote_selector_invalid")
        else:
            selected = next((e for e in source_quote_catalog(chunk)["entries"] if e["id"] == selector), None)
        if selected and selected["source_role"] == role and (quote == "" or (isinstance(quote, str) and quote in selected["text"])):
            if selected["source_message_index"] != index:
                selector_repair = {
                    "kind": "selector_index_corrected",
                    "model_index": index,
                    "resolved_index": selected["source_message_index"],
                    "model_selector": selector,
                }
                index = selected["source_message_index"]
                message = messages[index]
                text = _text(message)
            if quote == "":
                quote = selected["text"]
            elif quote != selected["text"]:
                # Model picked a valid catalog entry and a shorter verbatim substring inside it.
                selected = None
        elif selector_repair is not None or (
            not selected
            or selected["source_message_index"] != index
            or selected["source_role"] != role
            or quote not in ("", selected["text"])
        ):
            # The catalog selector is a transport hint, not authority.  A
            # provider can return a stale/wrong selector while still copying
            # an exact quote from the claimed original message.  Keep the
            # fail-closed source checks by dropping only the bad hint and
            # resolving the quote directly; missing or ambiguous quotes still
            # raise below.  This repairs the common qwen/glm failure without
            # accepting paraphrases or cross-role evidence.
            if isinstance(quote, str) and quote.strip() and quote in text:
                if selector_repair is None:
                    selector_repair = {"kind": "invalid_selector_ignored_exact_quote", "model_selector": selector}
                selected = None
            else:
                raise ValueError("source_quote_selector_invalid")
        else:
            quote = selected["text"]
    if not isinstance(quote, str) or not quote.strip() or quote not in text:
        raise ValueError("source_quote_not_in_original_message")
    # A quote occurring more than once needs an unambiguous source span.
    start = selected["start"] if selected else text.find(quote)
    if text.find(quote, start + 1) >= 0:
        supplied_start = selected["start"] if selected else raw_fact.get("source_start")
        if isinstance(supplied_start, int) and text[supplied_start : supplied_start + len(quote)] == quote:
            start = supplied_start
        else:
            raise ValueError("source_quote_span_ambiguous")
    end = start + len(quote)
    origin_fragment = _fragment_origin(message)
    absolute_start, absolute_end = origin_fragment["start"] + start, origin_fragment["start"] + end
    quoted = any(
        lower <= absolute_start and absolute_end <= upper for lower, upper in origin_fragment.get("quoted_ranges", [])
    )
    source_record = message.get("source_record") or {}
    source_ids = sorted(
        set(re.findall(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", text, re.I))
    )
    repetition = quoted or message.get("statement_kind") == "source_repetition"
    if repetition:
        kind, fact_type, canonical = (
            "source_repetition",
            "experience",
            f"Source repetition (not new user testimony): {quote}",
        )
    elif role == "assistant":
        kind = (
            "assistant_proposal"
            if re.search(r"建议|可以考虑|推荐|suggest|recommend|propos", quote, re.I)
            else "assistant_statement"
        )
        fact_type, canonical = "experience", f"Assistant statement (not user-confirmed): {quote}"
    else:
        kind, fact_type, canonical = "user_statement", "world", quote
    locator = json.dumps(source_record, ensure_ascii=False, sort_keys=True)
    group = origin_fragment["evidence_group_id"]
    witness_metadata = {
        "source_role": role,
        "source_quote": quote,
        "source_message_index": str(index),
        "source_start": str(absolute_start),
        "source_end": str(absolute_end),
        "source_record": locator,
        "source_content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "original_source_content_sha256": origin_fragment["original_content_sha256"],
        "original_source_length": str(origin_fragment["original_length"]),
        "statement_kind": kind,
        "independent_user_evidence": str(kind == "user_statement").lower(),
        "evidence_group_id": group,
    }
    if source_ids:
        witness_metadata["source_memory_ids"] = ",".join(source_ids)
    if selected:
        witness_metadata["source_quote_ref"] = selector
        witness_metadata["source_quote_resolution"] = "exact_chunk_catalog_selector"
    if quote_repair:
        witness_metadata["source_quote_resolution"] = "repaired_" + quote_repair["kind"]
        witness_metadata["source_quote_repair"] = json.dumps(quote_repair, ensure_ascii=False, sort_keys=True)
    if selector_repair:
        if quote_repair:
            witness_metadata["source_quote_resolution"] = "invalid_selector_ignored_repaired_" + quote_repair["kind"]
            witness_metadata["source_quote_repair"] = json.dumps(
                {"selector": selector_repair, "quote": quote_repair}, ensure_ascii=False, sort_keys=True
            )
        else:
            witness_metadata["source_quote_resolution"] = selector_repair["kind"]
            witness_metadata["source_quote_repair"] = json.dumps(selector_repair, ensure_ascii=False, sort_keys=True)
    return canonical, fact_type, witness_metadata
