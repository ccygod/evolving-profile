#!/usr/bin/env python3
"""Claude Desktop transcript -> Codex-format rollout, so EP's Scenario Summary pipeline can read desktop chats.  v2 (settle period)

Why: the context/scenario pipeline only understands Codex rollout files (rollout-*-<uuid>.jsonl, first line
`session_meta`, `response_item` messages). It is not changed here; this module emits that exact shape into
~/.evolving-profile/claude-code/rollouts/ (EP's own dir; ~/.codex is never written).

Contract honoured (verified against lib/scenario_source_codec.decode_record):
  * line 0 = session_meta with payload.id == uuid in the filename
  * a `turn_context` row (payload.turn_id: str) opens every turn
  * user text   -> response_item/message role=user      content=[{type:input_text}]  (+ event_msg/user_message like Codex)
  * assistant   -> response_item/message role=assistant content=[{type:output_text}]
        last assistant text of a turn -> phase "final_answer" (visible); earlier ones -> "commentary" (not visible)
  * tool calls/results, thinking, system reminders, sidechains are dropped (same filter as hook_bridge_desktop)

Settle period (v2): a rollout that already exists is rewritten at most once per SETTLE seconds. Rewriting while the
background summariser is working invalidates its job (EP logged >1500 'source revision changed' events for active Codex
sessions). Skipped updates leave a marker in rollouts-pending/ (outside the discovered root); flush_pending() writes them
once the file has been quiet for SETTLE seconds. Nothing is lost: the Claude transcript stays on disk.
Kill switch: create ~/.evolving-profile/claude-code/desktop-rollout.off  (no file is written while it exists).
Never raises into the hook; returns a small status dict for the diagnostic log.
"""
import hashlib, json, os, re, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from quiet import note as _note_quiet
except ImportError:  # an installation from before quiet.py
    def _note_quiet(*_args, **_kwargs):
        return None

import transcript_cache  # noqa: E402

BASE = Path.home() / '.evolving-profile' / 'claude-code'
ROOT = BASE / 'rollouts'
PENDING = BASE / 'rollouts-pending'      # outside ROOT: the pipeline never sees markers
CACHE = BASE / 'transcript-cache'       # derived; may be deleted at any time
OFF = BASE / 'desktop-rollout.off'
SETTLE = 1200                            # seconds an existing rollout must stay quiet before it is rewritten
RETRY_FAILED = 600                        # seconds before a marker whose write failed is tried again
MAX_TEXT = 400_000          # chars per message; well under the 8 MiB line ceiling
# 助手条目以这些开头的是宿主记录，不是回复。用户条目由 host-adapter/lib/message_origin.py 判断来源。
SKIP_PREFIX = ('<system-reminder>', '<command-', '<local-command', '<ep_', '<evolving_profile',
               '<scheduled-task', '[SCHEDULED TASK - AUTOMATED FIRING')
AUTOMATED_PREFIX = ('<scheduled-task', '[SCHEDULED TASK - AUTOMATED FIRING')
# The Bank capture counts messages: its cursor is a position in this list. These were in it before anything told them
# from the person's words, so taking them out would move the cursor of a session captured earlier past a new message.
KEPT_IN_RECORDS = ('resume_notice', 'interrupted_notice')
HOST_EVENT_PREFIX = ('<side-sessions-event', '<ci-monitor-event', '<task-notification>')
COMPACT_SUMMARY_PREFIX = 'This session is being continued from a previous conversation'
# 不变式自检的事件名（写进桥接日志，可检索）。
DROP_WARNING_EVENT = 'desktop_user_message_dropped'
UNCLOSED_KEPT_EVENT = 'desktop_unclosed_block_kept'
STRIP_STATS_EVENT = 'desktop_host_blocks_stripped'
COMPACT_PREFIX_KEPT_EVENT = 'desktop_compact_prefix_without_flag_kept'


