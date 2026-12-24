"""EP event ledger -> Codex-format rollouts, so the Scenario Summary worker reads every captured host.

Why: the summary pipeline reads only Codex rollout files. Codex and Claude write them natively or via
the desktop bridge, Antigravity via antigravity_rollout.py. WorkBuddy, Trae and Doubao are already
captured into ``ep_events.events`` by the event adapters (~/.evolving-profile/events/adapters/*.py), with
host wrappers stripped and subagents skipped, but were never summarised (2026-12-10: 0 summaries).
This module reads those normalised user/assistant messages and writes the rollout shape into
~/.evolving-profile/host-rollouts/<host>/ (EP's own dir). The pipeline itself is not changed.

Rules
* One capture source per host (a Trae Session is in the ledger up to three times: hook, transcript copy,
  document replay); duplicates would repeat every request.
* Rollout ids must be UUIDs; other ids are mapped with uuid5 and kept in session_meta as original_session_id.
* A Session still receiving events is left alone until quiet for SETTLE seconds, so a summary is never
  computed against a source that is about to change. Output is deterministic for an unchanged ledger.
* Read-only on the ledger. Kill switch: ~/.evolving-profile/host-rollouts/rollout.off
"""
import hashlib
import json
import os
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import host_block_strip as _strip, message_origin, tool_outcome

BASE = Path.home() / '.evolving-profile' / 'host-rollouts'
OFF = BASE / 'rollout.off'
SETTLE = 1200
MAX_TEXT = 400_000
# host -> the ledger source_kind that carries both the requests and the answers
HOSTS = {'workbuddy': 'native_file', 'trae': 'hook_live', 'doubao': 'native_file'}
# WorkBuddy team mode delivers the lead's assignment and each teammate's report as a "user" message.
# A Session opened by one is a teammate run (skipped, like Antigravity subagents); inside the lead's
# Session the reports are not the user's requests and are left out.
TEAMMATE = '<teammate-message'
# Another agent operated the app and typed this request (ledger flag tool.entered_by). The answers are worth a
# summary, but it must not read the request as the person's own words.
TYPED_BY_AGENT = '[由另一个智能体操作电脑代为输入，不是用户本人的话]\n'
NAMESPACE = uuid.UUID('6f1c5a2e-2b0f-4d8e-9f51-6c0a4d3e9b77')


def rollout_id(host, session_id):
    try:
        return str(uuid.UUID(str(session_id)))
    except ValueError:
        return str(uuid.uuid5(NAMESPACE, f'{host}:{session_id}'))


def _iso(value):
    if isinstance(value, datetime):
        value = value.astimezone(timezone.utc)
    else:
        value = datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc)
    return value.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


def _clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + '\n[truncated by ledger_rollout]'


