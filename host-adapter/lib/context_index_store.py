"""Row store for the scenario/session summary index (``context-index.sqlite``).

The index used to be one JSON document. Changing one session meant parsing and rewriting all of it
(12-21: 62 MB, several times per background job, ~760 MB peak). Here each session and project is one
SQLite row holding its JSON, so a change writes one row and a lookup reads one row.

Which file is the truth is recorded inside the store (``authority``), not guessed from settings:
readers follow it, so a process started with another environment never reads the wrong copy. The old
``context-index.json`` stays on disk untouched after the import. If a process still running the old
code writes it later, the next writer here notices (file identity changed) and merges row by row.

Writers must hold ``context_summary.context_index_lock(index_path)``: the old code takes the same
lock, which is what makes the import and the merge safe while both versions are around.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .scope_hypotheses import EPISODE_SEARCH_CHARS

MODE_ENV = 'EVOLVING_PROFILE_CONTEXT_INDEX_STORE'
KINDS = {'sessions': 'session_id', 'projects': 'project_key'}
COLUMNS = {
    'sessions': ('session_id', 'context_id', 'project_key', 'bank_id', 'status', 'source_stat_revision', 'updated_at'),
    'projects': ('project_key', 'context_id', 'bank_id', 'status', 'identity_status', 'updated_at'),
}
ALL = '*'
# Rows carry a small projection for search and locating. Its version includes the search clip length,
# so raising that constant makes readers use the full rows until a writer has rebuilt the projection.
NAV_VERSION = f'1:{EPISODE_SEARCH_CHARS}'
NAV_KEYS = ('title', 'project_key', 'session_id', 'context_id', 'context_type', 'status', 'error_code', 'identity_status',
            'updated_at', 'source_ids', 'source_revision', 'bank_id')
BUSY_SECONDS = 30


def store_path(index_path) -> Path:
    path = Path(index_path).expanduser()
    return path if path.suffix == '.sqlite' else path.with_suffix('.sqlite')


def json_path(index_path) -> Path:
    path = Path(index_path).expanduser()
    return path.with_suffix('.json') if path.suffix == '.sqlite' else path


def requested_mode():
    """``json`` or ``sqlite`` when the switch is set; None follows what the store itself records."""
    value = str(os.environ.get(MODE_ENV) or '').strip().casefold()
    return value if value in {'json', 'sqlite'} else None


def _now():
    return datetime.now(timezone.utc).isoformat()


def _dumps(value):
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode('utf-8')
    except UnicodeEncodeError:   # a lone surrogate copied from a transcript; SQLite text must be valid UTF-8
        text = json.dumps(value)
    return text


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _fingerprint(path):
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns, info.st_ino]


def _navigation(row):
    """What search and the scenario locators read, nothing else (see scope_hypotheses.row_search_text)."""
    if not isinstance(row, dict):
        return row
    result = {key: row[key] for key in NAV_KEYS if key in row}
    if 'summary' in row:
        summary = row['summary']
        result['summary'] = {key: summary[key] for key in ('compact',) if key in summary} if isinstance(summary, dict) else summary
    if isinstance(row.get('episodes'), list):
        result['episodes'] = []
        for episode in row['episodes']:
            if not isinstance(episode, dict):
                continue
            summary = episode.get('summary')
            compact = summary.get('compact') if isinstance(summary, dict) else None
            result['episodes'].append({'episode_id': episode.get('episode_id'), 'title': episode.get('title'),
                                       'summary': {'compact': str(compact or '')[:EPISODE_SEARCH_CHARS]}})
    return result


# ------------------------------------------------------------------------------------ connections

@contextmanager
def _reading(path):
    # Not mode=ro: a read-only connection cannot clean up after itself and would leave -wal/-shm files behind.
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rw', uri=True, timeout=BUSY_SECONDS, isolation_level=None)
    try:
        db.execute('PRAGMA query_only=1')
        db.execute('BEGIN')      # one snapshot for authority, metadata and rows
        yield db
    finally:
        db.close()


@contextmanager
def _writing(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError('context_index_store_unsafe_path')
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))   # summaries are private, like the JSON was
    db = sqlite3.connect(path, timeout=BUSY_SECONDS, isolation_level=None)
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        try:
            yield db
        except BaseException:
            db.execute('ROLLBACK')
            raise
        db.execute('COMMIT')
    finally:
        db.close()


def _create(db):
    for kind, columns in COLUMNS.items():
        db.execute(f"CREATE TABLE IF NOT EXISTS {kind}(seq INTEGER PRIMARY KEY," + ','.join(f'{c} TEXT' for c in columns)
                   + ',base_sha TEXT,nav TEXT NOT NULL,data TEXT NOT NULL)')
        for column in ('session_id', 'project_key', 'context_id'):
            if column in columns:
                db.execute(f'CREATE INDEX IF NOT EXISTS {kind}_{column} ON {kind}({column})')
    db.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS store(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS conflicts(id INTEGER PRIMARY KEY,at TEXT,kind TEXT,key TEXT,kept TEXT,
        discarded TEXT NOT NULL)''')
    if _get(db, 'store_id') is None:
        _set(db, store_id=uuid.uuid4().hex, revision=0)


def _get(db, key):
    try:
        row = db.execute('SELECT value FROM store WHERE key=?', (key,)).fetchone()
    except sqlite3.OperationalError as error:
        if 'no such table' in str(error):   # created but never filled: an interrupted first import
            return None
        raise
    return json.loads(row[0]) if row else None


def _set(db, **values):
    db.executemany('INSERT OR REPLACE INTO store VALUES(?,?)', [(k, json.dumps(v)) for k, v in values.items()])


def authority(index_path):
    """``sqlite``, ``json`` or None (no usable store). A damaged store raises: the JSON may be old by now."""
    path = store_path(index_path)
    if not path.is_file():
        return None
    with _reading(path) as db:
        return _get(db, 'authority')


def revision(index_path):
    """(store id, change counter); changes exactly when the content does."""
    with _reading(store_path(index_path)) as db:
        return _get(db, 'store_id'), _get(db, 'revision')


# ------------------------------------------------------------------------------------------ reads

def _where(kind, keys, in_projects=None):
    """SQL filters for one kind; a key may be the row's own id or its context id. None = nothing asked."""
    if keys == ALL:
        return [('', ())]
    filters = []
    for column, wanted in ((KINDS[kind], keys), ('context_id', keys), ('project_key', in_projects)):
        wanted = sorted({str(k) for k in wanted or () if k not in (None, '')})
        for start in range(0, len(wanted), 500):
            part = wanted[start:start + 500]
            filters.append((f" WHERE {column} IN ({','.join('?' * len(part))})", tuple(part)))
    return filters


