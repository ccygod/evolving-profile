"""WorkBuddy / CodeBuddy native transcript translator (~/.workbuddy/projects/*/*.jsonl)."""
from datetime import datetime, timezone
import json
import os
import re

from adapters import codex
from adapters._common import count, load_line, new_stats
from envelope import tool_target


def _load_block_strip():
    """Load host-adapter/lib/host_block_strip.py by path (events/ is installed apart from host-adapter/).

    One recognition of EP injection blocks for Claude desktop, Codex and WorkBuddy. If the file is not
    installed (or is an older copy without the delivery-record rule) the adapter strips nothing and counts a
    warning, same as the desktop converter (never raises, no second copy of the patterns).
    """
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        os.path.join(here, "..", "..", "host-adapter", "lib", "host_block_strip.py"),      # source tree
        os.path.join(here, "..", "..", "runtime", "host-adapter", "lib", "host_block_strip.py"),  # installed state root
        os.path.expanduser("~/.evolving-profile/runtime/host-adapter/lib/host_block_strip.py"),
    )
    for path in candidates:
        if os.path.isfile(path):
            try:
                spec = importlib.util.spec_from_file_location("ep_host_block_strip", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if hasattr(module, "Delivered"):
                    return module
            except Exception:  # noqa: BLE001
                continue
    return None


_BLOCK_STRIP = _load_block_strip()

_IGNORED_TYPES = frozenset({
    "session-meta",
    "ai-title",
    "file-history-snapshot",
    "reasoning",
    "credit-usage",
    "summary",
    "checkpoint",
    # terminal snapshots and usage counters of the host, no conversation text
    "acp-terminal-state",
    "context-usage",
    "model-usage",
})


# Host text that WorkBuddy sends in the user role but the person never typed:
# context-compaction recaps (they replay earlier tool calls and assistant replies)
# and background-task notifications. Dropped like Codex compaction records.
_HOST_INJECTED_RE = re.compile(r"^\s*<(cb_summary|conversation_history_summary|task-notification)\b", re.I)
_USER_QUERY_TAG_RE = re.compile(r"</?user_query>", re.I)


# A test runner drives WorkBuddy with one fixed sentence per run: read the folder, do what its 任务.txt says.
# Nobody typed it, and the answer is test output. Deliberately narrow: ordinary requests that name a folder
# or a file must never match.
_RUNNER_PROMPT_RE = re.compile(r"^请读取文件夹\s*[^\n]{1,400}里的\s*[\"“]?任务\.txt[\"”]?\s*[，,]\s*(?:严格)?按里面的要求")


def is_runner_prompt(text):
    """True for the fixed instruction an automated test run sends; its whole turn is flagged ``is_automated``."""
    return bool(_RUNNER_PROMPT_RE.match((text or "").strip()))


def classify_user_text(text):
    """Return (kind, text): kind is "user" or the injected host kind to ignore."""
    m = _HOST_INJECTED_RE.match(text)
    if m:
        return m.group(1).lower(), ""
    return "user", _USER_QUERY_TAG_RE.sub("", text).strip()


def _ms_to_iso(ts):
    if isinstance(ts, (int, float)):
        secs = ts / 1000.0 if ts > 1e11 else float(ts)
        return datetime.fromtimestamp(secs, tz=timezone.utc).isoformat()
    if isinstance(ts, str) and ts.strip():
        return ts.strip()
    return None


def _raw_text(content):
    parts = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type")
                if itype in ("input_text", "output_text", "text"):
                    txt = item.get("text")
                    if isinstance(txt, str):
                        parts.append(txt)
    return "\n".join(parts)


def _extract_text(content, strip_reminders=False, delivered=None, strip_stats=None):
    """strip_reminders=True：剥 EP 注入块与 system-reminder。开头的块总是剥；中段、结尾的块只剥能对上
    delivered（本会话送达记录）的，其余当作用户粘贴的样例保留（见 lib/host_block_strip.py）。"""
    joined = _raw_text(content)
    if strip_reminders and _BLOCK_STRIP is not None and any(
            m in joined for m in ("<system-reminder", "<relevant_memories", "<ep_", "<evolving_profile")):
        joined = _BLOCK_STRIP.strip_host_blocks(joined, delivered=delivered, stats=strip_stats)
    return joined.strip()


def _build_delivered(all_lines):
    """本会话送达记录：同一转录里所有用户消息开头位置的注入块（注入总在最前面）。"""
    if _BLOCK_STRIP is None:
        return None
    delivered = _BLOCK_STRIP.Delivered()
    for _lineno, raw in all_lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("type") == "message" and d.get("role") == "user":
            delivered.observe_leading(_raw_text(d.get("content")))
    return delivered


def _user_text_survives_strip(content, delivered=None):
    """Independent recomputation (other removal order): True if user text remains after only the known blocks go."""
    if _BLOCK_STRIP is None:
        return False
    raw = _raw_text(content)
    residue = _USER_QUERY_TAG_RE.sub("", _BLOCK_STRIP.strip_host_blocks(raw, delivered=delivered)).strip()
    return bool(residue) and not _HOST_INJECTED_RE.match(residue)


def _session_id_from_path(path):
    return os.path.splitext(os.path.basename(path))[0]


def _has_real_user_message(lines):
    """Return True if the transcript has at least one non-empty user message."""
    for _lineno, raw in lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("type") == "message" and d.get("role") == "user":
            kind, text = classify_user_text(_extract_text(d.get("content"), strip_reminders=True))
            if kind == "user" and text:
                return True
    return False


def parse(path, stats=None):
    stats = new_stats(stats)
    session_id = _session_id_from_path(path)
    # <session>/subagents/agent-*.jsonl: the "user" there is the parent agent, so the run is a sidechain
    sidechain = os.path.basename(os.path.dirname(path)) == "subagents"
    seq = 0
    automated = False  # set by a runner prompt, cleared by the next message a person typed
    project_path = None
    with open(path, "rb") as fh:
        data = fh.read()
    all_lines = list(codex._split(data))
    delivered = _build_delivered(all_lines)
    if _BLOCK_STRIP is None:
        count(stats["ignored"], "workbuddy/WARN_strip_unavailable")
    if not _has_real_user_message(all_lines):
        count(stats["ignored"], "workbuddy/no_user_message")
        return

    # First pass: capture sessionId / cwd metadata if present
    for _lineno, raw in all_lines:
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(d, dict):
            continue
        if not project_path and isinstance(d.get("cwd"), str) and d["cwd"].strip():
            project_path = d["cwd"].strip()
        if isinstance(d.get("sessionId"), str) and d["sessionId"].strip():
            session_id = d["sessionId"].strip()
        if project_path and session_id:
            break

    for lineno, line in all_lines:
        d = load_line(line, path, lineno, stats)
        if d is None:
            continue
        if not isinstance(d, dict):
            count(stats["unmapped"], "workbuddy/non_object")
            continue

        stype = d.get("type")
        role = d.get("role")
        ts = _ms_to_iso(d.get("timestamp"))
        row_id = d.get("id") or str(lineno)
        if isinstance(d.get("cwd"), str) and d["cwd"].strip():
            project_path = d["cwd"].strip()

        def make(event_type, ev_role, body=None, tool=None, suffix=""):
            nonlocal seq
            seq += 1
            return {
                "host": "workbuddy",
                "source_kind": "native_file",
                "time_quality": "native",
                "session_id": session_id,
                "seq": seq,
                "turn_key": None,
                "event_type": event_type,
                "role": ev_role,
                "occurred_at": ts,
                "project_path": project_path,
                "body": body or None,
                "tool": tool,
                "is_sidechain": sidechain,
                "is_automated": automated,
                "source_uri": path,
                "source_locator": str(lineno),
                "native_key": "%s:%s%s" % (row_id, lineno, suffix),
            }

        if stype == "message" and role == "user":
            part = {}
            kind, text = classify_user_text(_extract_text(d.get("content"), strip_reminders=True, delivered=delivered, strip_stats=part))
            for key, value in part.items():
                if value:   # 条数与字符数写进统计，不含正文
                    count(stats["ignored"], "workbuddy/host_blocks/%s" % key, value)
            if kind != "user":
                count(stats["ignored"], "workbuddy/host_injected/%s" % kind)
            elif text:
                automated = is_runner_prompt(text)
                if automated:
                    count(stats["ignored"], "workbuddy/runner_prompt")
                yield make("user_message", "user", text)
            else:
                count(stats["ignored"], "workbuddy/empty_user_message")
                if _user_text_survives_strip(d.get("content"), delivered):
                    # invariant: nothing but EP / reminder blocks may be removed; never silent
                    count(stats["ignored"], "workbuddy/WARN_user_message_dropped_with_residue")
        elif stype == "message" and role == "assistant":
            text = _extract_text(d.get("content"), strip_reminders=False)
            if text:
                yield make("assistant_message", "assistant", text)
            else:
                count(stats["ignored"], "workbuddy/empty_assistant_message")
        elif stype == "function_call":
            name = d.get("name")
            args = d.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (ValueError, TypeError):
                    pass
            yield make(
                "tool_call",
                "assistant",
                tool={
                    "name": name,
                    "call_id": d.get("callId") or d.get("id"),
                    "target": tool_target(name, args),
                },
                suffix=":call",
            )
        elif stype == "function_call_result":
            out = d.get("output")
            out_len = len(out) if isinstance(out, str) else len(json.dumps(out, ensure_ascii=False)) if out is not None else 0
            yield make(
                "tool_result",
                "tool",
                tool={
                    "output_chars": out_len,
                    "ok": d.get("status") != "error",
                },
                suffix=":result",
            )
        elif stype in _IGNORED_TYPES or (stype == "message" and role == "system"):
            count(stats["ignored"], "workbuddy/%s" % (stype or "unknown"))
        else:
            count(stats["unmapped"], "workbuddy/%s/%s" % (stype, role))
