"""SQLite row store of the scenario index: import, scoped writes, coexistence with old JSON writers, rollback."""
import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lib import context_index_store as store
from lib import context_summary as cs
from lib.scope_hypotheses import search_contexts

MODE = store.MODE_ENV


def session(sid, **extra):
    return {'session_id': sid, 'context_id': 'session:' + sid, 'context_type': 'session', 'project_key': 'p1', 'title': '标题 ' + sid,
            'status': 'model_reviewed', 'updated_at': '2026-12-01T00:00:00+00:00', 'source_stat_revision': 'r-' + sid,
            'summary': {'compact': '预算方案 ' + sid, 'full': 'F' * 50}, 'episodes': [
                {'episode_id': 'e1', 'title': '第一段', 'summary': {'compact': '接口联调' + '长' * 900, 'full': 'x'}, 'message_ids': ['m']}], **extra}


def project(key='p1', **extra):
    return {'project_key': key, 'context_id': 'project:' + key, 'context_type': 'project', 'identity_status': 'verified_project',
            'session_ids': ['a', 'b'], 'summary': {}, 'updated_at': '2026-12-01T00:00:00+00:00', **extra}


def document(*sessions, **extra):
    return {**cs._index_metadata(), 'status': 'ready', 'updated_at': '2026-12-01T00:00:00+00:00', 'custom': {'keep': 1},
            'sessions': list(sessions), 'projects': [project()], **extra}


@pytest.fixture
def index(tmp_path, monkeypatch):
    monkeypatch.delenv(MODE, raising=False)
    path = tmp_path / 'context-index.json'
    path.write_text(json.dumps(document(session('a'), session('b'), session('c')), ensure_ascii=False), encoding='utf-8')
    return path


def set_status(sid, value):
    def transform(value_index):
        for row in value_index['sessions']:
            if row['session_id'] == sid:
                row.update(status=value, updated_at='2026-12-05T00:00:00+00:00')
        return value_index
    return transform


def by_id(path, **scope):
    return {row['session_id']: row for row in cs.read_context_index(path, **scope)['sessions']}


def test_reading_never_migrates_and_first_write_imports_everything(index):
    original = index.read_bytes()
    before = cs.read_context_index(index)
    assert not store.store_path(index).exists()
    receipt = cs.update_context_index(index, set_status('b', 'changed'), session_ids=['b'])
    assert receipt['changed'] == 1 and receipt['session_count'] == 3
    after = cs.read_context_index(index)
    assert after['custom'] == {'keep': 1}
    assert [r['session_id'] for r in after['sessions']] == ['a', 'b', 'c'] and after['projects'] == before['projects']
    assert after['sessions'][0] == before['sessions'][0] and after['sessions'][1]['status'] == 'changed'
    assert index.read_bytes() == original                       # the JSON stays exactly as it was
    assert store.status(index)['imported']['verified'] is True
    assert store.store_path(index).stat().st_mode & 0o777 == 0o600


def test_scoped_update_sees_and_touches_only_its_rows(index):
    cs.migrate_context_index(index)
    seen = {}
    def transform(value):
        seen.update(sessions=[r['session_id'] for r in value['sessions']], projects=len(value['projects']))
        value['sessions'][0]['status'] = 'new'
        return value
    cs.update_context_index(index, transform, session_ids=['b'])
    assert seen == {'sessions': ['b'], 'projects': 0}
    assert {k: r['status'] for k, r in by_id(index).items()} == {'a': 'model_reviewed', 'b': 'new', 'c': 'model_reviewed'}
    assert len(cs.read_context_index(index)['projects']) == 1


def test_scoped_update_cannot_replace_a_row_it_did_not_load(index):
    cs.migrate_context_index(index)
    with pytest.raises(ValueError, match='out_of_scope'):
        cs.update_context_index(index, lambda v: {**v, 'sessions': v['sessions'] + [session('c')]}, session_ids=['b'])
    cs.update_context_index(index, lambda v: {**v, 'sessions': v['sessions'] + [session('new')]}, session_ids=['new'])
    assert list(by_id(index)) == ['a', 'b', 'c', 'new']


def test_rejecting_transform_changes_nothing(index):
    cs.migrate_context_index(index)
    before, revision = cs.read_context_index(index), store.revision(index)
    def reject(value):
        value['sessions'][0]['status'] = 'half done'
        raise ValueError('scenario_source_changed')
    with pytest.raises(ValueError, match='scenario_source_changed'):
        cs.update_context_index(index, reject, session_ids=['a'])
    assert cs.read_context_index(index) == before and store.revision(index) == revision
    cs.update_context_index(index, lambda v: v, session_ids=['a'])
    assert store.revision(index) == revision                    # nothing differed, so nothing was written


def test_whole_update_keeps_order_deletes_and_moves(index):
    def transform(value):
        a, b, c = value['sessions']
        return {**value, 'sessions': [b, c, session('d'), {**a, 'status': 'moved'}]}
    cs.update_context_index(index, transform)
    rows = cs.read_context_index(index)['sessions']
    assert [r['session_id'] for r in rows] == ['b', 'c', 'd', 'a'] and rows[3]['status'] == 'moved'
    cs.update_context_index(index, lambda v: {**v, 'sessions': [r for r in v['sessions'] if r['session_id'] != 'c']})
    assert list(by_id(index)) == ['b', 'd', 'a']


