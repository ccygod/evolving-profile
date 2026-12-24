#!/usr/bin/env python3
"""Claude Desktop (Cowork) <-> Evolving Profile hook bridge.  v1  (2026-10-23)

Why a separate file: hook_bridge.py (Claude Code CLI) is left untouched. This one fixes
protocol gaps found in the field:
  * output must be {"hookSpecificOutput": {"hookEventName": ..., "additionalContext": ...}}
    (the old bridge printed a top-level "additionalContext", which Claude ignores)
  * adapters read HINDSIGHT_AGENT_NAME (old bridge only set EVOLVING_PROFILE_AGENT_NAME)
  * covers PreToolUse / PreCompact too (the old one had only session/recall/retain/posttool)
  * writes a content-free diagnostic line per call (event, payload KEYS, duration, exit) to
    ~/.evolving-profile/claude-code/desktop-hook.log so "did the hook fire?" is answerable.

Contract: NEVER blocks Claude. Always exit 0. PreToolUse never emits a deny/ask decision.
Usage: hook_bridge_desktop.py <session|recall|pretool|posttool|posttoolfail|precompact|retain>
"""
import hashlib, json, os, re, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from quiet import note as _note_quiet
except ImportError:  # an installation from before quiet.py
    def _note_quiet(*_args, **_kwargs):
        return None

HOME = Path.home()
ADAPTERS = HOME / '.evolving-profile' / 'runtime' / 'host-adapter'
BASE = HOME / '.evolving-profile' / 'claude-code'
TRANSCRIPTS = BASE / 'transcripts'
LOG = BASE / 'desktop-hook.log'
COMPACT_SUMMARY_PREFIX = 'This session is being continued from a previous conversation'
AGENT = 'claude-desktop'   # default; main() replaces it with detect_host()


def detect_host(env=None):
    """Which Claude host is calling? Order: explicit EP_HOST override, then Claude Code's own markers.
    Known: Claude Desktop/Cowork (CLAUDE_CODE_IS_COWORK=1 or entrypoint local-agent/claude-desktop), Claude CLI (entrypoint cli).
    Anything else (sdk, ide, future values) -> generic 'claude-code'; never raises. The raw entrypoint is logged so new ones are visible."""
    e = os.environ if env is None else env
    forced = (e.get('EP_HOST') or '').strip().lower()
    if forced and all(c.isalnum() or c in '-_' for c in forced):
        return forced[:40]
    entry = (e.get('CLAUDE_CODE_ENTRYPOINT') or '').strip().lower()
    cowork = (e.get('CLAUDE_CODE_IS_COWORK') or '').strip().lower() in ('1', 'true', 'yes')
    if cowork or entry in ('local-agent', 'claude-desktop', 'desktop'):
        return 'claude-desktop'
    if entry == 'cli':
        return 'claude-cli'
    return 'claude-code'

INSTR_RE = re.compile(r'<evolving_profile_memory_use_instruction\b([^>]*)>.*?</evolving_profile_memory_use_instruction>', re.S)


def _marker(session_id):
    safe = ''.join(c for c in session_id if c.isalnum() or c in '-_')[:120] or 'unknown'
    return BASE / 'instruction-seen' / safe


REDELIVER_AFTER_PROMPTS = 12  # 与适配器账本（lib/injection_layout.REDELIVER_AFTER_PROMPTS）一致：整段说明书最多隔这么多轮重送一次


def _read_marker(m):
    """标记文件内容：{"sha","at","prompts"}。旧版只写一个时间戳，当作"版本不明、已送达 0 轮"。"""
    try:
        value = json.loads(m.read_text())
        if isinstance(value, dict):
            return {'sha': str(value.get('sha') or ''), 'at': value.get('at'), 'prompts': int(value.get('prompts') or 0)}
    except Exception as quiet_exc:
        _note_quiet("hook_bridge_desktop._read_marker", quiet_exc, expected=(FileNotFoundError, ValueError))  # new session, or the old plain-text marker
    return {'sha': None, 'at': None, 'prompts': 0}


def _write_marker(m, sha, prompts=0):
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(json.dumps({'sha': sha, 'at': time.time(), 'prompts': prompts}))