def _load_origin():
    """按路径加载 host-adapter/lib/message_origin.py：这条消息是谁说的，三条链路共用一处判断。

    本文件装在状态目录的 claude-code/，host-adapter 在 runtime/host-adapter 下；源码树里两者相邻。
    拿不到返回 None：read_records 会报错，桥接退回它自己的降级解析并写日志，不在这里另留一份规则。
    """
    import importlib.util
    here = Path(__file__).resolve().parent
    candidates = (here.parent / 'host-adapter' / 'lib' / 'message_origin.py',                 # 源码树
                  here.parent / 'runtime' / 'host-adapter' / 'lib' / 'message_origin.py',     # 状态目录
                  Path.home() / '.evolving-profile' / 'runtime' / 'host-adapter' / 'lib' / 'message_origin.py')
    for path in candidates:
        if path.is_file():
            try:
                spec = importlib.util.spec_from_file_location('ep_message_origin', path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
            except Exception as quiet_exc:
                _note_quiet("desktop_rollout._load_origin", quiet_exc)
    return None


_ORIGIN = _load_origin()
_SHARED_STRIP = _ORIGIN.strip if _ORIGIN is not None else None


def _strip_leading_host_blocks(t):
    """只剥开头的块。共享模块不可用时不剥（仅去首尾空白）。"""
    if _SHARED_STRIP is not None:
        try:
            leading = _SHARED_STRIP._patterns(True, ())[0]
            return _SHARED_STRIP._strip_leading(str(t or ''), leading).strip()
        except Exception as quiet_exc:
            _note_quiet("desktop_rollout._strip_leading_host_blocks", quiet_exc)
    return str(t or '').strip()


def _strip_host_blocks_anywhere(t, delivered=None, stats=None):
    """先剥开头的块，再剥行首锚定的中间/结尾块（只剥能对上 delivered 的）；只用共享模块，不可用时原样返回。"""
    if _SHARED_STRIP is not None:
        try:
            return _SHARED_STRIP.strip_host_blocks(t, delivered=delivered, stats=stats)
        except Exception as quiet_exc:
            _note_quiet("desktop_rollout._strip_host_blocks_anywhere", quiet_exc)
    return str(t or '').strip()


def _build_delivered(entries):
    """本会话的送达记录：同一份转录里所有用户条目开头位置的注入块（注入总在最前面）的 check_id 与整块哈希。"""
    if _SHARED_STRIP is None or not hasattr(_SHARED_STRIP, 'Delivered'):
        return None
    delivered = _SHARED_STRIP.Delivered()
    for e in entries:
        try:
            msg = e.get('message') if isinstance(e.get('message'), dict) else None
            if e.get('type') == 'attachment' and isinstance(e.get('attachment'), dict):
                text = _text(e['attachment'].get('prompt'))
            elif e.get('type') == 'user' and ((e.get('role') or (msg or {}).get('role')) in (None, 'user')):
                text = _text((msg or {}).get('content') if msg is not None else e.get('content'))
            else:
                continue
            if text:
                delivered.observe_leading(text)
        except Exception as quiet_exc:
            _note_quiet("desktop_rollout._build_delivered", quiet_exc)
            continue
    return delivered


def _text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [_text(x) for x in value]
        return '\n'.join(p for p in parts if p).strip()
    if isinstance(value, dict):
        if value.get('type') in ('tool_use', 'tool_result', 'thinking', 'redacted_thinking', 'image'):
            return ''
        if 'text' in value:
            return str(value.get('text') or '').strip()
        if 'content' in value:
            return _text(value['content'])
    return ''


def _is_tool_result_replay(entry, msg):
    """An api-request-blob that carries a tool_result is the API replay of a tool exchange.

    Text beside the tool_result there is host-injected ("Tool loaded.", reminders); any
    human words in it are also recorded as their own user entry, so nothing is lost.
    """
    content = (msg or {}).get('content')
    return (entry.get('type') == 'api-request-blob' and isinstance(content, list)
            and any(isinstance(block, dict) and block.get('type') == 'tool_result' for block in content))


def _iso(ts, fallback):
    try:
        if isinstance(ts, (int, float)):
            return datetime.fromtimestamp(ts / (1000 if ts > 1e12 else 1), tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
        if isinstance(ts, str) and ts:
            return datetime.fromisoformat(ts.replace('Z', '+00:00')).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return fallback


def _clip(t):
    return t if len(t) <= MAX_TEXT else t[:MAX_TEXT] + '\n[truncated by desktop_rollout]'


def _is_compact_boundary(e):
    return (e.get('type') == 'system' and e.get('subtype') == 'compact_boundary') or isinstance(e.get('compactMetadata'), dict)


def _merge_stats(total, part):
    for k, v in part.items():
        total[k] = total.get(k, 0) + v


_DROPPED_BLOCKS = ('tool_use', 'tool_result', 'thinking', 'redacted_thinking', 'image')
_ENTRY_KEYS = ('type', 'subtype', 'role', 'isSidechain', 'isMeta', 'isCompactSummary', 'timestamp', 'uuid', 'sessionId', 'origin')


def _slim_content(value):
    """Drop the blocks _text() ignores, at the top level of a content list."""
    if isinstance(value, list):
        return [b for b in value if not (isinstance(b, dict) and b.get('type') in _DROPPED_BLOCKS)]
    return value


def _slim(e):
    """The part of a transcript entry read_records and _build_delivered look at; None when they skip it."""
    if not isinstance(e, dict):
        return None
    boundary = _is_compact_boundary(e)
    kind = e.get('type')
    msg = e.get('message') if isinstance(e.get('message'), dict) else None
    if not boundary:
        if kind == 'api-request-blob':
            return None
        if kind == 'attachment':
            if not isinstance(e.get('attachment'), dict):
                return None
        elif kind != 'user' and (e.get('role') or (msg or {}).get('role') or kind) not in ('user', 'assistant'):
            return None
    out = {k: e[k] for k in _ENTRY_KEYS if k in e}
    if isinstance(e.get('compactMetadata'), dict):
        out['compactMetadata'] = {}
    if isinstance(e.get('attachment'), dict):
        out['attachment'] = {k: e['attachment'][k] for k in ('type', 'prompt', 'origin', 'isMeta', 'source_uuid') if k in e['attachment']}
    if msg is not None:
        out['message'] = {'role': msg.get('role'), 'content': _slim_content(msg.get('content'))}
    if 'content' in e:
        out['content'] = _slim_content(e['content'])
    return out


def _slim_version():
    """Changes with the code that decides what is kept of an entry."""
    parts = [f.__code__.co_code + repr([c for c in f.__code__.co_consts if not hasattr(c, 'co_code')]).encode()
             for f in (_slim, _slim_content, _is_compact_boundary)]
    parts.append(repr((sorted(_ENTRY_KEYS), sorted(_DROPPED_BLOCKS))).encode())
    return hashlib.sha256(b'|'.join(parts)).hexdigest()[:16]


def read_records(transcript_path):
    """read_messages with everything known about each message, not only (role, text, iso_ts)."""
    return read_messages(transcript_path, records=True)


def read_messages(transcript_path, records=False):
    """[(role, text, iso_ts)] in order from a Claude Code / Cowork JSONL transcript.

    With ``records`` each message is a dict: it has role, content, timestamp and message_id; ``inherited_from`` when a fork copied it from that
    session, ``origin`` when a kept user-role text is not the person's own (message_origin kinds). Who said a
    user-role text is decided in message_origin; here only what to do with the answer:
      person / test session   user
      agent                   assistant: a report, not a request (as in Bank capture). The assignment that opened
                              a session started by another one stays the turn's request, marked with its origin
      host                    left out; the sentences in KEPT_IN_RECORDS stay in records, marked with their origin
    """
    if _ORIGIN is None:
        raise RuntimeError('message_origin_unavailable')
    out = []
    warnings = []
    read_messages.warnings = warnings
    read_messages.compact_summaries_skipped = 0
    read_messages.automated_seen = False
    p = Path(transcript_path)
    now = _iso(p.stat().st_mtime, '1970-01-01T00:00:00.000Z')   # deterministic fallback: unchanged transcript -> identical rollout bytes
    # Only the fields read below are kept. A long session is 100-200 MB of mostly tool results and API replays that are
    # dropped anyway; holding all of it cost several hundred MB per hook.
    entries = transcript_cache.entries(p, _slim, _slim_version(), CACHE)
    delivered = _build_delivered(entries)
    totals, strip_messages = {}, 0
    boundary_pending = False
    for e in entries:
        if _is_compact_boundary(e):
            boundary_pending = True
            continue
        attachment = e.get('attachment') if isinstance(e.get('attachment'), dict) else {}
        msg = e.get('message') if isinstance(e.get('message'), dict) else None
        if e.get('isSidechain') or e.get('isMeta') or e.get('type') == 'api-request-blob':
            # An api-request-blob replays the conversation sent to the API before each call: every
            # message in it already has its own entry (or a queued_command attachment),
            # so reading it again duplicated earlier turns (2026-12-07: 2102 repeats).
            continue
        if e.get('type') == 'attachment':
            if attachment.get('type') != 'queued_command':
                continue
            # What the person typed while the assistant was working. Its only other copy sits in a
            # tool_result replay, which is never read, so this is where it lives.
            role, t, adjacent_to_boundary = 'user', _text(attachment.get('prompt')), False
        else:
            role = e.get('role') or (msg or {}).get('role') or e.get('type')
            if role not in ('user', 'assistant'):
                continue
            adjacent_to_boundary, boundary_pending = boundary_pending, False
            t = _text((msg or {}).get('content') if msg is not None else e.get('content'))
        if not t:
            continue
        if role == 'user' and e.get('isCompactSummary') is True:     # said by the flag alone; the text need not be read
            read_messages.compact_summaries_skipped += 1
            continue
        record = {'role': role, 'content': t, 'timestamp': _iso(e.get('timestamp'), now),
                  'message_id': _ORIGIN.claude_message_id(e)}
        inherited = _ORIGIN.claude_inherited_from(e, p.stem)
        if inherited:
            record['inherited_from'] = inherited
        if role == 'assistant':
            if not t.startswith(SKIP_PREFIX):
                out.append(record)
            continue
        part = {}
        origin = _ORIGIN.claude_user(e, t, own_session=p.stem, delivered=delivered, after_boundary=adjacent_to_boundary, stats=part)
        if any(part.values()):
            strip_messages += 1
            _merge_stats(totals, part)
        seen = {'uuid': str(e.get('uuid') or '')[:8], 'ts': str(e.get('timestamp') or ''), 'chars': len(origin.text)}
        if origin.reason == 'scheduled' or t.startswith(AUTOMATED_PREFIX):
            read_messages.automated_seen = True
        if origin.reason == 'compact_summary':
            read_messages.compact_summaries_skipped += 1
        elif origin.reason == 'unclosed_host_block':
            # 未闭合的注入块位于消息开头：块的边界不可知，整条保留（宁可多留一段注入文字，不丢用户原话），记告警。
            warnings.append({'event': UNCLOSED_KEPT_EVENT, **seen})
        elif origin.kind == _ORIGIN.HUMAN and origin.text.startswith(COMPACT_SUMMARY_PREFIX):
            # 没有标志位、也不紧邻压缩边界：可能是用户手动粘贴的，保留并告警
            warnings.append({'event': COMPACT_PREFIX_KEPT_EVENT, **seen})
        elif origin.reason == 'command_record' and part.get('leading_blocks'):
            warnings.append({'event': DROP_WARNING_EVENT, 'uuid': seen['uuid'], 'ts': seen['ts'], 'residue_chars': seen['chars']})
        if origin.kind == _ORIGIN.HOST or origin.reason == 'tag:task-notification':     # the latter: not a complete one
            if not (records and origin.reason in KEPT_IN_RECORDS):
                continue
            record['origin'] = origin.kind
        record['content'] = origin.text
        if origin.kind == _ORIGIN.AGENT:
            if origin.reason == 'spawn_prompt':
                record['origin'] = origin.kind
            else:
                record['role'] = 'assistant'
        out.append(record)
    if totals:
        warnings.append({'event': STRIP_STATS_EVENT, 'messages': strip_messages, **totals})
    return out if records else [(r['role'], r['content'], r['timestamp']) for r in out]


def build_rows(session_id, cwd, messages, host=None):
    first_ts = messages[0][2]
    rows = [{'timestamp': first_ts, 'type': 'session_meta',
             'payload': {'id': session_id, 'timestamp': first_ts, 'cwd': cwd, 'originator': host or 'claude-desktop',
                         'source': host or 'claude-desktop', 'cli_version': 'desktop-bridge-1'}}]
    turns, cur = [], None
    for role, t, ts in messages:
        if role == 'user':
            cur = {'user': (t, ts), 'assistant': []}
            turns.append(cur)
        elif cur is not None:
            cur['assistant'].append((t, ts))
    for n, turn in enumerate(turns, 1):
        ut, uts = turn['user']
        tid = str(uuid.uuid5(uuid.UUID(session_id), f'turn-{n}'))
        rows.append({'timestamp': uts, 'type': 'turn_context', 'payload': {'turn_id': tid, 'cwd': cwd}})
        rows.append({'timestamp': uts, 'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': _clip(ut)}]}})
        rows.append({'timestamp': uts, 'type': 'event_msg', 'payload': {'type': 'user_message', 'message': _clip(ut)}})
        last = len(turn['assistant']) - 1
        for i, (at, ats) in enumerate(turn['assistant']):
            rows.append({'timestamp': ats, 'type': 'response_item', 'payload': {
                'type': 'message', 'role': 'assistant', 'phase': 'final_answer' if i == last else 'commentary',
                'content': [{'type': 'output_text', 'text': _clip(at)}]}})
    return rows, len(turns)