def test_nested_history_is_cut_to_one_level_on_import_and_update(index):
    deep = session('deep')
    for n in range(4):
        deep = session('deep', n=n, previous_reviewed_summary=deep)
    index.write_text(json.dumps(document(deep)), encoding='utf-8')
    cs.migrate_context_index(index)
    assert 'previous_reviewed_summary' not in by_id(index)['deep']['previous_reviewed_summary']
    cs.update_context_index(index, lambda v: {**v, 'sessions': [deep]}, session_ids=['deep'])
    assert by_id(index)['deep']['previous_reviewed_summary']['n'] == 2


def test_failed_verification_leaves_the_json_in_charge_and_can_be_retried(index, monkeypatch):
    real = store._insert
    monkeypatch.setattr(store, '_insert', lambda db, kind, seq, row, text, sha=None:
                        real(db, kind, seq, row, text.replace('标题 b', '标题 ?'), sha))
    with pytest.raises(ValueError, match='verification_failed'):
        cs.migrate_context_index(index)
    assert store.authority(index) is None and len(by_id(index)) == 3
    monkeypatch.undo(); monkeypatch.delenv(MODE, raising=False)
    assert cs.migrate_context_index(index)['sessions'] == 3
    assert cs.migrate_context_index(index)['revision'] == 1     # repeating it does nothing


def test_killed_import_is_repeated_from_the_start(index):
    code = ('import os,sys\nfrom lib import context_index_store as store, context_summary as cs\nreal=store._insert;n=[0]\n'
            'def insert(*a,**k):\n    n[0]+=1\n    real(*a,**k)\n    if n[0]==2: os._exit(9)\n'
            'store._insert=insert\ncs.migrate_context_index(sys.argv[1])')
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).parent)}
    assert subprocess.run([sys.executable, '-c', code, str(index)], env=env).returncode == 9
    assert store.authority(index) is None and len(by_id(index)) == 3
    assert cs.migrate_context_index(index)['sessions'] == 3


def test_invalid_json_is_not_replaced_by_an_empty_store(index):
    index.write_text('{broken', encoding='utf-8')
    with pytest.raises(ValueError, match='unavailable_for_update'):
        cs.update_context_index(index, lambda v: v, session_ids=['a'])
    assert index.read_text() == '{broken' and store.authority(index) is None


def test_damaged_store_is_reported_instead_of_serving_the_old_json(index):
    cs.migrate_context_index(index)
    store.store_path(index).write_bytes(b'not a database' * 500)
    assert cs.read_context_index(index)['status'] == 'unavailable_invalid_index'
    with pytest.raises(sqlite3.DatabaseError):
        cs.update_context_index(index, lambda v: v, session_ids=['a'])


def test_rows_an_old_program_writes_to_the_json_are_merged(index):
    cs.migrate_context_index(index)
    cs.update_context_index(index, set_status('b', 'store-only'), session_ids=['b'])
    cs.update_context_index(index, set_status('c', 'store-later'), session_ids=['c'])
    old = json.loads(index.read_text(encoding='utf-8'))
    old['sessions'][0].update(status='json-only')
    old['sessions'][2].update(status='json-earlier', updated_at='2026-12-03T00:00:00+00:00')
    old['sessions'].append(session('late'))
    index.write_text(json.dumps(old, ensure_ascii=False), encoding='utf-8')
    assert store.status(index)['json_written_since'] is True
    cs.update_context_index(index, lambda v: v, session_ids=['b'])
    rows = by_id(index)
    assert {k: r['status'] for k, r in rows.items()} == {
        'a': 'json-only', 'b': 'store-only', 'c': 'store-later', 'late': 'model_reviewed'}
    report = store.status(index)
    assert report['merged']['taken'] == 1 and report['merged']['added'] == 1 and report['conflicts'] == 1
    with sqlite3.connect(store.store_path(index)) as db:
        kept, lost = db.execute('SELECT kept,discarded FROM conflicts').fetchone()
    assert kept == 'sqlite' and json.loads(lost)['status'] == 'json-earlier'    # nothing is thrown away
    revision = store.revision(index)
    cs.update_context_index(index, lambda v: v, session_ids=['b'])
    assert store.revision(index) == revision                    # the same JSON is not merged twice


def test_rollback_and_return_lose_nothing(index, monkeypatch):
    original = index.read_bytes()
    cs.update_context_index(index, set_status('a', 'in-store'), session_ids=['a'])
    receipt = cs.rollback_context_index(index)
    assert Path(receipt['original_kept_as']).read_bytes() == original
    assert json.loads(index.read_text(encoding='utf-8')) == cs.read_context_index(index)
    assert json.loads(index.read_text(encoding='utf-8'))['sessions'][0]['status'] == 'in-store'
    cs.update_context_index(index, set_status('b', 'in-json'), session_ids=['b'])    # stays JSON until migrate is run
    assert store.authority(index) == 'json' and json.loads(index.read_text(encoding='utf-8'))['sessions'][1]['status'] == 'in-json'
    cs.migrate_context_index(index)
    assert store.authority(index) == 'sqlite'
    assert [r['status'] for r in cs.read_context_index(index)['sessions']] == ['in-store', 'in-json', 'model_reviewed']