def dedupe_instruction(event, session_id, context):
    """整段说明书在会话里只留一次：送达时写标记，之后各轮换成替身。Returns (context, saved_chars)。

    - SessionStart 整段送达并写标记；
    - 压缩（PreCompact）会删掉标记；桌面端压缩后不再发 SessionStart，所以标记没了、而本轮输出里又带着整段时，
      说明整段刚在这一轮送达（适配器账本压缩后会重送一次）：在这里重新写标记，之后各轮才换得成替身；
    - 整段的版本哈希变了、或距上次整段已过 REDELIVER_AFTER_PROMPTS 轮（适配器的兜底重送）：放行并更新标记，
      不把适配器有意重送的整段又换成替身。
    与适配器账本去重并存不冲突：适配器已换成一行标记（自闭合，不匹配 INSTR_RE）时本函数什么也不做。"""
    if os.environ.get('EP_FULL_INSTRUCTION') == '1' or not context:
        return context, 0
    try:
        m = _marker(session_id)
        full = INSTR_RE.search(context)
        sha = ''.join(re.findall(r'\bsha256="([^"]*)"', full.group(1))[:1]) if full else ''
        if event == 'session':
            if full:
                _write_marker(m, sha)
            return context, 0
        if not full:
            return context, 0
        if not m.exists():
            _write_marker(m, sha)
            return context, 0
        state = _read_marker(m)
        if state['sha'] is not None and state['sha'] != sha:
            _write_marker(m, sha)
            return context, 0
        prompts = state['prompts'] + (1 if event == 'recall' else 0)
        if prompts >= REDELIVER_AFTER_PROMPTS:
            _write_marker(m, sha)
            return context, 0
        if prompts != state['prompts'] or state['sha'] is None:
            _write_marker(m, sha if state['sha'] is None else state['sha'], prompts)
        def stub(x):
            attrs = ' '.join(re.findall(r'\b(?:version|sha256)="[^"]*"', x.group(1)))
            return f'<evolving_profile_memory_use_instruction {attrs} deduped="full text delivered at SessionStart of this session"/>'
        new = INSTR_RE.sub(stub, context)
        return new, len(context) - len(new)
    except Exception as quiet_exc:
        _note_quiet("hook_bridge_desktop.dedupe_instruction", quiet_exc)
        return context, 0


COMPACT_DIR = BASE / 'compact-state'
MODEL_DIR = BASE / 'session-model'
COMPACT_FIRST_PROMPT_MAX_AGE = 24 * 3600   # 压缩标记超过一天没等到下一轮提问就作废，避免很久以后的提问被误当成"压缩后首轮"


def _safe_key(session_id, agent_id=''):
    key = ''.join(c for c in str(session_id) if c.isalnum() or c in '-_')[:120] or 'unknown'
    agent = ''.join(c for c in str(agent_id or '') if c.isalnum() or c in '-_')[:60]
    return f'{key}.{agent}' if agent else key


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _write_json(path, value):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, path)
    except OSError:
        pass


def _host_identity():
    """lib/host_identity 在运行副本的 host-adapter 里；仓库里跑测试时在相邻目录。取不到就退回不带转录回退的最小行为。"""
    for root in (ADAPTERS, Path(__file__).resolve().parent.parent / 'host-adapter'):
        if (root / 'lib' / 'host_identity.py').is_file():
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            try:
                from lib import host_identity
                return host_identity
            except Exception as quiet_exc:
                _note_quiet("hook_bridge_desktop._host_identity", quiet_exc)
                return None
    return None


DESKTOP_SESSIONS_ENV = 'EP_DESKTOP_SESSIONS_DIR'


def desktop_session_dir():
    """Claude 桌面端自己的会话记录目录（每个会话一个 local_*.json，里面有 cliSessionId 与当前 model）。
    只读；目录或格式不对就当没有。"""
    given = os.environ.get(DESKTOP_SESSIONS_ENV)
    if given:
        return Path(given)
    return Path.home() / 'Library' / 'Application Support' / 'Claude' / 'claude-code-sessions'


