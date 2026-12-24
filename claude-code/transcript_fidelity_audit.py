#!/usr/bin/env python3
"""Daily fidelity audit for Claude-desktop transcripts.

Two failure modes made the person's words disappear before (2026-12-06/07):
  * the parser dropped them (a host reminder in front of the text, a message typed
    while the assistant worked, a tool-result replay), and
  * a parser fix never reached rollouts that were already stored.
This audit catches both without anyone having to notice a missing summary:
  1. every text in a transcript that could be the person's must either reach the shared
     parser's output or match a known host pattern; anything else is reported as
     ``unclassified`` (a new loss path to look at);
  2. every stored rollout is compared with a fresh conversion and rewritten when it
     differs, provided no human text from the stored copy would be lost.
Read-only with ``--dry-run``. Writes ~/.evolving-profile/state/transcript-fidelity.json.
"""
import argparse, json, re, shutil, sys, time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import desktop_rollout as dr
import transcript_cache

# 压缩续接摘要的前缀：读取器（desktop_rollout）按 isCompactSummary 标志整条跳过；这里的前缀只用于识别
# 旧 rollout 里已存的摘要行（blocked 判定），不用来排除候选文本。含 Artifact 的变体读取器无常量，在此补充。
COMPACT_SUMMARY_PREFIXES = (getattr(dr, 'COMPACT_SUMMARY_PREFIX', 'This session is being continued from a previous conversation'),
                            'The summarized conversation included Artifact content')

UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
DESKTOP = ('claude-desktop', 'claude-desktop-3p')
# Host-generated text the person never typed. Extend this list only with evidence.
HOST_TEXT = re.compile('|'.join([
    r'<system-reminder\b[\s\S]*?</system-reminder>', r'<(ep_[\w-]*|evolving_profile[\w-]*)\b[^>]*>[\s\S]*?</\1>',
    r'\[Image:[^\]]*\]', r'\[Request interrupted by user[^\]]*\]', r'\[Your previous response had no visible output[^\]]*\]',
    r'The user sent a new message while you were working:?', r'This is how Claude Code surfaces[^\n]*',
    r'Base directory for this skill:[^\n]*', r'<artifact-content-authored-by-others/>',
    # 宿主 isMeta 提示在 API 重放里丢了标记：额度告警与其解除通知
    r'\[Usage limit reached;[^\]]*\]', r'\[Earlier usage-limit notes no longer apply[^\]]*\]', r'(?m:^[ \t]*Tool loaded\.[ \t]*$)',
    # sentences the app sends for the Continue button (message_origin: resume_notice)
    r'(?m:^[^\n]{0,80}while you were working(?:, but it has reset now)?\. Please continue from where you left off\.[ \t]*$)',
    r'(?m:^Permission granted for this exact command only, as one whole string:[^\n]*$)',
    # whole lines only: an unclosed reminder, another session's notice, a slash-command record
    r'(?m:^[ \t]*</?system-reminder[^>]*>[ \t]*$)', r'(?m:^Another Claude session sent a message[^\n]*$)',
    r'(?m:^This came from another Claude session[^\n]*$)', r'(?m:^That "other Claude session"[^\n]*$)',
    # session-to-session messages: the transcript marks them isMeta with origin.kind "peer";
    # only their api-request-blob replay lacks that mark
    r'<cross-session-message\b[\s\S]*?</cross-session-message>',
    r'<local-command-[\w-]+>[\s\S]*?</local-command-[\w-]+>', r'<command-[\w-]+>[\s\S]*?</command-[\w-]+>',
]))
HOST_WHOLE = ('<task-notification', '<side-sessions-event', '<ci-monitor-event', '<command-', '<local-command',
              '<scheduled-task', '[SCHEDULED TASK', '<agent-message ', 'Another Claude session sent a message',
              'Base directory for this skill', '# ',
              'Codebase and user instructions are shown below',
              '(Re-invocation of /')                              # 宿主重放技能文档的开头说明   # CLAUDE.md 注入块，宿主文本   # '# ' = a skill document injected as a user entry