def _rows(db, kind, keys, in_projects=None, column='data'):
    found = {}
    for where, values in _where(kind, keys, in_projects):
        for seq, key, text in db.execute(f'SELECT seq,{KINDS[kind]},{column} FROM {kind}{where} ORDER BY seq', values):
            found[seq] = (seq, key, text)
    return [found[seq] for seq in sorted(found)]


def _scope(session_ids, project_keys, in_projects):
    if session_ids is None and project_keys is None and in_projects is None:
        return ALL, ALL, None
    return session_ids, project_keys, in_projects


def _meta(db):
    return {key: json.loads(value) for key, value in db.execute('SELECT key,value FROM meta')}


def read(index_path, *, session_ids=None, project_keys=None, sessions_in_projects=None, navigation=False):
    """The index as one dictionary, holding only the rows asked for; None when the JSON is the truth."""
    session_ids, project_keys, in_projects = _scope(session_ids, project_keys, sessions_in_projects)
    with _reading(store_path(index_path)) as db:
        if _get(db, 'authority') != 'sqlite':
            return None
        column = 'nav' if navigation and _get(db, 'nav_version') == NAV_VERSION else 'data'
        return {**_meta(db),
                'sessions': [json.loads(r[2]) for r in _rows(db, 'sessions', session_ids, in_projects, column)],
                'projects': [json.loads(r[2]) for r in _rows(db, 'projects', project_keys, None, column)]}


def session_revisions(index_path):
    with _reading(store_path(index_path)) as db:
        if _get(db, 'authority') != 'sqlite':
            return None
        return dict(db.execute('SELECT session_id,source_stat_revision FROM sessions'))


# ----------------------------------------------------------------------------------------- writes

def _values(kind, row, text):
    get = row.get if isinstance(row, dict) else lambda _key: None
    return tuple(v if isinstance(v := get(c), str) else None for c in COLUMNS[kind]) + (_dumps(_navigation(row)), text)


def _insert(db, kind, seq, row, text, base_sha=None):
    names = COLUMNS[kind] + ('nav', 'data', 'seq', 'base_sha')
    db.execute(f"INSERT INTO {kind}({','.join(names)}) VALUES({','.join('?' * len(names))})",
               (*_values(kind, row, text), seq, base_sha))


