"""Antigravity native transcript -> Codex-format rollout, so the Scenario Summary pipeline reads Antigravity chats.

Why: the summary pipeline only understands Codex rollout files (rollout-*-<uuid>.jsonl, first line
`session_meta`, `response_item` messages). Antigravity keeps a plain transcript per conversation at
~/.gemini/antigravity/brain/<uuid>/.system_generated/logs/transcript.jsonl (long text cut to
"<truncated N bytes>"), with the same lines uncut in transcript_full.jsonl, which is read when present; it was never summarised
(2026-12-10: 158 transcripts, 0 summaries). The pipeline is not changed: this module writes that exact
shape into ~/.evolving-profile/antigravity/rollouts/ (EP's own dir; ~/.gemini is only read).

Message selection follows the Bank capture adapter (events/adapters/antigravity.py), so both see the
same conversation:
  * USER_INPUT          -> user, the text inside <USER_REQUEST> (host metadata around it dropped)
  * PLANNER_RESPONSE    -> assistant, its visible `content`; tool calls and `thinking` are dropped.
                           The last one of a turn is the answer ("final_answer"), earlier ones "commentary".
  * SYSTEM_MESSAGE, CHECKPOINT (compaction summary), GENERIC (tool output), ERROR_MESSAGE -> dropped
  * a transcript without any user input is a subagent run and is skipped.

A transcript still being written is left alone until it has been quiet for SETTLE seconds: rewriting a
rollout under the summariser invalidates its job (EP logged >1500 'source revision changed' events for
active sessions). Output is deterministic, so an unchanged transcript yields identical bytes.
Kill switch: ~/.evolving-profile/antigravity/rollout.off
"""
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import host_block_strip as _strip

BRAIN = Path.home() / '.gemini' / 'antigravity' / 'brain'
BASE = Path.home() / '.evolving-profile' / 'antigravity'
ROOT = BASE / 'rollouts'
OFF = BASE / 'rollout.off'
SETTLE = 1200
MAX_TEXT = 400_000
TRANSCRIPT = Path('.system_generated') / 'logs' / 'transcript.jsonl'
TRANSCRIPT_FULL = TRANSCRIPT.with_name('transcript_full.jsonl')
_USER_REQUEST = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
_SKIP_DIRS = ('/.gemini/', '/.evolving-profile/', '/.cache/', '/tmp/', '/var/', '/.codex/', '/.claude/',
              '/.workbuddy/', '/.trae', '/.npm/', '/node_modules/', '/Library/', '/Applications/', '/opt/',
              '/Downloads', '/Desktop/截屏', '/.Trash/')


def _iso(value):
    try:
        return (datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc)
                .strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z')
    except (TypeError, ValueError):
        return None


def _clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + '\n[truncated by antigravity_rollout]'


def _user_text(content):
    match = _USER_REQUEST.search(content)
    return (match.group(1) if match else content).strip()


def _tool_args(call):
    args = call.get('args', call.get('arguments'))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    if not isinstance(args, dict):
        return {}
    out = {}
    for key, value in args.items():
        if isinstance(value, str) and value[:1] in ('"', '{', '['):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        out[key] = value
    return out


def _project_path(entries):
    """The directory the conversation worked in, by the paths its tool calls touched (same rule as Bank capture)."""
    from collections import Counter
    counts, home = Counter(), str(Path.home())
    for entry in entries:
        if entry.get('type') != 'PLANNER_RESPONSE':
            continue
        for call in entry.get('tool_calls') or []:
            if not isinstance(call, dict):
                continue
            args = _tool_args(call)
            for key in ('Path', 'TargetFile', 'DirectoryPath', 'Cwd', 'SearchPath'):
                value = args.get(key)
                if not isinstance(value, str) or not value.startswith('/') or any(m in value for m in _SKIP_DIRS):
                    continue
                path = os.path.dirname(value) if os.path.splitext(value)[1] else value
                if path.startswith(home + '/'):
                    rel = path[len(home) + 1:].split('/')
                    if len(rel) >= 2 and rel[0] in ('Projects', 'Documents', 'Code', 'Workspace', 'Repos', 'dev', 'src'):
                        if len(rel) >= 4 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', rel[2]):
                            path = os.path.join(home, *rel[:4])
                        else:
                            path = os.path.join(home, *rel[:2])
                counts[path] += 1
    return counts.most_common(1)[0][0] if counts else ''