def model_from_desktop_session(session_id, root=None):
    """UserPromptSubmit 的输入没有 model，会话里第一个提问时还没有工具事件、转录里也没有助手消息；
    桌面端的会话记录在建会话时就写了 model，用 cliSessionId 对上钩子的 session_id 即可取到。"""
    try:
        root = Path(root) if root else desktop_session_dir()
        if not session_id or not root.is_dir():
            return ''
        best, best_at = '', -1.0
        for path in root.glob('*/*/local_*.json'):
            try:
                if path.stat().st_size > 2_000_000:
                    continue
                record = json.loads(path.read_text(encoding='utf-8'))
            except Exception as quiet_exc:
                _note_quiet("hook_bridge_desktop.model_from_desktop_session", quiet_exc, expected=(FileNotFoundError,))
                continue
            if not isinstance(record, dict) or str(record.get('cliSessionId') or '') != str(session_id):
                continue
            model = record.get('model')
            at = float(record.get('lastActivityAt') or 0)
            if isinstance(model, str) and model.strip() and at >= best_at:
                best, best_at = model.strip(), at
        hid = _host_identity()
        if best and hid is not None:
            best = hid.resolve_model_id('bridge', {'model': best}, {})
            best = '' if hid.is_unidentified(best) else best
        return best
    except Exception as quiet_exc:
        _note_quiet("hook_bridge_desktop.model_from_desktop_session", quiet_exc)
        return ''


def session_model(event, incoming, session_id, now=None):
    """主代理这一轮用的模型。UserPromptSubmit 的输入不带 model（近 30 天桌面端 97% 的提问回执因此没有模型），
    所以任何带 model 的主代理事件都把它记进会话缓存，提问事件从缓存取；缓存没有再读转录尾部。
    子代理（有 agent_id）可能用别的模型，不写缓存。返回 (模型或空串, 来源)。"""
    hid = _host_identity()
    cache = MODEL_DIR / (_safe_key(session_id) + '.json')
    given = ''
    if hid is not None:
        given = hid.resolve_model_id('bridge', {'model': incoming.get('model')}, {})
        given = '' if hid.is_unidentified(given) else given
    elif isinstance(incoming.get('model'), str):
        given = incoming['model'].strip()
    if given:
        if not incoming.get('agent_id'):
            _write_json(cache, {'model': given, 'at': time.time(), 'event': event})
        return given, 'input'
    if incoming.get('agent_id'):
        return '', 'subagent_no_model'
    cached = _read_json(cache).get('model')
    if cached:
        return str(cached), 'session_cache'
    if AGENT == 'claude-desktop':
        found = model_from_desktop_session(session_id)
        if found:
            _write_json(cache, {'model': found, 'at': time.time(), 'event': 'desktop_session'})
            return found, 'desktop_session'
    if hid is not None:
        found = hid.model_from_transcript(incoming.get('transcript_path'))
        if found:
            _write_json(cache, {'model': found, 'at': time.time(), 'event': 'transcript'})
            return found, 'transcript'
    return '', 'none'


def prompt_author(prompt):
    """'user' / 'relayed'（子智能体回报等转发消息）/ 'host_event'（后台任务通知，召回会直接跳过）。认不出按用户处理。"""
    if _host_identity() is None:
        return 'user'
    try:
        from lib.content import extract_user_request, is_relayed_agent_message, skip_relayed_agent_messages
        if is_relayed_agent_message(prompt):
            return 'relayed' if skip_relayed_agent_messages() else 'user'
        return 'user' if not str(prompt or '').strip() or extract_user_request(str(prompt)).strip() else 'host_event'
    except Exception as quiet_exc:
        _note_quiet("hook_bridge_desktop.prompt_author", quiet_exc)
        return 'user'