def _target(session_id, first_ts):
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = list(ROOT.rglob(f'rollout-*-{session_id}.jsonl'))
    if len(existing) == 1:
        return existing[0]
    if existing:
        raise RuntimeError('ambiguous_existing_rollout')
    d = datetime.strptime(first_ts[:19], '%Y-%m-%dT%H:%M:%S')
    folder = ROOT / f'{d:%Y}' / f'{d:%m}' / f'{d:%d}'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder / f'rollout-{d:%Y-%m-%dT%H-%M-%S}-{session_id}.jsonl'


def _marker(session_id):
    return PENDING / f'{session_id}.json'


def _mark_pending(session_id, transcript_path, cwd, host=None):
    PENDING.mkdir(mode=0o700, parents=True, exist_ok=True)
    m = _marker(session_id)
    tmp = m.with_name(m.name + '.tmp')
    tmp.write_text(json.dumps({'session_id': session_id, 'transcript_path': str(transcript_path), 'cwd': cwd or '', 'host': host or '',
                               'marked_at': time.time()}), encoding='utf-8')
    os.replace(tmp, m)


def _clear_pending(session_id):
    try:
        _marker(session_id).unlink()
    except FileNotFoundError:
        pass


def _original_session_id(transcript_path, fallback):
    """Recover the Claude local-agent session directory when available."""
    parts = Path(transcript_path).parts if transcript_path else ()
    for index, part in enumerate(parts):
        if part == 'local-agent-mode-sessions':
            for candidate in parts[index + 1: index + 5]:
                if re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', candidate):
                    return candidate
    return str(fallback)