def _update(db, kind, seq, row, text):
    names = COLUMNS[kind] + ('nav', 'data')
    db.execute(f"UPDATE {kind} SET {','.join(n + '=?' for n in names)} WHERE seq=?", (*_values(kind, row, text), seq))


def _top(db, kind):
    return db.execute(f'SELECT coalesce(max(seq),0) FROM {kind}').fetchone()[0]


def _write_kind(db, kind, old, new, *, whole):
    """Store ``new`` in place of the loaded rows ``old`` and touch only the rows that differ."""
    waiting = defaultdict(deque)
    for seq, key, text in old:
        waiting[key].append((seq, text))
    top, last, changed = _top(db, kind), 0, 0
    for row in new:
        text = _dumps(row)
        key = row.get(KINDS[kind]) if isinstance(row, dict) else None
        key = key if isinstance(key, str) else None
        if waiting[key]:
            seq, before = waiting[key].popleft()
            if whole and seq < last:      # the caller moved this row: keep its order, not its place
                top += 1
                db.execute(f'UPDATE {kind} SET seq=? WHERE seq=?', (top, seq))
                seq = top; changed += 1
            if text != before:
                _update(db, kind, seq, row, text); changed += 1
            last = max(last, seq)
            continue
        if not whole and key is not None and db.execute(f'SELECT 1 FROM {kind} WHERE {KINDS[kind]}=?', (key,)).fetchone():
            # The caller did not load this row, so it cannot know what it would be replacing.
            raise ValueError('context_index_update_out_of_scope')
        top += 1
        _insert(db, kind, top, row, text)
        last = top; changed += 1
    for rows in waiting.values():
        for seq, _ in rows:
            db.execute(f'DELETE FROM {kind} WHERE seq=?', (seq,)); changed += 1
    return changed


def _write_meta(db, payload):
    new = {k: _dumps(v) for k, v in payload.items() if k not in KINDS and k != 'updated_at'}
    old = dict(db.execute("SELECT key,value FROM meta WHERE key!='updated_at'"))
    if new == old:
        return 0
    db.executemany('INSERT OR REPLACE INTO meta VALUES(?,?)', [(k, v) for k, v in new.items() if old.get(k) != v])
    db.executemany('DELETE FROM meta WHERE key=?', [(k,) for k in old if k not in new])
    return 1


def _changed(db):
    db.execute("INSERT OR REPLACE INTO meta VALUES('updated_at',?)", (_dumps(_now()),))
    _set(db, revision=(_get(db, 'revision') or 0) + 1)


def _refresh_navigation(db):
    if _get(db, 'nav_version') == NAV_VERSION:
        return
    for kind in KINDS:
        for (seq,) in db.execute(f'SELECT seq FROM {kind}').fetchall():
            row = json.loads(db.execute(f'SELECT data FROM {kind} WHERE seq=?', (seq,)).fetchone()[0])
            db.execute(f'UPDATE {kind} SET nav=? WHERE seq=?', (_dumps(_navigation(row)), seq))
    _set(db, nav_version=NAV_VERSION)


def _receipt(db, index_path, changed):
    return {'ok': True, 'path': str(json_path(index_path)), 'store': str(store_path(index_path)), 'changed': changed,
            **{f'{kind[:-1]}_count': db.execute(f'SELECT count(*) FROM {kind}').fetchone()[0] for kind in KINDS}}


def update(index_path, transform, *, constants, normalise=lambda row: row, session_ids=None, project_keys=None):
    """Load the asked rows, let ``transform`` change them, write back the ones that differ, all in one transaction."""
    whole = session_ids is None and project_keys is None
    session_ids, project_keys, _ = _scope(session_ids, project_keys, None)
    with _writing(store_path(index_path)) as db:
        _create(db)
        _refresh_navigation(db)
        old = {'sessions': _rows(db, 'sessions', session_ids), 'projects': _rows(db, 'projects', project_keys)}
        index = {'status': 'ready', **constants, **_meta(db),
                 **{kind: [json.loads(text) for _, _, text in rows] for kind, rows in old.items()}}
        value = transform(index)
        if not isinstance(value, dict) or not all(isinstance(value.get(kind), list) for kind in KINDS):
            raise ValueError('context_index_update_invalid')
        value['sessions'] = [normalise(row) for row in value['sessions']]
        changed = sum(_write_kind(db, kind, old[kind], value[kind], whole=whole) for kind in KINDS)
        changed += _write_meta(db, {**value, **constants})
        if changed:
            _changed(db)
        _set(db, authority='sqlite')
        return _receipt(db, index_path, changed)