def compact_signal(event, incoming, session_id, now=None):
    """压缩后首轮的标志（PRD C5 宿主侧）。Claude Code 的事件顺序：PreCompact（输入带 trigger）-> 压缩 ->
    SessionStart（source=compact）-> 下一次 UserPromptSubmit。这里把"这是压缩后首轮"可靠地传给适配器：
    SessionStart(compact) 与压缩后的第一次提问各带一次 ep_post_compact，其余事件不带。
    重新注入交接卡由读路径做，本函数只给信号。子代理自己的压缩只记在自己的键下，不影响主会话。
    返回 None 或 {'post_compact': True, 'phase', 'trigger', 'seq'}。"""
    now = time.time() if now is None else now
    agent = str(incoming.get('agent_id') or '')
    path = COMPACT_DIR / (_safe_key(session_id, agent) + '.json')
    state = _read_json(path)
    if event == 'precompact':
        state = {'seq': int(state.get('seq') or 0) + 1, 'trigger': str(incoming.get('trigger') or ''), 'precompact_at': now,
                 'phase': 'pending'}
        _write_json(path, state)
        return {'pre_compact': True, 'trigger': state['trigger'], 'seq': state['seq']}
    if event == 'session' and str(incoming.get('source') or '') == 'compact':
        if state.get('phase') not in ('pending', 'session_start_sent') or now - float(state.get('precompact_at') or 0) > COMPACT_FIRST_PROMPT_MAX_AGE:
            # 没见到对应的 PreCompact（钩子没装或被跳过）：仍按压缩后处理，序号接着往后
            state = {'seq': int(state.get('seq') or 0) + 1, 'trigger': 'unknown', 'precompact_at': now, 'precompact_missing': True}
        state['phase'] = 'session_start_sent'
        _write_json(path, state)
        return {'post_compact': True, 'phase': 'session_start', 'trigger': state.get('trigger', ''), 'seq': state['seq']}
    if event == 'recall' and not agent and state.get('phase') in ('pending', 'session_start_sent'):
        if now - float(state.get('precompact_at') or 0) <= COMPACT_FIRST_PROMPT_MAX_AGE:
            author = prompt_author(incoming.get('prompt') or incoming.get('user_prompt'))
            if author != 'user':
                # 用户自己的下一句才算压缩后首轮：转发消息只先带一次交接卡，不把 first_prompt 用掉
                if author == 'host_event' or state.get('relay_card_sent'):
                    return None
                state['relay_card_sent'] = True
                _write_json(path, state)
                return {'post_compact': True, 'phase': 'relayed_message', 'trigger': state.get('trigger', ''), 'seq': int(state.get('seq') or 0)}
            state['phase'] = 'first_prompt_sent'
            _write_json(path, state)
            return {'post_compact': True, 'phase': 'first_prompt', 'trigger': state.get('trigger', ''), 'seq': int(state.get('seq') or 0)}
        state['phase'] = 'expired'
        _write_json(path, state)
    return None


def forget_instruction_marker(session_id):
    """压缩把会话开头送达的使用说明挤出了上下文，之后再送"见本会话开头"的替身就指向一段已不存在的文字。"""
    try:
        _marker(session_id).unlink()
    except OSError:
        pass


EVENTS = {  # event -> (adapter script, timeout seconds, claude hookEventName, may inject context)
    'session':    ('session_start.py',  8,  'SessionStart',     True),
    'recall':     ('recall.py',         60, 'UserPromptSubmit', True),
    'pretool':    ('pre_tool_use.py',   4,  'PreToolUse',       True),
    'posttool':   ('post_tool_use.py',  15, 'PostToolUse',      True),   # first-seen tool errors get past-fix memories (12-22)
    # Claude fires PostToolUseFailure, not PostToolUse, when a tool fails (a non-zero Bash exit included),
    # so error recall only ever runs through this entry; the failure is turned into a tool_response below.
    'posttoolfail': ('post_tool_use.py', 15, 'PostToolUseFailure', True),
    'precompact': ('pre_compact.py',    6,  'PreCompact',       False),
    'retain':     ('retain.py',         40, 'Stop',             False),
}


def log(event, **kw):
    try:
        if LOG.exists() and LOG.stat().st_size > 2_000_000:
            LOG.replace(LOG.with_name(LOG.name + '.1'))
        rec = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'event': event, **kw}
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


