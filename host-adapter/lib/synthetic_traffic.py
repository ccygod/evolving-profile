"""Sessions a launcher declared synthetic (evals, hook probes, CI) before the host started.

A script that starts `claude -p` / `codex exec` for testing exports EP_SYNTHETIC_TYPE.
Every child process — the host, its hooks, nested tools and sub-agents — inherits it,
so the mark survives the agent changing folders. The prompt hook records the session
here; retention and scenario summaries read the same registry. Only a short enum and the
session id are stored: no prompt text, no credentials.
"""
from __future__ import annotations

import json
import os
import time

SYNTHETIC_ENV = 'EP_SYNTHETIC_TYPE'
SYNTHETIC_TYPES = frozenset({'eval', 'hook_probe', 'ci_test', 'subagent_probe', 'other'})


def registry_path() -> str:
    state = os.environ.get('EVOLVING_PROFILE_STATE_ROOT') or os.path.join(os.path.expanduser('~'), '.evolving-profile')
    return os.path.join(state, 'audit', 'synthetic-sessions.jsonl')


def declared_type(environ=None) -> str:
    """The synthetic type this process was launched with, or '' for real traffic."""
    value = str((environ if environ is not None else os.environ).get(SYNTHETIC_ENV) or '').strip().casefold()
    if not value or value in {'0', 'false', 'no', 'none', 'real'}:
        return ''
    return value if value in SYNTHETIC_TYPES else 'other'


def register(session_id, synthetic_type, *, cwd='', host='', path=None) -> bool:
    """Record a synthetic session once; returns False when nothing was written."""
    sid = str(session_id or '').strip()
    if not sid or sid == 'unknown' or not synthetic_type:
        return False
    target = path or registry_path()
    if sid in session_ids(target):
        return False
    os.makedirs(os.path.dirname(target), exist_ok=True)
    row = {'session_id': sid, 'synthetic_type': synthetic_type, 'cwd': str(cwd or ''), 'host': str(host or ''),
           'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
    with open(target, 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + '\n')
    return True


def session_ids(path=None) -> set:
    ids = set()
    try:
        with open(path or registry_path(), encoding='utf-8') as handle:
            for line in handle:
                try:
                    sid = (json.loads(line) or {}).get('session_id')
                except ValueError:
                    continue
                if sid:
                    ids.add(str(sid))
    except OSError:
        pass
    return ids
