"""Who said this message, and is it a copy? The one place that answers it, for every reader of a transcript.

The event adapters (events/adapters/*.py), the Claude desktop converter (claude-code/desktop_rollout.py), the
ledger-to-Bank bridge (v6/ledger_bank_bridge.py) and the rollout writers each used to decide this for
themselves, so a fix reached one of them and missed the others. They now ask here and keep only their own
policy: what to do with each kind (keep, flag, turn into an assistant report, leave out).

Kinds
  human         the person typed, pasted or dictated it. The default: whatever nothing proves otherwise.
  agent_typed   another agent operated the app and typed it (computer use); only ``typed_by_agent`` can tell.
  agent         a subagent's report, a task notification, another session's message, a parent agent's assignment.
  host          text the app wrote: reminders, recaps after compaction, slash-command records, resume notices.
  test          a session a launcher declared synthetic, or a test runner's fixed prompt.

Evidence, strongest first: what the host recorded about the entry (``origin.kind``, ``isMeta``,
``isCompactSummary``, a rollout whose source is a subagent), then a closed list of structures hosts write.
Wording alone never makes a text non-human. When the host says a person sent it, only a recap flag or a text
that is nothing but injected blocks can say otherwise.

Copies: forking a conversation copies its history into the new transcript. ``inherited_from`` names the session
the entry was first said in, read from the entry itself (Claude keeps the old ``sessionId``; a Codex turn id
carries the time the turn began, which is then before the fork).

Standard library only and no relative imports: events/ and claude-code/ are installed apart from host-adapter/
and load this file by path.
"""
from __future__ import annotations

import importlib.util
import os
import re
from datetime import datetime, timedelta
from typing import NamedTuple, Optional

HUMAN, AGENT_TYPED, AGENT, HOST, TEST = "human", "agent_typed", "agent", "host", "test"
KINDS = (HUMAN, AGENT_TYPED, AGENT, HOST, TEST)
#: ``tool.entered_by`` of a stored user event whose text another agent typed.
ENTERED_BY_AGENT = "another_agent"


class Origin(NamedTuple):
    kind: str
    text: str                              # what is left once injected blocks are gone; "" when nothing is
    reason: str = ""                       # a fixed label, never text from the message
    message_id: Optional[str] = None       # the host's own id of the message, the same in every copy
    inherited_from: Optional[str] = None   # the session it was first said in, when this is a copy

    @property
    def by_person(self) -> bool:
        return self.kind == HUMAN