def text_of(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [text_of(x) for x in value]
        return '\n'.join(p for p in parts if p).strip()
    if isinstance(value, dict):
        t = value.get('type')
        if t in ('tool_use', 'tool_result', 'thinking', 'image'):
            return ''  # keep retained transcript to human-visible dialogue
        if 'text' in value:
            return str(value.get('text') or '').strip()
        if 'content' in value:
            return text_of(value['content'])
    return ''


def clone_file(source, target):
    """Copy-on-write copy (APFS): the two files share their blocks. False where the system cannot do it."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.clonefile(os.fsencode(str(source)), os.fsencode(str(target)), 0) == 0
    except (AttributeError, OSError, ValueError):
        return False


def write_revision(target, body, pointer):
    """Write one immutable transcript revision; ``pointer`` names the session's previous revision.

    A revision is the whole transcript so far, so N changes stored N growing copies: 8,367 files held
    1,669 MB for 11 MB of text (12-22). Nearly every revision starts with the one before it. Such a
    revision is made as a copy-on-write clone plus the new tail: same path, same bytes for every
    reader, but only the tail takes disk space. Anything else is written in full, as before."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.snapshot-', dir=target.parent)
    os.close(fd)
    try:
        done = False
        try:
            name = pointer.read_text(encoding='ascii').strip()
            previous = target.parent.parent / name / target.name
            size = previous.stat().st_size
            if 0 < size < len(body) and previous.read_bytes() == body[:size]:
                os.unlink(temporary)
                if clone_file(previous, temporary) and os.path.getsize(temporary) == size:
                    with open(temporary, 'ab') as handle:
                        handle.write(body[size:])
                    done = os.path.getsize(temporary) == len(body)
        except (OSError, ValueError):
            done = False
        if not done:
            with open(temporary, 'wb') as handle:
                handle.write(body)
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    try:
        pointer.parent.mkdir(parents=True, exist_ok=True)
        fresh = pointer.with_name(f'{pointer.name}.{os.getpid()}')
        fresh.write_text(target.parent.name, encoding='ascii')
        os.replace(fresh, pointer)
    except OSError:
        pass  # only the next revision's space saving depends on it


def normalize_transcript(source, session_id):
    """Claude JSONL -> [{'role','content'}] lines. Returns (target_path, n_records, source_state)."""
    TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
    safe = ''.join(c for c in session_id if c.isalnum() or c in '-_')[:120] or 'unknown'
    target = TRANSCRIPTS / f'{safe}.jsonl'
    if not source:
        return str(target), 0, 'no_transcript_path'
    try:
        with open(source, encoding='utf-8'):
            pass
    except OSError as e:
        return str(target), 0, f'unreadable:{type(e).__name__}'
    records, seen = [], set()
    # One parser for both consumers: the Bank capture and the rollout used by scenario
    # summaries read the transcript through desktop_rollout.read_records, so a fix to
    # what counts as the person's words cannot reach one of them and miss the other.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import desktop_rollout
        shared = desktop_rollout.read_records(source)
    except Exception as exc:
        shared = None
        # The fallback parser below is a degraded state: it has none of the shared converter's
        # host-block stripping or drop self-check. Make it visible (event name + error class,
        # never any transcript text).
        log('desktop_converter_fallback', error=type(exc).__name__, session=str(session_id)[:8])
    if shared is not None:
        for said in shared:
            role, content, said_at = said['role'], said['content'], said['timestamp']
            # Task results and Monitor events stay out of the Bank, as before.
            if role == 'assistant' and content.startswith('<task-notification>'):
                continue
            # Within one conversation a repeat is a replay; "continue" said again after a fork is a new message.
            key = (role, content, said.get('inherited_from'))
            if key in seen:
                continue
            seen.add(key)
            # The time the message was said: without it every fact is dated by its submission.
            # inherited_from + message_id: a fork's copy of another session's message, which retain.py need not send again.
            records.append({'role': role, 'content': content, **({'timestamp': str(said_at)} if said_at else {}),
                            **({k: said[k] for k in ('message_id', 'inherited_from') if said.get(k)} if said.get('inherited_from') else {}),
                            **({'origin': said['origin']} if said.get('origin') else {})})
        lines = ()
    else:
        lines = Path(source).read_text(encoding='utf-8').splitlines()   # only the degraded path needs the raw text
    fallback_summaries, fallback_prefix_kept = 0, 0
    boundary_pending = False
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if (entry.get('type') == 'system' and entry.get('subtype') == 'compact_boundary') or isinstance(entry.get('compactMetadata'), dict):
            boundary_pending = True
            continue
        msg = entry.get('message') if isinstance(entry.get('message'), dict) else None
        role = entry.get('role') or (msg or {}).get('role') or entry.get('type')
        if role not in ('user', 'assistant'):
            continue
        if entry.get('isSidechain') or entry.get('isMeta'):
            continue
        adjacent_to_boundary, boundary_pending = boundary_pending, False
        content = text_of((msg or {}).get('content') if msg is not None else entry.get('content'))
        if not content or content.startswith('<system-reminder>') or content.startswith('<command-'):
            continue
        # The compaction continuation summary is host/model-written recap, not the person's words.
        # Same rule as desktop_rollout: an explicit isCompactSummary field is the only authority; the prefix
        # counts only for transcripts without the field and only right after a compaction boundary.
        if role == 'user':
            flag = entry.get('isCompactSummary')
            if flag is not None:
                is_summary = flag is True
            elif content.startswith(COMPACT_SUMMARY_PREFIX):
                is_summary = adjacent_to_boundary
                if not is_summary:
                    fallback_prefix_kept += 1
            else:
                is_summary = False
            if is_summary:
                fallback_summaries += 1
                continue
        # Claude transports completed background-agent notifications and hand-backs in user-role
        # envelopes. Skip pure <task-notification> XML noise; keep hand-backs as assistant text.
        if role == 'user' and (
            content.startswith('<task-notification>')
            and '<task-id>' in content and '<status>' in content
            and '</task-notification>' in content
        ):
            continue
        if role == 'user' and (
            content.startswith('Another Claude session sent a message:')
            and '<agent-message ' in content and '[Subagent hand-back]' in content
        ):
            role = 'assistant'
        key = (role, content)
        if key in seen:
            continue
        seen.add(key)
        records.append({'role': role, 'content': content})
    if fallback_summaries:
        log('desktop_fallback_compact_summary_skipped', count=fallback_summaries, session=str(session_id)[:8])
    if fallback_prefix_kept:
        log('desktop_compact_prefix_without_flag_kept', count=fallback_prefix_kept, session=str(session_id)[:8])
    # A memory source locator points into this file. Never rewrite a prior
    # revision when Claude appends or filters its transcript. Keep the basename
    # as the session ID for consumers that infer identity from the filename.
    if records or not target.exists():
        body = ''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in records)
        revision = hashlib.sha256(body.encode('utf-8')).hexdigest()
        target = TRANSCRIPTS / 'revisions' / revision / f'{safe}.jsonl'
        if not target.exists():
            write_revision(target, body.encode('utf-8'), TRANSCRIPTS / 'latest' / f'{safe}.rev')
    return str(target), len(records), 'ok' if records else 'parsed_but_empty'