def _texts(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    if isinstance(value, dict) and value.get('type') not in ('tool_use', 'tool_result', 'thinking', 'redacted_thinking', 'image'):
        if 'text' in value:
            return [str(value.get('text') or '')]
        if 'content' in value:
            return _texts(value['content'])
    return []


def _norm(t):
    return ' '.join(t.split())


def _flagged_summaries(path):
    """Normalised heads of the continuation summaries the host marked with isCompactSummary."""
    heads = set()
    for raw in open(path, encoding='utf-8', errors='replace'):
        if 'isCompactSummary' not in raw:
            continue
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if e.get('isCompactSummary') is True:
            msg = e.get('message') if isinstance(e.get('message'), dict) else {}
            t = _norm('\n'.join(_texts(msg.get('content'))))
            if t:
                heads.add(t[:200])
    return heads


def candidates(path):
    """Texts in user-side entries that could carry what the person typed."""
    summaries = _flagged_summaries(path)

    def keep(content):
        # An API-request replay carries the summary again as an unflagged text item. Drop only an item whose head equals
        # a summary this same transcript flagged, so a manually pasted look-alike is still audited.
        if isinstance(content, list):
            return [c for c in content if _norm('\n'.join(_texts(c)))[:200] not in summaries]
        if isinstance(content, str) and _norm(content)[:200] in summaries:
            return ''
        return content
    for raw in open(path, encoding='utf-8', errors='replace'):
        try:
            e = json.loads(raw)
        except Exception:
            continue
        if e.get('isSidechain') or e.get('isMeta') or e.get('isCompactSummary') is True:
            continue        # 与读取器一致：续接摘要按标志位整条跳过
        msg = e.get('message') if isinstance(e.get('message'), dict) else {}
        att = e.get('attachment') if isinstance(e.get('attachment'), dict) else {}
        if e.get('type') == 'attachment' and att.get('type') == 'queued_command':
            yield '\n'.join(_texts(att.get('prompt')))
        elif e.get('type') in ('user', 'api-request-blob') and msg.get('role') == 'user':
            # Join the entry first: a host block can open in one text item and close in the next.
            yield '\n'.join(_texts(keep(msg.get('content'))))


def residue(text):
    """The part of a candidate that is not known host text."""
    t = HOST_TEXT.sub(' ', text)
    t = ' '.join(t.split())
    return '' if not t or t.startswith(HOST_WHOLE) else t


def residue_lines(text):
    """Each remaining line that could be the person's, for a line-by-line check."""
    rest = HOST_TEXT.sub('\n', text).strip()
    if not rest or ' '.join(rest.split()).startswith(HOST_WHOLE):
        return []
    return [' '.join(line.split()) for line in rest.splitlines() if len(' '.join(line.split())) >= 4]


def own_entries(path):
    """How many entries in the transcript can each yield at most one message.

    A parsed message beyond this count was read twice (2026-12-07: API replays
    duplicated 2102 earlier turns across 91 sessions).
    """
    count = 0
    for raw in open(path, encoding='utf-8', errors='replace'):
        try:
            e = json.loads(raw)
        except Exception:
            continue
        att = e.get('attachment') if isinstance(e.get('attachment'), dict) else {}
        if e.get('type') == 'attachment' and att.get('type') == 'queued_command' and not e.get('isSidechain'):
            count += 1
        elif e.get('type') in ('user', 'assistant') and not e.get('isSidechain'):
            count += 1
    return count


def audit_session(src):
    transcript_cache.MIN_BYTES = float('inf')  # the audit must not trust what the hooks kept
    msgs = dr.read_messages(str(src))
    parsed = ' '.join(' '.join(t for _, t, _ in msgs).split())
    unclassified = []
    for text in candidates(src):
        for line in residue_lines(text):
            if line[:60] not in parsed:
                unclassified.append(line[:80])
    return msgs, list(dict.fromkeys(unclassified))


def stored_users(path):
    users = []
    for raw in open(path, encoding='utf-8'):
        try:
            row = json.loads(raw)
        except Exception:
            continue
        payload = row.get('payload') or {}
        if row.get('type') == 'response_item' and payload.get('role') == 'user':
            users.append(''.join(c.get('text', '') for c in payload.get('content') or [] if isinstance(c, dict)))
    return users


def desktop_sources(projects, since):
    for p in projects.rglob('*.jsonl'):
        if not re.fullmatch(UUID, p.stem):
            continue
        ep = ts = cwd = None
        for i, raw in enumerate(open(p, encoding='utf-8', errors='replace')):
            if i > 80:
                break
            try:
                e = json.loads(raw)
            except Exception:
                continue
            ep = ep or e.get('entrypoint'); ts = ts or e.get('timestamp'); cwd = cwd or e.get('cwd')
        if ep in DESKTOP and (ts or '') >= since:
            yield p, cwd


def run(projects, since, apply, backup_root, quiet_seconds):
    rollouts = {re.search(rf'({UUID})\.jsonl$', str(p)).group(1): p for p in dr.ROOT.rglob('*.jsonl')}
    report = {'schema': 'evolving-profile.transcript-fidelity.v1', 'checked_at': datetime.now(timezone.utc).isoformat(),
              'sessions': 0, 'unchanged': 0, 'rewritten': 0, 'created': 0, 'deferred_active': 0,
              'blocked': [], 'unclassified': {}, 'inflated': {}, 'dry_run': not apply}
    now = time.time()
    for src, cwd in desktop_sources(projects, since):
        sid = src.stem
        report['sessions'] += 1
        msgs, unknown = audit_session(src)
        if unknown:
            report['unclassified'][sid] = unknown[:5]
        if len(msgs) > own_entries(src):
            report['inflated'][sid] = {'parsed': len(msgs), 'entries': own_entries(src)}
        while msgs and msgs[0][0] != 'user':
            msgs.pop(0)
        if not any(r == 'user' for r, _, _ in msgs) or not any(r == 'assistant' for r, _, _ in msgs):
            continue
        old = rollouts.get(sid)
        meta = json.loads(open(old, encoding='utf-8').readline())['payload'] if old else {}
        host = meta.get('originator') or 'claude-desktop'
        rows, _ = dr.build_rows(sid, meta.get('cwd') or cwd or '', msgs, host=host)
        data = ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in rows).encode()
        if old and old.read_bytes() == data:
            report['unchanged'] += 1
            continue
        if now - src.stat().st_mtime < quiet_seconds:
            report['deferred_active'] += 1      # the live hook owns sessions that are still moving
            continue
        if old:
            fresh = ' '.join(' '.join(r['payload']['content'][0]['text'] for r in rows
                                      if r['type'] == 'response_item' and r['payload']['role'] == 'user').split())
            # line by line: a replay may have glued two separate messages into one entry
            lost = [line[:60] for u in stored_users(old) if not _norm(HOST_TEXT.sub(' ', u)).startswith(COMPACT_SUMMARY_PREFIXES) for line in residue_lines(u) if line[:30] not in fresh]
            if lost:
                report['blocked'].append({'session_id': sid, 'would_lose': lost[:3]})
                continue
        if apply:
            if old:
                dst = backup_root / old.relative_to(dr.ROOT)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    shutil.copy2(old, dst)
            dr.write_rollout(sid, str(src), meta.get('cwd') or cwd, force=True, host=host)
        report['rewritten' if old else 'created'] += 1
    report['status'] = 'attention' if report['unclassified'] or report['blocked'] or report['inflated'] else 'ok'
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--projects', default=str(Path.home() / '.claude' / 'projects'))
    ap.add_argument('--since', default='2026-10-08')
    ap.add_argument('--state', default=str(Path.home() / '.evolving-profile' / 'state' / 'transcript-fidelity.json'))
    ap.add_argument('--backup-root', default=str(Path.home() / '.evolving-profile' / 'backups' / 'rollouts-fidelity-audit'))
    ap.add_argument('--quiet-seconds', type=int, default=dr.SETTLE)
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    report = run(Path(a.projects), a.since, not a.dry_run, Path(a.backup_root), a.quiet_seconds)
    if not a.dry_run:
        state = Path(a.state); state.parent.mkdir(parents=True, exist_ok=True)
        tmp = state.with_suffix('.tmp'); tmp.write_text(json.dumps(report, ensure_ascii=False, indent=1)); tmp.replace(state)
    print(json.dumps({k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in report.items()}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