def build_rows(host, session_id, cwd, messages):
    """messages: [(role, text, iso_ts)] starting with a user message."""
    rid = rollout_id(host, session_id)
    first = messages[0][2]
    rows = [{'timestamp': first, 'type': 'session_meta',
             'payload': {'id': rid, 'timestamp': first, 'cwd': cwd, 'originator': host, 'source': host,
                         'original_session_id': str(session_id), 'cli_version': 'ep-ledger-bridge-1'}}]
    turns = []
    for role, text, ts in messages:
        if role == 'user':
            turns.append({'user': (text, ts), 'assistant': []})
        elif turns:
            turns[-1]['assistant'].append((text, ts))
    for number, turn in enumerate(turns, 1):
        text, ts = turn['user']
        turn_id = str(uuid.uuid5(uuid.UUID(rid), f'turn-{number}'))
        rows.append({'timestamp': ts, 'type': 'turn_context', 'payload': {'turn_id': turn_id, 'cwd': cwd}})
        rows.append({'timestamp': ts, 'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': _clip(text)}]}})
        rows.append({'timestamp': ts, 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': _clip(text)}})
        last = len(turn['assistant']) - 1
        for index, (answer, ats) in enumerate(turn['assistant']):
            rows.append({'timestamp': ats, 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'assistant', 'phase': 'final_answer' if index == last else 'commentary',
                'content': [{'type': 'output_text', 'text': _clip(answer)}]}})
    return rid, rows, len(turns)


def _target(root, rid, first_ts):
    existing = list(root.rglob(f'rollout-*-{rid}.jsonl'))
    if len(existing) > 1:
        raise RuntimeError('ambiguous_existing_rollout')
    if existing:
        return existing[0]
    moment = datetime.strptime(first_ts[:19], '%Y-%m-%dT%H:%M:%S')
    return root / f'{moment:%Y}' / f'{moment:%m}' / f'{moment:%d}' / f'rollout-{moment:%Y-%m-%dT%H-%M-%S}-{rid}.jsonl'


def with_deliveries(events):
    """A turn that only handed over files has an answer: the list of files, in place of its last delivery call."""
    out, turn = [], []

    def close():
        handed = [e for e in turn if e['role'] == 'assistant' and (e.get('tool') or {}).get('files')]
        text = None if any(e['role'] == 'assistant' and (e.get('body') or '').strip() for e in turn) \
            else tool_outcome.delivery_text([e['tool'] for e in handed])
        out.extend({**e, 'body': text} if text and e is handed[-1] else e for e in turn)
        turn.clear()

    for e in events:
        if e['role'] == 'user':
            close()
        turn.append(e)
    close()
    return out


def write_session(host, session_id, events, *, root, now=None, settle=SETTLE):
    """events: dict rows (role, body, occurred_at, ingested_at, project_path, tool) in ledger order. Never raises."""
    try:
        now = time.time() if now is None else now
        latest = max(max(_ts(e['occurred_at']), _ts(e.get('ingested_at') or e['occurred_at'])) for e in events)
        if now - latest < settle:
            return {'rollout': 'settling'}
        events = with_deliveries(events)
        messages = [(e['role'], e['body'].strip(), _iso(e['occurred_at'])) for e in events
                    if e['role'] in ('user', 'assistant') and isinstance(e.get('body'), str) and e['body'].strip()]
        # Events stored before the adapters stripped EP blocks may still carry one at the start of a user text.
        messages = [(r, _strip.strip_host_blocks(t, delivered=None).strip() if r == 'user' else t, ts) for r, t, ts in messages]
        by_agent = {e['body'].strip() for e in events if e['role'] == 'user' and message_origin.entered_by_agent(e.get('tool'))}
        messages = [(r, TYPED_BY_AGENT + t if r == 'user' and t in by_agent else t, ts) for r, t, ts in messages if t]
        first_user = next((text for role, text, _ in messages if role == 'user'), '')
        if first_user.startswith(TEAMMATE):
            return {'rollout': 'skipped_subagent'}
        messages = [m for m in messages if not (m[0] == 'user' and m[1].startswith(TEAMMATE))]
        while messages and messages[0][0] != 'user':
            messages.pop(0)
        if not messages:
            return {'rollout': 'skipped_no_user_input'}
        if not any(role == 'assistant' for role, _, _ in messages):
            return {'rollout': 'skipped_no_answer'}
        paths = Counter(e['project_path'] for e in events if e.get('project_path'))
        cwd = paths.most_common(1)[0][0] if paths else ''
        rid, rows, turns = build_rows(host, session_id, cwd, messages)
        data = ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in rows).encode('utf-8')
        path = _target(Path(root), rid, rows[0]['timestamp'])
        if path.exists() and path.read_bytes() == data:
            return {'rollout': 'unchanged', 'turns': turns}
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')      # never matches rollout-*.jsonl, so never discovered half-written
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return {'rollout': 'written', 'turns': turns, 'sha256': hashlib.sha256(data).hexdigest()}
    except Exception as error:
        return {'rollout': f'error:{type(error).__name__}:{str(error)[:80]}'}


def _ts(value):
    if isinstance(value, datetime):
        return value.timestamp()
    return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()


def load_sessions(conn, host, source_kind):
    """{session_id: [event dict]} in ledger order (time, then capture sequence)."""
    cur = conn.cursor()
    cur.execute("""SELECT session_id, role, body, occurred_at, ingested_at, project_path, tool
                   FROM ep_events.events
                   WHERE host=%s AND source_kind=%s AND (event_type IN ('user_message','assistant_message')
                                                                OR (event_type = 'tool_call' AND tool ? 'files'))
                     AND NOT is_sidechain AND (NOT coalesce(is_automated, false) OR tool->>'entered_by' = 'another_agent')
                   ORDER BY session_id, occurred_at, seq""", (host, source_kind))
    sessions = {}
    for sid, role, body, occurred, ingested, project, tool in cur.fetchall():
        sessions.setdefault(sid, []).append({'role': role, 'body': body, 'occurred_at': occurred,
                                             'ingested_at': ingested, 'project_path': project, 'tool': tool})
    return sessions


def sync(conn, *, base=BASE, hosts=None, now=None, settle=SETTLE):
    if OFF.exists():
        return {'disabled_by_switch': 1}
    counts = {}
    for host in hosts or HOSTS:
        for sid, events in load_sessions(conn, host, HOSTS[host]).items():
            status = write_session(host, sid, events, root=Path(base) / host, now=now, settle=settle)['rollout']
            key = f"{host}:{status.split(':', 1)[0]}"
            counts[key] = counts.get(key, 0) + 1
    return counts