def run_adapter(script, payload, timeout):
    env = os.environ.copy()
    env['HINDSIGHT_AGENT_NAME'] = AGENT
    env['EVOLVING_PROFILE_AGENT_NAME'] = AGENT
    if payload.get('model'):
        env['EVOLVING_PROFILE_MODEL_ID'] = str(payload['model'])[:120]
    signal = payload.get('ep_post_compact')
    if isinstance(signal, dict) and signal.get('post_compact'):
        env['EVOLVING_PROFILE_POST_COMPACT'] = '1'
        env['EVOLVING_PROFILE_COMPACT_SEQ'] = str(signal.get('seq') or '')
    py = HOME / '.evolving-profile' / 'runtime' / 'python-3.11' / 'bin' / 'python'
    p = subprocess.run([str(py if py.exists() else sys.executable), str(ADAPTERS / script)],
                       input=json.dumps(payload, ensure_ascii=False), text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def main():
    event = sys.argv[1] if len(sys.argv) > 1 else ''
    if event not in EVENTS:
        log(event or 'none', error='unknown_event')
        return
    script, timeout, hook_name, may_inject = EVENTS[event]
    t0 = time.time()
    global AGENT
    AGENT = detect_host()
    try:
        incoming = json.load(sys.stdin)
        if not isinstance(incoming, dict):
            incoming = {}
    except Exception as quiet_exc:
        _note_quiet("hook_bridge_desktop.main", quiet_exc)
        incoming = {}
    session_id = str(incoming.get('session_id') or 'unknown')
    payload = dict(incoming)
    payload['session_id'] = session_id
    payload.setdefault('hook_event_name', hook_name)
    # 宿主与模型标识：带进每个适配器的输入，识别不出的才由适配器记 unidentified:<入口>
    payload['host_id'] = AGENT
    model, model_src = session_model(event, incoming, session_id)
    if model:
        payload['model'] = model
    compact = compact_signal(event, incoming, session_id)
    if compact and compact.get('pre_compact'):
        forget_instruction_marker(session_id)
        payload['ep_pre_compact'] = compact
    elif compact:
        payload['ep_post_compact'] = compact
    tstate, nrec = 'n/a', None
    # PostToolUse fires after every tool call and post_tool_use.py never reads the
    # transcript; re-parsing it there cost 0.7-1.3 s per call on an 85 MB session (12-22).
    if event in ('session', 'recall', 'retain', 'precompact'):
        path, nrec, tstate = normalize_transcript(incoming.get('transcript_path') or '', session_id)
        payload['transcript_path'] = path
    if event == 'posttoolfail' and not isinstance(payload.get('tool_response'), dict):
        # post_tool_use.py reads a tool_response; this event carries the failure as top-level fields.
        payload['tool_response'] = {'is_error': True, 'error': str(incoming.get('error') or '')[:4000],
                                    'is_interrupt': bool(incoming.get('is_interrupt'))}
    if 'prompt' in payload and 'user_prompt' not in payload:
        payload['user_prompt'] = payload['prompt']

    rc, out, err = run_adapter(script, payload, timeout)
    extra = {}
    if event == 'retain':  # also emit a Codex-format rollout so the Scenario Summary pipeline can see desktop chats
        try:
            sys.path.insert(0, str(BASE))
            import desktop_rollout
            extra = desktop_rollout.write_rollout(session_id, incoming.get('transcript_path'), incoming.get('cwd'), host=AGENT)
            for w in list(getattr(desktop_rollout.read_messages, 'warnings', []))[:20]:
                log(w.get('event') or 'desktop_user_message_dropped', host=AGENT, session=session_id[:12], **{k: v for k, v in w.items() if k != 'event'})
        except Exception as exc:
            extra = {'rollout': f'bridge_error:{type(exc).__name__}'}
    # Deferred updates whose rollout has been quiet long enough. Not at 'recall': the user is waiting for the
    # answer there (0.5-0.8 s, 12-22), and the same turn's Stop writes them.
    if event in ('session', 'retain'):
        try:
            sys.path.insert(0, str(BASE))
            import desktop_rollout
            n = desktop_rollout.flush_pending()
            if n:
                extra = {**extra, 'rollout_flushed': n}
        except Exception as exc:
            extra = {**extra, 'flush_error': type(exc).__name__}
    context, decision_seen = '', False
    if out:
        try:
            obj = json.loads(out)
            hso = obj.get('hookSpecificOutput') or {}
            context = hso.get('additionalContext') or obj.get('additionalContext') or ''
            decision_seen = bool(hso.get('permissionDecision') or obj.get('decision'))
        except Exception as quiet_exc:
            _note_quiet("hook_bridge_desktop.main", quiet_exc, expected=(ValueError,))
            context = out if may_inject else ''  # plain stdout is accepted as context by Claude hooks
    saved = 0
    if may_inject and context:
        context, saved = dedupe_instruction(event, session_id, context)
    if may_inject and context:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': hook_name, 'additionalContext': context}}, ensure_ascii=False))
    log(event, host=AGENT, entrypoint=os.environ.get('CLAUDE_CODE_ENTRYPOINT', ''), session=session_id[:12], sid_full=session_id, synthetic=os.environ.get('EP_SYNTHETIC_TYPE') or None, transcript_stem=Path(incoming.get('transcript_path') or '').stem, payload_keys=sorted(incoming.keys()), transcript=tstate, transcript_records=nrec,
        adapter_rc=rc, out_chars=len(out), injected_chars=len(context) if may_inject else 0, dedup_saved=saved,
        adapter_wanted_decision=decision_seen, model=model, model_src=model_src, compact=compact, stderr_head=(err[:160] if rc != 0 else ''), ms=round((time.time() - t0) * 1000), **extra)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:  # memory degradation must never block Claude
        log(sys.argv[1] if len(sys.argv) > 1 else 'none', error=f'{type(exc).__name__}: {str(exc)[:200]}')
    sys.exit(0)
