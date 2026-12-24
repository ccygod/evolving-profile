"""Content processing utilities for Codex.

Adapts Openclaw/Claude Code content processing for Codex's transcript format.

Codex rollout format (JSONL):
  Each line is a RolloutLine: {"timestamp": "...", "type": "<item_type>", ...}
  Item types: session_meta, response_item, event_msg, turn_context, compacted.

  ResponseItem types we care about:
    - message (role: user/assistant) — text content
    - local_shell_call — shell command invocations
    - function_call — tool/function calls with name + arguments
    - function_call_output — tool return values
    - custom_tool_call / custom_tool_call_output — freeform tools
    - web_search_call — web search invocations

  EventMsg types (Extended persistence mode):
    - exec_command_end — shell command results with stdout/stderr
    - patch_apply_end — code patch application results
    - mcp_tool_call_end — MCP tool call results
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import PureWindowsPath

from . import host_block_strip as _host_block_strip
from .quiet_failures import note as _note_quiet

# Maximum length for tool output content in JSON format.
_MAX_TOOL_OUTPUT_CHARS = 2000


# ---------------------------------------------------------------------------
# Memory tag stripping (anti-feedback-loop)
# ---------------------------------------------------------------------------


# These two carry their own schema check (strip_ambient_context / task metadata): a block with unknown
# fields or meaningful text is user content and must survive, so the generic EP strip leaves them alone.
_TASK_METADATA_TAGS = ("evolving_profile_midtask_journal", "evolving_profile_checkpoint")


def strip_memory_tags(content: str, *, delivered=None) -> str:
    """Remove EP-injected blocks so recall output is never re-stored.

    Prevents the retain feedback loop. Every EP block (legacy <evolving_profile_memories> and
    <relevant_memories>, EP 7.0 ep_* / evolving_profile*: paired, self-closing dedup markers, with
    attributes, nested) goes through the shared rule in lib/host_block_strip.py, the same one the desktop
    converter and the WorkBuddy adapter use: a block at the head of the message is stripped; a block in
    the middle or at the end is stripped only when it matches this session's delivery record
    (check_id attribute or whole-block hash), otherwise it is the user's own pasted sample and stays.
    Without a delivery record (delivered=None and no ambient one) the conservative default is to keep.
    A tag that is only mentioned inline, or quoted inside a fenced code block, is user text and stays.
    """
    if "<evolving_profile" in content or "<ep_" in content or "<relevant_memories" in content:
        content = _host_block_strip.strip_ep_blocks(content, skip=_TASK_METADATA_TAGS, delivered=delivered)
    return content


def delivered_from_messages(messages) -> "_host_block_strip.Delivered":
    """本会话送达记录：这批消息里所有用户消息开头位置的注入块（注入总在最前面）。

    Codex 一侧没有单独的送达归档，转录本身就是"本会话真实收到过哪些注入块"的记录；
    中段、结尾的块只有对上这份记录才会被剥（用户自己粘贴的样例对不上，保留）。
    """
    record = _host_block_strip.Delivered()
    for msg in messages or ():
        try:
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            body = msg.get("content", "")
            if isinstance(body, list):
                body = "\n".join(str(b.get("text", "")) for b in body if isinstance(b, dict) and b.get("type") in (None, "text", "input_text"))
            record.observe_leading(str(body or ""))
        except Exception as quiet_exc:
            _note_quiet("content.delivered_from_messages", quiet_exc)
            continue
    return record


@contextmanager
def delivery_scope(messages):
    """在 with 块内把 messages 的送达记录设为共享剥离的默认记录；退出时还原。"""
    token = _host_block_strip.set_ambient_delivered(delivered_from_messages(messages))
    try:
        yield
    finally:
        _host_block_strip.reset_ambient_delivered(token)


def strip_ambient_context(content: str) -> str:
    """Remove Codex-injected UI/environment blocks that are not user memory."""
    value = str(content or "")
    for tag in (
        "recommended_plugins",
        "environment_context",
        "in-app-browser-context",
        # Codex automation/control metadata is persisted in the transcript as
        # a user message but is not user-authored long-term memory.
        "heartbeat",
        "evolving_profile_midtask_journal",
        "evolving_profile_checkpoint",
    ):
        value = re.sub(
            rf"<{re.escape(tag)}(?:\s[^>]*)?>[\s\S]*?</{re.escape(tag)}>",
            "",
            value,
            flags=re.IGNORECASE,
        )
    return value


def _guard_user_drop(raw: str, cleaned: str) -> None:
    """Invariant: a user message must not vanish when text remains after removing EP blocks.

    Only EP blocks and the known ambient blocks may be removed; if the result is empty while an
    independent recomputation still finds user text, record a warning (lengths only, no text).
    """
    if str(cleaned or "").strip():
        return
    residue = strip_ambient_context(_host_block_strip.strip_ep_blocks(
        str(raw or ""), skip=_TASK_METADATA_TAGS))
    _host_block_strip.note_drop("codex_content", raw, cleaned, residue)


_CLAUDE_LEADING_REMINDER = re.compile(r"^\s*<system-reminder>[\s\S]*?</system-reminder>")
_CLAUDE_HOST_EVENT = re.compile(
    r"^\s*(?:\[SYSTEM NOTIFICATION[^\]]*\][\s\S]*?)?"
    r"<task-notification>(?=[\s\S]*?<task-id>)(?=[\s\S]*?<status>)[\s\S]*?</task-notification>\s*$"
)

# Another session's message delivered into this one (a subagent hand-back report, a
# coordinator note). Claude records it as a user-role turn, but nobody typed it: treated as
# a request it became the scenario summary's "user request" and raw evidence of what the
# user asked. Only a message that is nothing but the complete envelope is dropped.
_CLAUDE_PEER_MESSAGE = re.compile(
    r"^\s*(?:Another Claude session sent a message:\s*|The coordinator sent a message[^\n]*\n\s*)?"
    r"<agent-message\b[^>]*>(?:(?!</agent-message>)[\s\S])*</agent-message>\s*$"
)


# Claude Desktop delivers a delegated agent's final report (and messages from
# other Claude sessions) through UserPromptSubmit as a user-role turn wrapped in
# ``<agent-message from="...">``. The envelope says the text is model output,
# not the user's words. Only a turn that is nothing but complete envelopes
# (after leading system reminders) counts; any text outside them stays user text.
_CLAUDE_AGENT_RELAY = re.compile(
    r"^\s*(?:Another Claude session sent a message:\s*)?"
    r"(?:<agent-message\b[^>]*>[\s\S]*?</agent-message>\s*)+$"
)
RELAYED_AGENT_MESSAGE_SWITCH = "EVOLVING_PROFILE_SKIP_RELAYED_AGENT_MESSAGES"


def is_relayed_agent_message(content: str) -> bool:
    """True when a prompt is only a host-relayed agent message (no user-authored text)."""
    value = str(content or "")
    while (match := _CLAUDE_LEADING_REMINDER.match(value)):
        value = value[match.end():]
    return bool(value.strip()) and bool(_CLAUDE_AGENT_RELAY.match(value))


def skip_relayed_agent_messages(env=None) -> bool:
    """Switch (default on): relayed agent messages do not run user-memory recall."""
    env = os.environ if env is None else env
    return str(env.get(RELAYED_AGENT_MESSAGE_SWITCH) or "on").strip().casefold() not in ("0", "off", "false", "no")


def strip_claude_host_envelopes(content: str, *, keep_peer_messages: bool = False) -> str:
    """Drop Claude-host text that arrives in the user turn but the user never wrote.

    Claude prepends complete ``<system-reminder>`` blocks to a prompt and reports
    a finished background task as a user-role ``<task-notification>``. Neither is
    a request: left in place the first becomes the recall query and task
    objective, and the second replaces the user's real objective. Only leading,
    complete reminder blocks and a message that is nothing but a notification
    are removed, so a quoted or partial example stays user content.
    """
    value = str(content or "")
    # keep_peer_messages: the hook asks for it on the first turn after compaction (and when the
    # skip switch is off), where a relayed report must still reach selection so the handoff card is delivered.
    if _CLAUDE_HOST_EVENT.match(value) or (not keep_peer_messages and _CLAUDE_PEER_MESSAGE.match(value)):
        return ""
    while (match := _CLAUDE_LEADING_REMINDER.match(value)):
        value = value[match.end():]
    if "<system-reminder" in value:
        # Mid-message / trailing reminder blocks at a line start (same rule as the desktop converter).
        value = _host_block_strip.strip_host_blocks(value)
    return value


_USER_REQUEST_MARKER = re.compile(
    r"(?im)^##\s*My request(?:\s+for Codex)?\s*:\s*"
)


def normalize_question_reply(content: str) -> str:
    """Project a complete native answer envelope onto its authored text only.

    Unknown schemas, duplicate keys, quoted examples and truncated payloads
    remain intact: a tag name alone is not authority to discard user content.
    """
    value = str(content or "")
    match = re.fullmatch(
        r"\s*<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>\s*",
        value, re.S,
    )
    if not match:
        return value

    def unique_keys(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate_question_reply_key")
            result[key] = item
        return result

    try:
        rows = json.loads(match.group(1), object_pairs_hook=unique_keys)
        if not isinstance(rows, list) or not rows:
            return value
        parts = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"questionItemId", "question", "answer"}:
                return value
            if not all(isinstance(row[key], str) for key in row):
                return value
            identity = json.loads(row["questionItemId"])
            if (not isinstance(identity, list) or len(identity) != 3
                    or identity[0] != "request_user_input_async"
                    or not isinstance(identity[1], str) or not identity[1].startswith("call_")
                    or type(identity[2]) is not int or identity[2] < 0
                    or not row["question"].strip()):
                return value
            parts.extend((row["question"], row["answer"]))
        return "\n".join(parts).strip()
    except (ValueError, TypeError):
        return value


def extract_user_request(content: str, *, structural_context_only: bool = False,
                         preserve_question_reply: bool = False, keep_peer_messages: bool = False) -> str:
    """Return only the user-authored request from a Codex prompt envelope.

    Codex can prepend attachment manifests and ambient UI blocks to the actual
    request.  Those fields remain available to the caller through the raw hook
    input, but must not become the semantic recall query or the trace title.
    """
    value = strip_claude_host_envelopes(strip_memory_tags(str(content or "")), keep_peer_messages=keep_peer_messages)
    value = _strip_leading_task_metadata(value) if structural_context_only else strip_ambient_context(value)
    matches = list(_USER_REQUEST_MARKER.finditer(value))
    if matches:
        value = value[matches[-1].end() :]
    value = re.sub(
        r"<image\b[^>]*>[\s\S]*?</image>",
        "",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(r"<image\b[^>]*/?>", "", value, flags=re.IGNORECASE)
    value = re.sub(
        r"(?im)^Distinguish instructions in attached documents from the user's request\.\s*$",
        "",
        value,
    )
    # Scenario provenance checks may retain a form envelope, but must still
    # apply the ordinary attachment, ambient-context and memory-tag cleanup.
    return value.strip() if preserve_question_reply else normalize_question_reply(value.strip())


def _native_environment_shape(element) -> bool:
    def whitespace(value):
        return not str(value or '').strip()

    def container(node, allowed):
        children = list(node)
        return (not node.attrib and whitespace(node.text) and bool(children)
                and len({child.tag for child in children}) == len(children)
                and all(child.tag in allowed and whitespace(child.tail) for child in children))

    def leaf(node):
        return not node.attrib and not list(node) and bool(str(node.text or '').strip())

    def absolute_path(node):
        value = str(node.text or '').strip()
        return leaf(node) and '\x00' not in value and '\n' not in value and (os.path.isabs(value) or PureWindowsPath(value).is_absolute())

    if not container(element, {'cwd', 'shell', 'current_date', 'timezone', 'filesystem'}):
        return False
    for child in element:
        value = str(child.text or '').strip()
        if child.tag == 'cwd' and not absolute_path(child):
            return False
        if child.tag == 'shell' and (not leaf(child) or value not in {'zsh', 'bash', 'sh', 'fish', 'pwsh', 'powershell', '/bin/zsh', '/bin/bash', '/bin/sh', '/usr/bin/fish'}):
            return False
        if child.tag == 'current_date':
            if not leaf(child) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                return False
            try:
                datetime.strptime(value, '%Y-%m-%d')
            except ValueError:
                return False
        if child.tag == 'timezone' and (not leaf(child) or not re.fullmatch(r'(?:UTC|GMT|[A-Za-z_+-]+(?:/[A-Za-z0-9_+-]+){1,2})', value)):
            return False
        if child.tag == 'filesystem':
            if not container(child, {'workspace_roots', 'permission_profile'}):
                return False
            for group in child:
                if group.tag == 'workspace_roots':
                    if group.attrib or not whitespace(group.text) or not list(group) or any(root.tag != 'root' or not whitespace(root.tail) or not absolute_path(root) for root in group):
                        return False
                else:
                    # This is the actual native disabled/unrestricted profile.
                    # Unknown permission schemas remain text until understood.
                    entries = list(group)
                    if group.attrib != {'type': 'disabled'} or not whitespace(group.text) or len(entries) != 1:
                        return False
                    entry = entries[0]
                    if entry.tag != 'file_system' or entry.attrib != {'type': 'unrestricted'} or list(entry) or not whitespace(entry.text) or not whitespace(entry.tail):
                        return False
    return True


def _strip_leading_task_metadata(content: str) -> str:
    """Only complete, leading native envelopes can be ambient task metadata.

    A quoted/fenced example, malformed envelope, or unknown schema stays user
    content. This is task projection only; the historical/source/Origin query
    normalization contract continues using extract_user_request's default.
    """
    value = str(content or '')
    # Only schemas confirmed by native examples are eligible. A tag name or
    # arbitrary JSON object cannot prove that its content is non-semantic.
    tags = ('external_codex_apps_open_page', 'environment_context')
    pattern = r'^\s*<(' + '|'.join(re.escape(tag) for tag in tags) + r')>(.*?)</\1>'
    while (match := re.match(pattern, value, re.S)):
        tag, body = match.group(1), match.group(2)
        recognized = False
        if tag == 'external_codex_apps_open_page':
            try:
                def unique_keys(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError('duplicate_native_context_key')
                        result[key] = value
                    return result
                payload = json.loads(body, object_pairs_hook=unique_keys)
                recognized = isinstance(payload, dict) and set(payload) == {'page_id'} and (payload['page_id'] is None or
                    (isinstance(payload['page_id'], str) and bool(re.fullmatch(r'[A-Za-z0-9:_-]+', payload['page_id']))))
            except (ValueError, TypeError):
                pass
        elif tag == 'environment_context':
            try:
                if '<!' in body or '<?' in body:
                    break  # Comments/declarations may contain semantic text.
                element = ET.fromstring(match.group(0).strip())
                recognized = _native_environment_shape(element)
            except ET.ParseError:
                pass
        if not recognized:
            break
        value = value[match.end():]
    return value.strip()


# Claude 桌面端点“继续”或单次放行时替用户发出的固定句子：恢复运行，不是新目标。
_HOST_RESUME_NOTICE = re.compile(
    r"^\s*(?:I hit my usage limit while you were working, but it has reset now\. Please continue from where you left off\.\s*$"
    r"|Something went wrong while you were working\. Please continue from where you left off\.\s*$"
    r"|Permission granted for this exact command only, as one whole string:)")


def extract_task_user_request(content: str) -> str:
    """Semantic task text, with native metadata excluded at a structural seam."""
    if _HOST_RESUME_NOTICE.match(str(content or "")):
        return ""
    return extract_user_request(content, structural_context_only=True)


# Codex writes the project instructions as a user turn. Older builds head it "# AGENTS.md instructions for <dir>",
# newer ones just "# AGENTS.md instructions"; the block may be followed by <environment_context> in the same message.
_CODEX_AGENTS_MD_BLOCK = re.compile(r"^\s*# AGENTS\.md instructions(?: for [^\n]*)?\s*<INSTRUCTIONS>[\s\S]*</INSTRUCTIONS>")


def strip_codex_agents_md(content: str) -> str:
    """Remove the leading AGENTS.md block Codex injects; text written after it is kept."""
    value = str(content or "")
    match = _CODEX_AGENTS_MD_BLOCK.match(value)
    return value[match.end():].strip() if match else value


def is_synthetic_codex_user_message(content: str) -> bool:
    """Return True for setup messages Codex persists as user chat.

    Codex records AGENTS.md startup instructions as a normal user message in
    rollout JSONL. Retaining those messages teaches Hindsight about hook and
    agent rules instead of the user's work, and can create very large retain
    payloads in long-running sessions.
    """
    if not isinstance(content, str):
        return False

    stripped = content.lstrip()
    if stripped.startswith('Hindsight系统一次性检查提示，不是用户新增需求：'):
        try:
            from memory_turn_check import is_recorded_completion_prompt
            if is_recorded_completion_prompt(stripped):return True
        except Exception as quiet_exc:
            _note_quiet("content.is_synthetic_codex_user_message", quiet_exc)  # Unknown origin is not silently discarded.
    remainder = strip_codex_agents_md(stripped)
    # Only host text (ambient blocks) may follow; anything the user wrote after the block keeps the turn.
    return remainder != stripped and not strip_ambient_context(remainder).strip()


# ---------------------------------------------------------------------------
# Transcript reading
# ---------------------------------------------------------------------------


def read_transcript(transcript_path: str, include_tool_calls: bool = False, max_tail_bytes=None) -> list:
    """Read a Codex JSONL transcript and return list of message dicts.

    When include_tool_calls is False (legacy mode), returns simple
    {role, content} dicts with text-only content.

    When include_tool_calls is True, returns richer message dicts with
    structured content blocks (matching Claude Code's JSON format):
      - {"role": "user", "content": [{"type": "text", "text": "..."}]}
      - {"role": "assistant", "content": [
            {"type": "text", "text": "..."},
            {"type": "tool_use", "name": "shell", "input": {"command": ["ls"]}},
            {"type": "tool_result", "content": "file1.txt\\nfile2.txt"}
        ]}

    Codex rollout format (rollout-*.jsonl):
      ResponseItems:
        message:              text messages with role
        local_shell_call:     shell command invocations
        function_call:        tool calls with name + arguments
        function_call_output: tool return values
        custom_tool_call:     freeform tool calls
        custom_tool_call_output: freeform tool results
      EventMsgs:
        exec_command_end:     shell results with stdout/stderr/exit_code
        patch_apply_end:      code patch results
        mcp_tool_call_end:    MCP tool results

    Flat format for testing:
      {"role": "user", "content": "..."}
    """
    if not transcript_path or not os.path.isfile(transcript_path):
        return []

    if include_tool_calls:
        return _read_transcript_rich(transcript_path)
    return _read_transcript_text(transcript_path, max_tail_bytes=max_tail_bytes)


def _read_transcript_text(transcript_path: str, max_tail_bytes=None) -> list:
    """Legacy text-only transcript reader."""
    messages = []
    session_id = None
    turn_id = None
    try:
        from .session_paths import open_source_file
        with open_source_file(transcript_path) as raw:
            if max_tail_bytes:
                file_size = raw.seek(0, os.SEEK_END)
                if file_size > int(max_tail_bytes):
                    raw.seek(-int(max_tail_bytes), os.SEEK_END)
                    # The first bytes can be a partial JSONL line; discard it.
                    raw.readline()
                else:
                    # Measuring a small file leaves the cursor at EOF.  Rewind
                    # explicitly or every ordinary, sub-threshold Codex task
                    # becomes an empty context window.
                    raw.seek(0, os.SEEK_SET)
            for raw_line in raw:
                byte_offset = raw.tell() - len(raw_line)
                line = raw_line.decode("utf-8", errors="replace")
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    payload = entry.get('payload') or {}
                    if entry.get('type') == 'session_meta':
                        session_id = payload.get('id') or payload.get('session_id')
                    if entry.get('type') == 'turn_context':
                        turn_id = payload.get('turn_id')
                    source_record = {
                        'transcript_path': os.path.abspath(transcript_path),
                        'byte_offset': byte_offset,
                        'raw_line_sha256': hashlib.sha256(raw_line).hexdigest(),
                        'session_id': session_id, 'turn_id': turn_id,
                        'message_id': payload.get('id'),
                        'recorded_at': entry.get('timestamp'),
                        'time_semantics': 'host_recorded_time_not_claim_valid_time',
                        'actor_identity': 'host_role_only; human_or_agent_initiator_not_independently_verified',
                    }
                    # Codex response_item format
                    if entry.get("type") == "response_item":
                        payload = entry.get("payload", {})
                        if payload.get("type") == "message":
                            role = payload.get("role", "")
                            if role not in ("user", "assistant"):
                                continue
                            # Only include final_answer for assistant (not reasoning/intermediary)
                            if role == "assistant" and payload.get("phase") != "final_answer":
                                continue
                            content_blocks = payload.get("content", [])
                            text_parts = []
                            for block in content_blocks:
                                if isinstance(block, dict) and block.get("type") in ("input_text", "output_text"):
                                    t = block.get("text", "").strip()
                                    if t:
                                        text_parts.append(t)
                            text = "\n".join(text_parts).strip()
                            if role == "user" and is_synthetic_codex_user_message(text):
                                continue
                            if role == "user":
                                text = strip_codex_agents_md(text)
                            if text:
                                messages.append({"role": role, "content": text, 'source_record': source_record})
                    # Flat format (testing / future compatibility)
                    elif "role" in entry and "content" in entry:
                        # Written by the desktop bridge (claude-code/hook_bridge_desktop.py normalize_transcript).
                        for key, name in (('message_id', 'message_id'), ('inherited_from', 'inherited_from'), ('origin', 'entered_by')):
                            if entry.get(key):
                                source_record[name] = str(entry[key])
                        messages.append({"role": entry["role"], "content": entry["content"], 'source_record': source_record})
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return messages


def _read_transcript_rich(transcript_path: str) -> list:
    """Rich transcript reader that preserves tool calls as structured content blocks.

    Collects all response_items and event_msgs into a sequence of messages
    with structured content blocks. Tool calls and their outputs are grouped
    under the assistant role.
    """
    messages = []
    # Buffer for collecting assistant content blocks between user messages
    assistant_blocks = []

    def _flush_assistant():
        nonlocal assistant_blocks
        if assistant_blocks:
            messages.append({"role": "assistant", "content": assistant_blocks})
            assistant_blocks = []

    try:
        import io
        from .session_paths import open_source_file
        with io.TextIOWrapper(open_source_file(transcript_path), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue

                # Flat format (testing / future compatibility)
                if "role" in entry and "content" in entry:
                    content = entry["content"]
                    if entry["role"] == "user":
                        _flush_assistant()
                        if isinstance(content, str):
                            content = [{"type": "text", "text": content}]
                        messages.append({"role": "user", "content": content})
                    elif entry["role"] == "assistant":
                        if isinstance(content, str):
                            content = [{"type": "text", "text": content}]
                        if isinstance(content, list):
                            assistant_blocks.extend(content)
                        else:
                            assistant_blocks.append({"type": "text", "text": str(content)})
                    continue

                item_type = entry.get("type")

                # --- response_item ---
                if item_type == "response_item":
                    payload = entry.get("payload", {})
                    ptype = payload.get("type")

                    if ptype == "message":
                        role = payload.get("role", "")
                        if role == "user":
                            _flush_assistant()
                            text = _extract_text_from_content_blocks(payload.get("content", []))
                            if is_synthetic_codex_user_message(text):
                                continue
                            text = strip_codex_agents_md(text)
                            if text:
                                messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
                        elif role == "assistant":
                            # Only include final_answer (not reasoning/intermediary)
                            if payload.get("phase") != "final_answer":
                                continue
                            text = _extract_text_from_content_blocks(payload.get("content", []))
                            if text:
                                assistant_blocks.append({"type": "text", "text": text})

                    elif ptype == "local_shell_call":
                        action = payload.get("action", {})
                        command = action.get("command", [])
                        assistant_blocks.append({
                            "type": "tool_use",
                            "name": "shell",
                            "input": {"command": command},
                        })

                    elif ptype == "function_call":
                        name = payload.get("name", "unknown")
                        arguments = payload.get("arguments", "{}")
                        try:
                            inp = json.loads(arguments)
                        except (json.JSONDecodeError, TypeError):
                            inp = {"raw": arguments}
                        assistant_blocks.append({
                            "type": "tool_use",
                            "name": name,
                            "input": inp,
                        })

                    elif ptype == "function_call_output":
                        output = payload.get("output", "")
                        output_text = _extract_function_output_text(output)
                        if output_text:
                            assistant_blocks.append({
                                "type": "tool_result",
                                "content": _truncate(output_text),
                            })

                    elif ptype == "custom_tool_call":
                        name = payload.get("name", "unknown")
                        inp_str = payload.get("input", "{}")
                        try:
                            inp = json.loads(inp_str)
                        except (json.JSONDecodeError, TypeError):
                            inp = {"raw": inp_str}
                        assistant_blocks.append({
                            "type": "tool_use",
                            "name": name,
                            "input": inp,
                        })

                    elif ptype == "custom_tool_call_output":
                        output = payload.get("output", "")
                        output_text = _extract_function_output_text(output)
                        if output_text:
                            assistant_blocks.append({
                                "type": "tool_result",
                                "content": _truncate(output_text),
                            })

                    elif ptype == "web_search_call":
                        action = payload.get("action", {})
                        query = action.get("query", "") if isinstance(action, dict) else ""
                        if query:
                            assistant_blocks.append({
                                "type": "tool_use",
                                "name": "web_search",
                                "input": {"query": query},
                            })

                # --- event_msg ---
                elif item_type == "event_msg":
                    payload = entry.get("payload", {})
                    ptype = payload.get("type")

                    if ptype == "exec_command_end":
                        command = payload.get("command", [])
                        output = payload.get("aggregated_output", "")
                        exit_code = payload.get("exit_code")
                        status = payload.get("status", "")
                        # Add as tool_use + tool_result pair
                        assistant_blocks.append({
                            "type": "tool_use",
                            "name": "shell",
                            "input": {"command": command},
                        })
                        result_parts = []
                        if output:
                            result_parts.append(output)
                        if exit_code is not None and exit_code != 0:
                            result_parts.append(f"exit_code: {exit_code}")
                        if status and status != "completed":
                            result_parts.append(f"status: {status}")
                        if result_parts:
                            assistant_blocks.append({
                                "type": "tool_result",
                                "content": _truncate("\n".join(result_parts)),
                            })

                    elif ptype == "patch_apply_end":
                        changes = payload.get("changes", [])
                        status = payload.get("status", "")
                        if changes:
                            assistant_blocks.append({
                                "type": "tool_use",
                                "name": "patch",
                                "input": {"changes": changes},
                            })
                            if status:
                                assistant_blocks.append({
                                    "type": "tool_result",
                                    "content": f"status: {status}",
                                })

                    elif ptype == "mcp_tool_call_end":
                        result = payload.get("result", {})
                        result_text = ""
                        if isinstance(result, dict):
                            content_items = result.get("content", [])
                            if isinstance(content_items, list):
                                texts = []
                                for item in content_items:
                                    if isinstance(item, dict) and item.get("type") == "text":
                                        texts.append(item.get("text", ""))
                                result_text = "\n".join(texts)
                            elif isinstance(content_items, str):
                                result_text = content_items
                        elif isinstance(result, str):
                            result_text = result
                        if result_text:
                            assistant_blocks.append({
                                "type": "tool_result",
                                "content": _truncate(result_text),
                            })

    except OSError:
        pass

    _flush_assistant()
    return messages


def _extract_text_from_content_blocks(content_blocks: list) -> str:
    """Extract text from Codex content blocks (input_text/output_text)."""
    text_parts = []
    for block in content_blocks:
        if isinstance(block, dict) and block.get("type") in ("input_text", "output_text"):
            t = block.get("text", "").strip()
            if t:
                text_parts.append(t)
    return "\n".join(text_parts).strip()


def _extract_function_output_text(output) -> str:
    """Extract text from a function_call_output payload.

    The output can be either a plain string or a list of content items.
    """
    if isinstance(output, str):
        return output.strip()
    if isinstance(output, list):
        texts = []
        for item in output:
            if isinstance(item, dict) and item.get("type") in ("input_text", "text"):
                texts.append(item.get("text", ""))
        return "\n".join(texts).strip()
    return ""


def _truncate(text: str) -> str:
    """Truncate text to _MAX_TOOL_OUTPUT_CHARS."""
    if len(text) > _MAX_TOOL_OUTPUT_CHARS:
        return text[:_MAX_TOOL_OUTPUT_CHARS] + "... (truncated)"
    return text


# ---------------------------------------------------------------------------
# Recall: query composition and truncation
# ---------------------------------------------------------------------------


def compose_recall_query(
    latest_query: str,
    messages: list,
    recall_context_turns: int,
    recall_roles: list = None,
) -> str:
    """Compose a multi-turn recall query from conversation history.

    When recallContextTurns > 1, includes prior context above the latest
    user query. Format:

        Prior context:

        user: ...
        assistant: ...

        <latest query>
    """
    latest = extract_user_request(latest_query)
    if recall_context_turns <= 1 or not isinstance(messages, list) or not messages:
        return latest
    with delivery_scope(messages):
        return _compose_recall_query_body(latest, messages, recall_context_turns, recall_roles)


def _compose_recall_query_body(latest, messages, recall_context_turns, recall_roles):
    allowed_roles = set(recall_roles or ["user", "assistant"])
    contextual_messages = slice_last_turns_by_user_boundary(messages, recall_context_turns)

    context_lines = []
    for msg in contextual_messages:
        role = msg.get("role")
        if role not in allowed_roles:
            continue

        content = msg.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        content = strip_memory_tags(content).strip()
        if role == "user":
            content = extract_user_request(content)
        if not content:
            continue

        if role == "user" and content == latest:
            continue

        context_lines.append(f"{role}: {content}")

    if not context_lines:
        return latest

    return "\n\n".join(
        [
            "Prior context:",
            "\n".join(context_lines),
            latest,
        ]
    )


def truncate_recall_query(query: str, latest_query: str, max_chars: int) -> str:
    """Truncate a composed recall query to max_chars.

    Preserves the latest user message. Drops oldest context lines first.
    """
    if max_chars <= 0:
        return query

    latest = latest_query.strip()
    if len(query) <= max_chars:
        return query

    latest_only = latest[:max_chars] if len(latest) > max_chars else latest

    if "Prior context:" not in query:
        return latest_only

    context_marker = "Prior context:\n\n"
    marker_index = query.find(context_marker)
    if marker_index == -1:
        return latest_only

    suffix_marker = "\n\n" + latest
    suffix_index = query.rfind(suffix_marker)
    if suffix_index == -1:
        return latest_only

    suffix = query[suffix_index:]
    if len(suffix) >= max_chars:
        return latest_only

    context_body = query[marker_index + len(context_marker) : suffix_index]
    context_lines = [line for line in context_body.split("\n") if line]

    kept = []
    for i in range(len(context_lines) - 1, -1, -1):
        kept.insert(0, context_lines[i])
        candidate = f"{context_marker}{chr(10).join(kept)}{suffix}"
        if len(candidate) > max_chars:
            kept.pop(0)
            break

    if kept:
        return f"{context_marker}{chr(10).join(kept)}{suffix}"
    return latest_only


# ---------------------------------------------------------------------------
# Turn slicing
# ---------------------------------------------------------------------------


def slice_last_turns_by_user_boundary(messages: list, turns: int) -> list:
    """Slice messages to the last N turns, where a turn starts at a user message."""
    if not isinstance(messages, list) or not messages or turns <= 0:
        return []

    user_turns_seen = 0
    start_index = -1

    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            user_turns_seen += 1
            if user_turns_seen >= turns:
                start_index = i
                break

    if start_index == -1:
        return list(messages)

    return messages[start_index:]


# ---------------------------------------------------------------------------
# Memory formatting (recall results → context string)
# ---------------------------------------------------------------------------


def format_memories(results: list) -> str:
    """Format recall results into human-readable text."""
    if not results:
        return ""
    lines = []
    for r in results:
        text = r.get("text", "")
        mem_type = r.get("type", "")
        mentioned_at = r.get("mentioned_at", "")
        type_str = f" [{mem_type}]" if mem_type else ""
        date_str = f" ({mentioned_at})" if mentioned_at else ""
        lines.append(f"- {text}{type_str}{date_str}")
    return "\n\n".join(lines)


def format_current_time() -> str:
    """Format the current time for recall context, in the EP day-cut zone (Asia/Shanghai)."""
    from . import ep_time

    return ep_time.now().strftime("%Y-%m-%d %H:%M") + " (" + ep_time.tz_name() + ")"


# ---------------------------------------------------------------------------
# Retention transcript formatting
# ---------------------------------------------------------------------------


def _truncate_assistant_text(text: str, max_chars: int | None) -> str:
    if not max_chars or max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "…[assistant output truncated; full log in work_ledger]"


def prepare_retention_transcript(
    messages: list,
    retain_roles: list = None,
    retain_full_window: bool = False,
    include_tool_calls: bool = False,
    max_assistant_chars: int | None = None,
) -> tuple:
    """Format messages into a retention transcript.

    When include_tool_calls is True, outputs JSON with full message structure
    including tool calls and their inputs (matching Claude Code's format).
    Otherwise outputs the legacy text format with [role: ...]...[role:end] markers.

    Args:
        messages: List of message dicts with 'role' and 'content'.
        retain_roles: Roles to include (default: ['user', 'assistant']).
        retain_full_window: If True, retain all messages. If False, retain
            only the last turn (last user msg + responses).
        include_tool_calls: If True, output JSON format with full tool call data.

    Returns:
        (transcript_text, message_count) or (None, 0) if nothing to retain.
    """
    if not messages:
        return None, 0
    with delivery_scope(messages):
        return _prepare_retention_transcript(messages, retain_roles, retain_full_window, include_tool_calls,
                                             max_assistant_chars)


def _prepare_retention_transcript(messages, retain_roles, retain_full_window, include_tool_calls, max_assistant_chars):
    if retain_full_window:
        target_messages = messages
    else:
        last_user_idx = -1
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                last_user_idx = i
                break
        if last_user_idx == -1:
            return None, 0
        target_messages = messages[last_user_idx:]

    allowed_roles = set(retain_roles or ["user", "assistant"])

    if include_tool_calls:
        return _prepare_json_transcript(target_messages, allowed_roles, max_assistant_chars=max_assistant_chars)
    return _prepare_text_transcript(target_messages, allowed_roles, max_assistant_chars=max_assistant_chars)


def _prepare_json_transcript(messages: list, allowed_roles: set, max_assistant_chars: int | None = None) -> tuple:
    """Format messages as JSON with full tool call data."""
    structured_messages = []
    for msg in messages:
        role = msg.get("role", "unknown")
        if role not in allowed_roles:
            continue

        content = msg.get("content", "")
        blocks = _strip_memory_tags_from_blocks(content, strip_ambient=(role == "user"))
        if not blocks:
            continue
        if role == "assistant" and max_assistant_chars:
            bounded = []
            remaining = max_assistant_chars
            for blk in blocks:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    t = str(blk.get("text") or "")
                    if remaining <= 0:
                        continue
                    bounded.append({**blk, "text": _truncate_assistant_text(t, remaining)})
                    remaining -= len(t)
                else:
                    bounded.append(blk)
            blocks = bounded

        row = {"role": role, "content": blocks}
        if isinstance(msg.get('source_record'), dict):
            row['source_record'] = msg['source_record']
        structured_messages.append(row)

    if not structured_messages:
        return None, 0

    transcript = json.dumps(structured_messages, indent=None, ensure_ascii=False)
    if len(transcript.strip()) < 10:
        return None, 0

    return transcript, len(structured_messages)


def _prepare_text_transcript(messages: list, allowed_roles: set, max_assistant_chars: int | None = None) -> tuple:
    """Format messages as legacy text with [role:]...[role:end] markers."""
    parts = []

    for msg in messages:
        role = msg.get("role", "unknown")
        if role not in allowed_roles:
            continue

        content = msg.get("content", "")
        if not isinstance(content, str):
            content = str(content)
        raw_content = content
        content = strip_memory_tags(content).strip()
        if role == "user":
            content = strip_ambient_context(content).strip()
            _guard_user_drop(raw_content, content)
        elif role == "assistant" and max_assistant_chars:
            content = _truncate_assistant_text(content, max_assistant_chars)

        if not content:
            continue

        source = msg.get('source_record')
        provenance = ('[source_record: ' + json.dumps(source, ensure_ascii=False) + ']\n') if isinstance(source, dict) else ''
        parts.append(f"{provenance}[role: {role}]\n{content}\n[{role}:end]")

    if not parts:
        return None, 0

    transcript = "\n\n".join(parts)
    if len(transcript.strip()) < 10:
        return None, 0

    return transcript, len(parts)


def _strip_memory_tags_from_blocks(content, strip_ambient: bool = False) -> list:
    """Strip memory tags from content, handling both string and list formats.

    Returns a list of content blocks with memory tags removed.
    """
    if isinstance(content, str):
        cleaned = strip_memory_tags(content).strip()
        if strip_ambient:
            cleaned = strip_ambient_context(cleaned).strip()
            _guard_user_drop(content, cleaned)
        return [{"type": "text", "text": cleaned}] if cleaned else []

    if not isinstance(content, list):
        return []

    blocks = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type", "")

        if block_type == "text":
            text = strip_memory_tags(block.get("text", "")).strip()
            if strip_ambient:
                text = strip_ambient_context(text).strip()
                _guard_user_drop(block.get("text", ""), text)
            if text:
                blocks.append({"type": "text", "text": text})
        elif block_type in ("tool_use", "tool_result"):
            # Pass through tool blocks as-is
            blocks.append(block)

    return blocks