def read_messages(transcript):
    """Return ([(role, text, iso_ts)], entries) in transcript order."""
    entries, messages = [], []
    for raw in Path(transcript).read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        entries.append(entry)
        ts = _iso(entry.get('created_at'))
        content = entry.get('content')
        if not ts or not isinstance(content, str):
            continue
        if entry.get('type') == 'USER_INPUT':
            if entry.get('source') not in (None, 'USER_EXPLICIT'):
                continue            # the user role is not always the user: only explicit input is a request
            text = _strip.strip_host_blocks(_user_text(content), delivered=None).strip()   # EP blocks that rode along
            if text:
                messages.append(('user', text, ts))
        elif entry.get('type') == 'PLANNER_RESPONSE' and content.strip():
            messages.append(('assistant', content.strip(), ts))
    return messages, entries


def build_rows(session_id, cwd, messages):
    first = messages[0][2]
    rows = [{'timestamp': first, 'type': 'session_meta',
             'payload': {'id': session_id, 'timestamp': first, 'cwd': cwd, 'originator': 'antigravity',
                         'source': 'antigravity', 'cli_version': 'antigravity-bridge-1'}}]
    turns = []
    for role, text, ts in messages:
        if role == 'user':
            turns.append({'user': (text, ts), 'assistant': []})
        elif turns:
            turns[-1]['assistant'].append((text, ts))
    for number, turn in enumerate(turns, 1):
        text, ts = turn['user']
        turn_id = str(uuid.uuid5(uuid.UUID(session_id), f'turn-{number}'))
        rows.append({'timestamp': ts, 'type': 'turn_context', 'payload': {'turn_id': turn_id, 'cwd': cwd}})
        rows.append({'timestamp': ts, 'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': _clip(text)}]}})
        rows.append({'timestamp': ts, 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': _clip(text)}})
        last = len(turn['assistant']) - 1
        for index, (answer, ats) in enumerate(turn['assistant']):
            rows.append({'timestamp': ats, 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'assistant', 'phase': 'final_answer' if index == last else 'commentary',
                'content': [{'type': 'output_text', 'text': _clip(answer)}]}})
    return rows, len(turns)


def _target(root, session_id, first_ts):
    existing = list(root.rglob(f'rollout-*-{session_id}.jsonl'))
    if len(existing) > 1:
        raise RuntimeError('ambiguous_existing_rollout')
    if existing:
        return existing[0]
    moment = datetime.strptime(first_ts[:19], '%Y-%m-%dT%H:%M:%S')
    return root / f'{moment:%Y}' / f'{moment:%m}' / f'{moment:%d}' / f'rollout-{moment:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl'


def write_rollout(transcript, *, root=ROOT, now=None, settle=SETTLE):
    """Idempotent. Returns a small status dict; never raises."""
    try:
        transcript = Path(transcript)
        session_id = str(uuid.UUID(transcript.parents[2].name))
    except (ValueError, IndexError):
        return {'rollout': 'skipped_non_uuid_session'}
    try:
        now = time.time() if now is None else now
        if now - transcript.stat().st_mtime < settle:
            return {'rollout': 'settling', 'session_id': session_id}
        messages, entries = read_messages(transcript)
        while messages and messages[0][0] != 'user':
            messages.pop(0)
        if not any(role == 'user' for role, _, _ in messages):
            return {'rollout': 'skipped_no_user_input', 'session_id': session_id}
        if not any(role == 'assistant' for role, _, _ in messages):
            return {'rollout': 'skipped_no_answer', 'session_id': session_id}
        rows, turns = build_rows(session_id, _project_path(entries), messages)
        data = ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in rows).encode('utf-8')
        root = Path(root)
        path = _target(root, session_id, rows[0]['timestamp'])
        if path.exists() and path.read_bytes() == data:
            return {'rollout': 'unchanged', 'session_id': session_id, 'turns': turns}
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')      # does not match rollout-*.jsonl, never discovered half-written
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return {'rollout': 'written', 'session_id': session_id, 'turns': turns, 'bytes': len(data),
                'sha256': hashlib.sha256(data).hexdigest()}
    except Exception as error:  # one bad transcript must not stop the others
        return {'rollout': f'error:{type(error).__name__}:{str(error)[:80]}'}


def find_transcripts(brain):
    """One file per conversation: the uncut transcript when it has content, else the ordinary one."""
    chosen = {}
    for name in (TRANSCRIPT, TRANSCRIPT_FULL):
        for path in Path(brain).glob('*/' + str(name)):
            try:
                if name is TRANSCRIPT or path.stat().st_size > 0:
                    chosen[path.parent] = path
            except OSError:
                continue
    return [chosen[key] for key in sorted(chosen)]


def sync(brain=BRAIN, root=ROOT, *, now=None, settle=SETTLE):
    """Convert every settled Antigravity transcript. Returns counts by outcome."""
    if OFF.exists():
        return {'disabled_by_switch': 1}
    counts = {}
    for transcript in find_transcripts(brain):
        status = write_rollout(transcript, root=root, now=now, settle=settle)['rollout']
        key = status.split(':', 1)[0]
        counts[key] = counts.get(key, 0) + 1
    return counts
