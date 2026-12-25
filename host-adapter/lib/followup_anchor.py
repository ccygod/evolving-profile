"""Resolve a short follow-up from the live transcript, without calling any model.

"备份后删除", "推荐1" or "继续" name no object of their own: the object sits in the
question the assistant asked last, or in the last request the user spelled out.  This
module lifts those two spans verbatim so retrieval searches for the real subject.  The
anchor is a search hint only: authority, permission and routing keep reading the raw
sentence.
"""
import json
import os
import re

from . import message_origin

MAX_SHORT_CHARS = 24
TAIL_BYTES = 1024 * 1024
MAX_ASK_CHARS = 160
MAX_REQUEST_CHARS = 90
_INSIGHT = re.compile(r"`?★ Insight.*?(?:`─{5,}`|\Z)", re.S)
_CODE = re.compile(r"```.*?(?:```|\Z)", re.S)
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_NOISE = re.compile(r"</?pasted_content[^>]*>|https?://\S+")
_HOST_BLOCK = re.compile(
    r"<(system-reminder|task-notification|agent-message|teammate-message|side-sessions-event|ci-monitor-event)\b.*?(?:</\1>|\Z)"
    r"|\A\s*(?:\[SYSTEM NOTIFICATION|Stop hook feedback|Base directory for this skill|This session is being continued from).*", re.S)
_OPTION = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?(\d{1,2})[.、)）]\s*(.+)$")
_CHOICE = re.compile(r"^(?:推荐|选|第|方案|执行|做)?\s*(\d{1,2})\s*(?:条|个|项|吧|号)?[。.!！]?$")


def enabled():
    return os.environ.get("EP_FOLLOWUP_ANCHOR", "1") != "0"


def antigravity_tail(path, max_bytes=TAIL_BYTES):
    """Recent messages of an Antigravity transcript, whose rows the Codex reader does not know.

    For the recall side only: Antigravity turns are stored through the ledger bridge, so the
    shared reader must keep returning nothing for them or they would be retained twice.
    """
    if "/.gemini/" not in str(path or "") or not os.path.isfile(path):
        return []
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - max_bytes))
        if size > max_bytes:
            handle.readline()
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    messages = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        content = entry.get("content") if isinstance(entry, dict) else None
        if not isinstance(content, str) or not content.strip():
            continue
        if entry.get("type") == "USER_INPUT" and entry.get("source") in (None, "USER_EXPLICIT"):
            asked = _USER_REQUEST.search(content)
            messages.append({"role": "user", "content": (asked.group(1) if asked else content).strip()})
        elif entry.get("type") == "PLANNER_RESPONSE":
            messages.append({"role": "assistant", "content": content.strip()})
    return messages


def said_by_person(text):
    """False for what a host puts into the user's role itself: reminders, task notices, relayed agent reports,
    the app's own "please continue"."""
    return bool(_HOST_BLOCK.sub("", str(text or "")).strip()) and not message_origin.is_resume_notice(text)


def compact(value):
    return re.sub(r"\s+", "", str(value or ""))


def _plain(text):
    text = _LINK.sub(r"\1", _CODE.sub("\n", _INSIGHT.sub("\n", str(text or ""))))
    return re.sub(r"[*`#>]+", "", _NOISE.sub(" ", _HOST_BLOCK.sub(" ", text)))


def _clip(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def last_question(text):
    """The last question the assistant put to the user, with the sentence before it if it is terse."""
    lines = [line.strip() for line in _plain(text).split("\n") if line.strip() and not line.lstrip().startswith("|")]
    for line in reversed(lines[-8:]):
        sentences = [s for s in re.split(r"(?<=[。！？?!])", line) if s.strip()]
        for index in range(len(sentences) - 1, -1, -1):
            if sentences[index].rstrip().endswith(("？", "?")):
                asked = sentences[index].strip()
                if len(asked) < 24 and index:
                    asked = sentences[index - 1].strip() + asked
                return asked
    return ""


def chosen_option(prompt, text):
    match = _CHOICE.match(compact(prompt))
    if not match:
        return ""
    for line in reversed(_plain(text).split("\n")):
        option = _OPTION.match(line)
        if option and option.group(1) == match.group(1):
            return option.group(2).strip()
    return ""


def headline(text):
    for line in _plain(text).split("\n"):
        line = line.strip()
        if len(line) >= 8 and not line.startswith(("|", "<", "[")):
            return re.split(r"(?<=[。！？])", line)[0]
    return ""


def last_request(prompt, messages):
    """The latest earlier message in which the person asked for something; bare go-aheads are skipped."""
    current = compact(prompt)
    for message in reversed(messages or []):
        text = message.get("content")
        if message.get("role") == "user" and isinstance(text, str) and said_by_person(text):
            plain = _plain(text).strip()
            if len(compact(plain)) > MAX_SHORT_CHARS / 2 and compact(plain) != current:
                return _clip(plain, MAX_REQUEST_CHARS)
    return ""


def build_anchor(prompt, messages):
    """Return {"text", "parts"} for a short follow-up, or {} when nothing earlier applies."""
    current = compact(prompt)
    if not current or len(current) > MAX_SHORT_CHARS:
        return {}
    rows = [(str(m.get("role") or ""), m.get("content")) for m in messages or [] if isinstance(m, dict)]
    rows = [(role, text) for role, text in rows if isinstance(text, str) and text.strip()
            and said_by_person(text)
            and not (role == "user" and compact(text) == current)]
    said = next((text for role, text in reversed(rows) if role == "assistant"), "")
    pointed = chosen_option(prompt, said) or last_question(said)
    asked = pointed or headline(said)
    request = next((text for role, text in reversed(rows)
                    if role == "user" and len(compact(text)) > MAX_SHORT_CHARS / 2), "")
    parts = {}
    if asked:
        parts["asked"] = _clip(asked, MAX_ASK_CHARS)
    # A concrete question already names the object; an older request would only dilute it.
    if request and len(pointed) < 16:
        parts["request"] = _clip(_plain(request), MAX_REQUEST_CHARS)
    if not parts:
        return {}
    return {"text": " ".join(parts.values()), "parts": parts}


def anchored_query(prompt, anchor):
    text = str((anchor or {}).get("text") or "").strip()
    return f"{str(prompt).strip()}（接上文：{text}）" if text else str(prompt)