def _artifact_paths(transcript_path):
    if not transcript_path:
        return []
    parent = Path(transcript_path).parent
    output_dir = parent / 'outputs'
    if not output_dir.is_dir():
        return []
    return [str(path) for path in sorted(output_dir.iterdir()) if path.is_file()][:50]


def _write_lineage(session_id, transcript_path, cwd, host, source_revision):
    try:
        from cross_agent_lineage import build_lineage, write_lineage, write_pending_capture

        value = build_lineage(
            origin_agent=host or 'claude-desktop',
            original_session_id=_original_session_id(transcript_path, session_id),
            rollout_session_id=session_id,
            codex_thread_id=None,
            source_revision=source_revision,
            source_path=str(transcript_path or ''),
            project_hint=cwd,
            artifact_paths=_artifact_paths(transcript_path),
        )
        lineage = write_lineage(BASE, value)
        write_pending_capture(BASE, value)
        return str(lineage)
    except Exception as quiet_exc:
        _note_quiet("desktop_rollout._write_lineage", quiet_exc)
        return None


def write_rollout(session_id, transcript_path, cwd, force=False, host=None):
    """Idempotent. A new session is written at once; an existing rollout only after SETTLE quiet seconds (unless force)."""
    try:
        if OFF.exists():
            return {'rollout': 'disabled_by_switch'}
        try:
            session_id = str(uuid.UUID(str(session_id)))
        except ValueError:
            return {'rollout': 'skipped_non_uuid_session'}
        if not transcript_path or not Path(transcript_path).is_file():
            return {'rollout': 'skipped_no_transcript'}
        msgs = read_messages(transcript_path)
        if not any(r == 'user' for r, _, _ in msgs) and getattr(read_messages, 'automated_seen', False):
            return {'rollout': 'skipped_automated_only'}      # scheduled/automated run: nothing a person said, nothing to summarise
        if not any(r == 'user' for r, _, _ in msgs) or not any(r == 'assistant' for r, _, _ in msgs):
            return {'rollout': 'skipped_no_dialogue'}
        # the first record must be a user turn, otherwise leading assistant text has no turn to attach to
        while msgs and msgs[0][0] != 'user':
            msgs.pop(0)
        rows, nturns = build_rows(session_id, cwd or '', msgs, host=host)
        data = ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in rows).encode('utf-8')
        source_revision = __import__('hashlib').sha256(data).hexdigest()
        path = _target(session_id, rows[0]['timestamp'])
        if path.exists():
            if path.read_bytes() == data:
                _clear_pending(session_id)
                return {'rollout': 'unchanged', 'turns': nturns, 'lineage': _write_lineage(session_id, transcript_path, cwd, host, source_revision)}
            age = time.time() - path.stat().st_mtime
            if not force and age < SETTLE:
                _mark_pending(session_id, transcript_path, cwd, host=host)
                return {'rollout': 'deferred', 'turns': nturns, 'settle_remaining_s': int(SETTLE - age)}
        tmp = path.with_name(path.name + '.tmp')          # does not match rollout-*.jsonl -> never discovered half-written
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _clear_pending(session_id)
        return {'rollout': 'written', 'turns': nturns, 'bytes': len(data), 'file': path.name,
                'lineage': _write_lineage(session_id, transcript_path, cwd, host, source_revision)}
    except Exception as exc:  # never break the hook
        return {'rollout': f'error:{type(exc).__name__}:{str(exc)[:80]}'}