def replace(index_path, sessions, projects, metadata):
    """Explicit rebuild: these rows and nothing else. The old JSON is not read, only left in place."""
    with _writing(store_path(index_path)) as db:
        _create(db)
        changed = sum(_write_kind(db, kind, _rows(db, kind, ALL), rows, whole=True)
                      for kind, rows in (('sessions', sessions), ('projects', projects)))
        _write_meta(db, metadata)
        _changed(db)
        _set(db, authority='sqlite', nav_version=NAV_VERSION, json_file=_fingerprint(json_path(index_path)))
        return _receipt(db, index_path, changed)


# ------------------------------------------------------------- JSON import, late JSON writes, export

def _import(db, payload, normalise, fingerprint):
    _create(db)
    for kind in KINDS:
        db.execute(f'DELETE FROM {kind}')
        for seq, row in enumerate(payload[kind], 1):
            row = normalise(row) if kind == 'sessions' else row
            text = _dumps(row)
            _insert(db, kind, seq, row, text, _sha(text))
    db.execute('DELETE FROM meta')
    db.executemany('INSERT INTO meta VALUES(?,?)', [(k, _dumps(v)) for k, v in payload.items() if k not in KINDS])
    # Read every row back before the commit: the JSON stops being the truth only if nothing was lost.
    for kind in KINDS:
        stored = db.execute(f'SELECT data FROM {kind} ORDER BY seq')
        for row in payload[kind]:
            row, text = normalise(row) if kind == 'sessions' else row, stored.fetchone()
            if text is None or (json.loads(text[0]) != row and text[0] != _dumps(row)):
                raise ValueError('context_index_import_verification_failed')
        if stored.fetchone() is not None:
            raise ValueError('context_index_import_verification_failed')
    report = {'at': _now(), 'verified': True, **{kind: len(payload[kind]) for kind in KINDS}}
    _set(db, authority='sqlite', nav_version=NAV_VERSION, json_file=fingerprint, imported=report,
         revision=(_get(db, 'revision') or 0) + 1)


def _time(row):
    try:
        value = datetime.fromisoformat(str(row.get('updated_at')).replace('Z', '+00:00'))
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError, ValueError):
        return 0.0


def _merge(db, payload, normalise, fingerprint):
    """Take what another program wrote to the JSON since the last import/export.

    ``base_sha`` is each row as both files last agreed on it, so it tells which side changed. Changed on both
    sides: the later ``updated_at`` stays and the other version is kept in ``conflicts``. A row missing from the
    JSON is not a deletion, the old writer may never have seen it.
    """
    _create(db)
    _refresh_navigation(db)
    report = {'at': _now(), 'taken': 0, 'added': 0, 'conflicts': 0}
    for kind, column in KINDS.items():
        known = {key: (seq, base) for seq, key, base in db.execute(f'SELECT seq,{column},base_sha FROM {kind}')}
        top = _top(db, kind)
        for row in payload[kind]:
            row = normalise(row) if kind == 'sessions' else row
            text = _dumps(row); digest = _sha(text)
            key = row.get(column) if isinstance(row, dict) else None
            if key not in known:
                top += 1; report['added'] += 1
                _insert(db, kind, top, row, text, digest)
                known[key] = (top, digest)
                continue
            seq, base = known[key]
            if base == digest:
                continue
            current = db.execute(f'SELECT data FROM {kind} WHERE seq=?', (seq,)).fetchone()[0]
            if current != text:
                if _sha(current) == base:
                    _update(db, kind, seq, row, text); report['taken'] += 1
                else:
                    json_wins = _time(row) > _time(json.loads(current))
                    db.execute('INSERT INTO conflicts(at,kind,key,kept,discarded) VALUES(?,?,?,?,?)',
                               (report['at'], kind, key, 'json' if json_wins else 'sqlite', current if json_wins else text))
                    if json_wins:
                        _update(db, kind, seq, row, text)
                    report['conflicts'] += 1
            db.execute(f'UPDATE {kind} SET base_sha=? WHERE seq=?', (digest, seq))
    have = _meta(db)
    db.executemany('INSERT INTO meta VALUES(?,?)',
                   [(k, _dumps(v)) for k, v in payload.items() if k not in KINDS and k not in have])
    _set(db, authority='sqlite', json_file=fingerprint, merged=report)
    if report['taken'] or report['added'] or report['conflicts']:
        _changed(db)