def _sibling(name):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    spec = importlib.util.spec_from_file_location("ep_origin_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


strip = _sibling("host_block_strip")


def test_sessions() -> set:
    """Sessions a launcher declared synthetic before the host started (synthetic_traffic). Everything in them is a test."""
    return _sibling("synthetic_traffic").session_ids()


test_sessions.__test__ = False      # not a pytest case

# ------------------------------------------------------------------ structures hosts write

#: Leading tags no person types, whichever host carried them.
GENERIC_TAGS = ("task-notification", "local-command-caveat", "local-command-stdout", "local-command-stderr",
                "persisted-output", "scheduled-task", "agent-message", "teammate-message", "cross-session-message",
                "system-reminder", "side-sessions-event", "ci-monitor-event")
COMPACT_SUMMARY_PREFIX = "This session is being continued from a previous conversation"
GENERIC_PREFIXES = (COMPACT_SUMMARY_PREFIX, "Another Claude session sent a message:")
# Codex hands these to the model with role=user (structure seen in real rollouts: environment/plugin/app/browser
# context blocks, automation heartbeats, hook prompts, abort and subagent notices, delegated tasks, skill bodies,
# the AGENTS.md block, the auto-review prompt). Names ending in "_" are prefixes.
# <send_user_message_question_reply> is the person's own answer in an envelope: not listed.
CODEX_TAGS = ("environment_context", "external_codex_apps_", "recommended_plugins", "heartbeat",
              "in-app-browser-context", "hook_prompt", "turn_aborted", "subagent_notification",
              "codex_internal_context", "codex_delegation", "skill", "user_instructions")
CODEX_PREFIXES = ("# AGENTS.md instructions", "The following is the Codex agent history")
WORKBUDDY_TAGS = ("cb_summary", "conversation_history_summary", "task-notification")
_AGENT_TAGS = {"task-notification", "agent-message", "teammate-message", "cross-session-message",
               "subagent_notification", "codex_delegation"}

_SCHEDULED = ("<scheduled-task", "[SCHEDULED TASK - AUTOMATED FIRING")
_SPAWN_BACKGROUND = "Background (from the session that started this one):"
_INTERRUPTED = re.compile(r"\[Request interrupted by user(?: for tool use)?\]\s*$")
# Fixed sentences the Claude app sends when the person presses Continue or allows one command. The reason in front
# varies ("I hit my usage limit", "Something went wrong", "The app was quit"), so the frame is what is matched.
_RESUME = re.compile(
    r"\s*(?:[^\n]{1,80} while you were working(?:, but it has reset now)?\. Please continue from where you left off\.\s*$"
    r"|Claude Code restarted while your background agents were working, which stopped them\. Please resume each one\b"
    r"|Permission granted for this exact command only, as one whole string:)")
_COMMAND_NAME = re.compile(r"<command-name>\s*(/?[^<\s]+)\s*</command-name>")
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
#: Commands that set the app up; their argument is a value, not something the person says.
_SETTING_COMMANDS = {"model", "autocompact", "compact", "context", "clear", "config", "cost", "usage", "status", "login",
                     "logout", "effort", "fast", "output-style", "permissions", "mcp", "plugin", "hooks", "agents", "resume",
                     "exit", "help", "memory", "theme", "vim"}
# A test runner drives WorkBuddy with one fixed sentence per run: read the folder, do what its 任务.txt says.
# Deliberately narrow: ordinary requests that name a folder or a file must never match.
_RUNNER_PROMPT = re.compile(r"^请读取文件夹\s*[^\n]{1,400}里的\s*[\"“]?任务\.txt[\"”]?\s*[，,]\s*(?:严格)?按里面的要求")
_USER_QUERY_TAG = re.compile(r"</?user_query>", re.I)
_USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_PASTE_TAG = re.compile(r"</?pasted_content\b[^>]*>")


def is_resume_notice(text) -> bool:
    """The app's own "please continue" sentence (reminders around it ignored): it resumes work and names no goal."""
    text = strip.strip_host_blocks(str(text or "").strip(), delivered=None, stats={}).strip()
    return bool(_RESUME.match(text))


def is_task_notification(text) -> bool:
    """A finished background task (<status>) or a Monitor event (<event>), as one complete envelope."""
    return (text.startswith("<task-notification>") and "<task-id>" in text
            and ("<status>" in text or "<event>" in text) and "</task-notification>" in text)


def is_hand_back(text) -> bool:
    """A subagent's final report delivered as a user message (with or without its leading sentence)."""
    return ("[Subagent hand-back]" in text and "<agent-message " in text
            and text.startswith(("Another Claude session sent a message:", "<agent-message ")))


def is_runner_prompt(text) -> bool:
    return bool(_RUNNER_PROMPT.match((text or "").strip()))


def generated_structure(text, tags=(), prefixes=()):
    """Name of the host-generated structure a text starts with ("tag:..." / "prefix:..."), or None."""
    head = (text or "").lstrip()
    if not head:
        return None
    for prefix in tuple(prefixes) + GENERIC_PREFIXES:
        if head.startswith(prefix):
            return "prefix:" + prefix[:24].strip()
    tag = re.match(r"<([A-Za-z][\w\-]*)", head)
    if not tag:
        return None
    name = tag.group(1)
    if name in tuple(tags) + GENERIC_TAGS or any(t.endswith("_") and name.startswith(t) for t in tags):
        return "tag:" + name
    return None


def _structure_kind(structure) -> str:
    if structure.startswith("tag:"):
        return AGENT if structure[4:] in _AGENT_TAGS else HOST
    return AGENT if structure.startswith("prefix:Another Claude") else HOST


def text_origin(text, *, tags=(), prefixes=(), delivered=None, stats=None) -> Origin:
    """A user-role text about which the host recorded nothing: strip injected blocks, then look at its structure."""
    text = strip.strip_host_blocks(str(text or "").strip(), delivered=delivered, stats=stats if stats is not None else {}).strip()
    if not text:
        return Origin(HOST, "", "injection_only")
    if strip.has_unclosed_leading_block(text):
        return Origin(HOST, text, "unclosed_host_block")
    structure = generated_structure(text, tags, prefixes)
    if structure:
        return Origin(_structure_kind(structure), text, structure)
    return Origin(HUMAN, text)


# ------------------------------------------------------------------ one entry per host

def claude_message_id(entry):
    queued = entry.get("attachment") if isinstance(entry.get("attachment"), dict) else {}
    return entry.get("uuid") or queued.get("source_uuid")


def claude_inherited_from(entry, own_session):
    """The session a copied entry was first said in. ``own_session`` is the transcript's file name."""
    said_in = entry.get("sessionId")
    return str(said_in) if own_session and said_in and str(said_in) != str(own_session) else None


def claude_user(entry, text, *, own_session=None, delivered=None, after_boundary=False, stats=None) -> Origin:
    """One user-role text of a Claude Code / Claude desktop entry (a ``user`` row or a ``queued_command`` attachment).

    ``after_boundary``: the entry directly follows a compaction boundary (only consulted when the entry has no
    ``isCompactSummary`` field). ``delivered``: the session's record of injected blocks (host_block_strip.Delivered)."""
    message_id, inherited = claude_message_id(entry), claude_inherited_from(entry, own_session)

    def out(kind, body, reason=""):
        return Origin(kind, body, reason, message_id, inherited)

    queued = entry.get("attachment") if isinstance(entry.get("attachment"), dict) else {}
    recorded = entry.get("origin") or queued.get("origin")
    recorded = recorded.get("kind") if isinstance(recorded, dict) else None
    text = strip.strip_host_blocks(str(text or "").strip(), delivered=delivered, stats=stats if stats is not None else {}).strip()
    if entry.get("isSidechain"):
        return out(AGENT, text, "sidechain")
    if not text:
        return out(HOST, "", "injection_only")
    flag = entry.get("isCompactSummary")
    if flag is True or (flag is None and after_boundary and text.startswith(COMPACT_SUMMARY_PREFIX)):
        return out(HOST, text, "compact_summary")
    if is_hand_back(text):
        return out(AGENT, text, "hand_back")
    if recorded == "human":
        return out(HUMAN, text)
    if recorded == "task-notification" or is_task_notification(text):
        return out(AGENT, text, "task_notification")
    if recorded == "peer":
        return out(AGENT, text, "peer_message")
    if entry.get("isMeta") or queued.get("isMeta"):
        return out(HOST, text, "meta")
    if recorded == "auto-continuation" or _RESUME.match(text):
        return out(HOST, text, "resume_notice")
    if _INTERRUPTED.match(text):
        return out(HOST, text, "interrupted_notice")
    if text.startswith(_SPAWN_BACKGROUND):
        return out(AGENT, text, "spawn_prompt")
    if text.startswith(_SCHEDULED):
        return out(HOST, text, "scheduled")
    if text.startswith("<command-"):
        name, args = _COMMAND_NAME.search(text), _COMMAND_ARGS.search(text)
        said = args.group(1).strip() if args else ""
        if name and said and name.group(1).lstrip("/") not in _SETTING_COMMANDS:
            return out(HUMAN, "/%s %s" % (name.group(1).lstrip("/"), said), "command_with_words")
        return out(HOST, text, "command_record")
    if strip.has_unclosed_leading_block(text):
        # The block's end is unknown and the person's words may follow: kept, the caller warns.
        return out(HUMAN, text, "unclosed_host_block")
    structure = generated_structure(text)
    if structure and not structure.startswith("prefix:This session"):   # a pasted recap is the person's paste
        return out(_structure_kind(structure), text, structure)
    return out(HUMAN, text)


def _uuid7_ms(value):
    """Milliseconds since the epoch in a time-ordered UUID (version 7), or None."""
    digits = str(value or "").replace("-", "")
    return int(digits[:12], 16) if re.fullmatch(r"[0-9a-fA-F]{12}7[0-9a-fA-F]{19}", digits) else None


class CodexSession:
    """What a rollout's first ``session_meta`` says about everything below it."""

    def __init__(self, meta=None):
        meta = meta or {}
        source = meta.get("source")
        self.subagent = isinstance(source, dict) and "subagent" in source
        self.forked_from = meta.get("forked_from_id")
        self.started_ms = None
        try:
            self.started_ms = datetime.fromisoformat(str(meta.get("timestamp")).replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            pass

    def inherited_from(self, payload, turn_id=None):
        """A copied message keeps its turn id, and that turn began before this session did."""
        if not self.forked_from or self.started_ms is None:
            return None
        passed = payload.get("internal_chat_message_metadata_passthrough") or {}
        began = _uuid7_ms(passed.get("turn_id") or turn_id)
        return str(self.forked_from) if began is not None and began < self.started_ms else None


def codex_user(payload, text, session=None, *, turn_id=None, stats=None) -> Origin:
    session = session or CodexSession()
    found = text_origin(text, tags=CODEX_TAGS, prefixes=CODEX_PREFIXES, stats=stats)
    inherited = session.inherited_from(payload, turn_id)
    kind, reason = found.kind, found.reason
    if kind == HUMAN and session.subagent and not inherited:
        kind, reason = AGENT, "subagent_prompt"      # the parent agent wrote it; the person's words are in the copies
    return Origin(kind, found.text, reason, payload.get("id"), inherited)


def antigravity_request(content) -> str:
    match = _USER_REQUEST.search(content)
    return (match.group(1) if match else content).strip()


def antigravity_user(entry, *, stats=None) -> Origin:
    """A USER_INPUT step. Real ones are source USER_EXPLICIT and wrapped in <USER_REQUEST>."""
    content = entry.get("content")
    found = text_origin(antigravity_request(content) if isinstance(content, str) else "", stats=stats)
    step = entry.get("step_index")
    message_id = None if step is None else str(step)
    if found.kind == HUMAN and entry.get("source") not in (None, "USER_EXPLICIT"):
        return Origin(HOST, found.text, "input_not_explicit", message_id)
    return found._replace(message_id=message_id)


def workbuddy_user(entry, text, *, sidechain=False, delivered=None, stats=None) -> Origin:
    message_id = entry.get("id")
    text = strip.strip_host_blocks(str(text or ""), delivered=delivered, stats=stats if stats is not None else {}).strip()
    injected = re.match(r"<(%s)\b" % "|".join(WORKBUDDY_TAGS), text, re.I)
    if injected:
        name = injected.group(1).lower()
        return Origin(AGENT if name in _AGENT_TAGS else HOST, "", "tag:" + name, message_id)
    text = _USER_QUERY_TAG.sub("", text).strip()
    if not text:
        return Origin(HOST, "", "injection_only", message_id)
    if sidechain:
        return Origin(AGENT, text, "sidechain", message_id)
    if is_runner_prompt(text):
        return Origin(TEST, text, "runner_prompt", message_id)
    if text.startswith("<teammate-message"):
        return Origin(AGENT, text, "tag:teammate-message", message_id)
    return Origin(HUMAN, text, "", message_id)


# ------------------------------------------------------------------ messages already in the event ledger

def without_paste_tags(text) -> str:
    """Dictation tools and long texts arrive as a paste: the person sent it, and often it is all they said."""
    return _PASTE_TAG.sub("", text).strip() if str(text or "").lstrip().startswith("<pasted_content") else text


def entered_by_agent(tool) -> bool:
    return isinstance(tool, dict) and tool.get("entered_by") == ENTERED_BY_AGENT


# Another agent can operate an app through computer use; the app then records the text it typed as a user
# message. The ledger also holds that agent's typing action, moments before or (batched typing) just after.
TYPED_BEFORE = timedelta(hours=1)
TYPED_AFTER = timedelta(minutes=5)
TYPED_HEAD_CHARS = 24       # compared without spaces and punctuation; the ledger keeps the head of a tool input
TYPED_HEAD_MIN = 12
TYPING_TOOL_SQL = "computer.?use"


def letters(text) -> str:
    return re.sub(r"[\W_]+", "", str(text or "").replace("\\n", ""))


def typed_heads(messages) -> dict:
    """{key: head} of the messages long enough to recognise. ``messages``: (key, time, text)."""
    heads = {key: letters(text)[:TYPED_HEAD_CHARS] for key, at, text in messages if at is not None}
    return {key: head for key, head in heads.items() if len(head) >= TYPED_HEAD_MIN}


def typed_by_agent(messages, actions) -> frozenset:
    """Keys of the messages another agent typed. ``actions``: (time, input) of computer-use calls in other sessions."""
    heads = typed_heads(messages)
    times = {key: at for key, at, _text in messages if key in heads}
    typed = [(at, letters(target)) for at, target in actions]
    return frozenset(key for key, head in heads.items()
                     if any(times[key] - TYPED_BEFORE <= at <= times[key] + TYPED_AFTER and head in text for at, text in typed))