def test_switch_moves_the_truth_with_the_first_write_and_readers_follow(index, monkeypatch):
    cs.update_context_index(index, set_status('a', 'one'), session_ids=['a'])
    monkeypatch.setenv(MODE, 'json')
    assert by_id(index)['a']['status'] == 'one'                 # reader follows the data, not its own switch
    cs.update_context_index(index, set_status('b', 'two'), session_ids=['b'])
    assert store.authority(index) == 'json'
    assert [r['status'] for r in json.loads(index.read_text(encoding='utf-8'))['sessions']] == ['one', 'two', 'model_reviewed']
    monkeypatch.setenv(MODE, 'sqlite')
    cs.update_context_index(index, set_status('c', 'three'), session_ids=['c'])
    assert store.authority(index) == 'sqlite' and [r['status'] for r in cs.read_context_index(index)['sessions']] == ['one', 'two', 'three']


def test_json_switch_from_the_start_never_creates_a_store(index, monkeypatch):
    monkeypatch.setenv(MODE, 'json')
    cs.update_context_index(index, set_status('a', 'x'), session_ids=['a'])
    cs.write_context_index(index, [session('z')], [])
    assert not store.store_path(index).exists() and list(by_id(index)) == ['z']


def test_search_on_the_projection_equals_search_on_full_rows(index):
    cs.migrate_context_index(index)
    full, small = cs.read_context_index(index), cs.read_context_index(index, navigation=True)
    assert 'full' not in small['sessions'][0]['summary'] and len(json.dumps(small)) < len(json.dumps(full))
    for query in ('预算方案', '接口联调', '标题 b', '没有的词'):
        assert search_contexts(small, query) == search_contexts(full, query)


def test_projection_is_ignored_then_rebuilt_when_its_version_changes(index, monkeypatch):
    cs.migrate_context_index(index)
    monkeypatch.setattr(store, 'NAV_VERSION', 'next')
    assert cs.read_context_index(index, navigation=True)['sessions'][0]['summary']['full']
    cs.update_context_index(index, lambda v: v, session_ids=['a'])
    assert 'full' not in cs.read_context_index(index, navigation=True)['sessions'][0]['summary']


def test_scopes_by_project_and_context_id(index):
    cs.migrate_context_index(index)
    assert list(by_id(index, session_ids=['session:b'])) == ['b']
    assert list(by_id(index, sessions_in_projects=['p1'])) == ['a', 'b', 'c']
    assert list(by_id(index, session_ids=[''], project_keys=[''])) == []
    only_projects = cs.read_context_index(index, project_keys='*')
    assert only_projects['sessions'] == [] and len(only_projects['projects']) == 1
    assert cs.context_session_revisions(index) == {'a': 'r-a', 'b': 'r-b', 'c': 'r-c'}


def test_cache_follows_the_change_counter(index):
    cs.clear_context_index_cache()
    cs.migrate_context_index(index)
    first = cs.read_context_index_cached(index)
    assert cs.read_context_index_cached(index) is first
    cs.update_context_index(index, set_status('a', 'x'), session_ids=['a'])
    assert cs.read_context_index_cached(index)['sessions'][0]['status'] == 'x'


def test_threads_and_processes_updating_different_rows_lose_nothing(index):
    code = ('import sys\nfrom lib.context_summary import update_context_index as u\n'
            'for i in range(10):\n    k=sys.argv[2]+str(i)\n'
            '    u(sys.argv[1],lambda v:{**v,"sessions":v["sessions"]+[{"session_id":k}]},session_ids=[k])')
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).parent)}
    children = [subprocess.Popen([sys.executable, '-c', code, str(index), name], env=env) for name in ('x', 'y')]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: cs.update_context_index(
            index, lambda v: {**v, 'sessions': v['sessions'] + [{'session_id': f't{i}'}]}, session_ids=[f't{i}']), range(20)))
    assert [child.wait() for child in children] == [0, 0]
    assert len(by_id(index)) == 3 + 20 + 20


def test_lone_surrogate_text_can_be_stored(index):
    cs.update_context_index(index, lambda v: {**v, 'sessions': [session('a', title='bad \ud83d tail')]}, session_ids=['a'])
    assert by_id(index)['a']['title'] == 'bad \ud83d tail'


def test_command_exports_without_switching(index, tmp_path):
    script = Path(__file__).with_name('context-index-store.py')
    def run(*args):
        result = subprocess.run([sys.executable, str(script), *args, '--index', str(index)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)
    assert run('status')['state'] == 'not_migrated'
    assert run('migrate')['authority'] == 'sqlite'
    run('export', '--output', str(tmp_path / 'copy.json'))
    assert json.loads((tmp_path / 'copy.json').read_text(encoding='utf-8')) == cs.read_context_index(index)
    assert run('rollback')['switched'] and run('status')['authority'] == 'json'