def prepare_write(index_path, read_json, normalise, wanted=None):
    """Settle which file the next write goes to: True for the store, False for the JSON.

    ``read_json`` returns the parsed JSON index. The caller holds the index lock.
    """
    source, path = json_path(index_path), store_path(index_path)
    wanted, truth = wanted or requested_mode(), authority(index_path)
    if wanted == 'json' or (wanted is None and truth == 'json'):
        if truth == 'sqlite':
            export_json(index_path, switch=True)
        return False
    fingerprint = _fingerprint(source)
    if fingerprint is None:
        return True                  # a new installation, or the old JSON was removed: nothing to take over
    if truth is not None:
        with _reading(path) as db:
            if truth == 'sqlite' and _get(db, 'json_file') == fingerprint:
                return True
    payload = read_json(source)
    if str(payload.get('status') or '').startswith('unavailable_') or not all(isinstance(payload.get(k), list) for k in KINDS):
        if truth == 'sqlite':        # the store is complete by itself; do not re-read a broken file every time
            with _writing(path) as db:
                _set(db, json_file=fingerprint, merged={'at': _now(), 'skipped': 'json_unreadable'})
            return True
        raise ValueError('context_index_unavailable_for_update')
    with _writing(path) as db:
        (_import if truth is None else _merge)(db, payload, normalise, fingerprint)
    return True


def _stream_json(db, handle):
    meta = _dumps(_meta(db))
    handle.write(meta[:-1] + (', ' if meta != '{}' else ''))
    for position, kind in enumerate(KINDS):
        handle.write((', ' if position else '') + f'"{kind}": [')
        for number, (text,) in enumerate(db.execute(f'SELECT data FROM {kind} ORDER BY seq')):
            handle.write((', ' if number else '') + text)
        handle.write(']')
    handle.write('}\n')


def _atomic_export(db, target):
    fd, temporary = tempfile.mkstemp(prefix=target.name + '.', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            _stream_json(db, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def export_json(index_path, output=None, *, switch=False):
    """Write the store as the old JSON document. ``switch`` also makes that JSON the truth (rollback).

    The JSON is complete on disk before the store gives up authority, so an interruption in between loses
    nothing. A JSON that is not our own earlier export is kept under another name first.
    """
    target = Path(output).expanduser() if output else json_path(index_path)
    if not switch:
        if target.resolve() == json_path(index_path).resolve():
            raise ValueError('context_index_export_needs_another_path_or_switch')
        with _reading(store_path(index_path)) as db:
            _atomic_export(db, target)
        return {'ok': True, 'path': str(target), 'switched': False}
    kept = None
    with _writing(store_path(index_path)) as db:
        if target.exists() and _get(db, 'exported_file') != _fingerprint(target):
            kept = target.with_name(f"{target.name}.pre-rollback-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}")
            os.link(target, kept)
        _atomic_export(db, target)
        for kind in KINDS:
            for seq, text in _each(db, kind):
                db.execute(f'UPDATE {kind} SET base_sha=? WHERE seq=?', (_sha(text), seq))
        fingerprint = _fingerprint(target)
        _set(db, authority='json', json_file=fingerprint, exported_file=fingerprint, exported_at=_now())
    return {'ok': True, 'path': str(target), 'switched': True, 'original_kept_as': str(kept) if kept else None}


def _each(db, kind):
    for (seq,) in db.execute(f'SELECT seq FROM {kind}').fetchall():
        yield seq, db.execute(f'SELECT data FROM {kind} WHERE seq=?', (seq,)).fetchone()[0]


def backup(index_path, target):
    """Consistent copy of the store; the file alone may lack what is still in the write-ahead log."""
    source = sqlite3.connect(store_path(index_path).resolve().as_uri() + '?mode=rw', uri=True, timeout=BUSY_SECONDS)
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with sqlite3.connect(target) as copy:
            source.backup(copy)
        copy.close()
    finally:
        source.close()
    return str(target)


def status(index_path):
    path, source = store_path(index_path), json_path(index_path)
    result = {'schema': 'evolving-profile.context-index-store.v1', 'store': str(path), 'json': str(source),
              'json_exists': source.is_file(), 'requested_mode': requested_mode(), 'authority': authority(index_path)}
    if result['authority'] is None:
        return {**result, 'state': 'not_migrated'}
    with _reading(path) as db:
        result.update({key: _get(db, key) for key in ('revision', 'imported', 'merged', 'exported_at')})
        result.update({kind: db.execute(f'SELECT count(*) FROM {kind}').fetchone()[0] for kind in KINDS})
        result['conflicts'] = db.execute('SELECT count(*) FROM conflicts').fetchone()[0]
        result['updated_at'] = _meta(db).get('updated_at')
        result['json_written_since'] = source.is_file() and _get(db, 'json_file') != _fingerprint(source)
    return {**result, 'state': 'ready'}