def _record_flush_failure(marker, data, error):
    """Keep the marker, with the reason in it. Its mtime stays, so its age still says how long the update has waited."""
    try:
        stat = marker.stat()
        tmp = marker.with_name(marker.name + '.tmp')
        tmp.write_text(json.dumps({**data, 'attempts': int(data.get('attempts') or 0) + 1, 'last_error': error,
                                   'last_error_at': time.time()}), encoding='utf-8')
        os.replace(tmp, marker)
        os.utime(marker, (stat.st_atime, stat.st_mtime))
    except (OSError, TypeError, ValueError):
        pass


def flush_pending(max_n=5):
    """Write deferred updates whose rollout has been quiet for SETTLE seconds. Returns how many were flushed.

    A marker that failed goes behind all others and is tried again after RETRY_FAILED seconds, so failing
    ones never keep the rest waiting; compat/ep_desktop_health.py reports them.
    """
    try:
        if OFF.exists() or not PENDING.is_dir():
            return 0
        markers = []
        for m in sorted(PENDING.glob('*.json')):
            try:
                d = json.loads(m.read_text(encoding='utf-8'))
                sid = str(uuid.UUID(str(d['session_id'])))
                failed_at = float(d.get('last_error_at') or 0)
            except Exception:
                m.unlink(missing_ok=True)       # unreadable marker: drop it, the next Stop recreates it if still needed
                continue
            if time.time() - failed_at >= RETRY_FAILED:
                markers.append((failed_at, m.name, m, d, sid))
        done = 0
        for _, _, m, d, sid in sorted(markers, key=lambda x: x[:2])[:max_n * 4]:
            existing = list(ROOT.rglob(f'rollout-*-{sid}.jsonl')) if ROOT.is_dir() else []
            if existing and time.time() - existing[0].stat().st_mtime < SETTLE:
                continue                         # still settling
            st = write_rollout(sid, d.get('transcript_path'), d.get('cwd'), force=True, host=d.get('host') or None)
            if st.get('rollout') in ('written', 'unchanged'):
                done += 1
            if st.get('rollout') in ('written', 'unchanged') or str(st.get('rollout', '')).startswith('skipped'):
                m.unlink(missing_ok=True)
            elif str(st.get('rollout', '')).startswith('error'):
                _record_flush_failure(m, d, st['rollout'])
            if done >= max_n:
                break
        return done
    except Exception as quiet_exc:
        _note_quiet("desktop_rollout.flush_pending", quiet_exc)
        return 0
