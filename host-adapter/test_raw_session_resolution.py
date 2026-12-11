"""Raw location failures must distinguish unknown coverage from absence."""
import json
import sqlite3

import pytest

from lib.raw_session_evidence import read_evidence
from lib.session_paths import session_paths


SID = '00000000-0000-4000-8000-000000000071'


def test_compressed_native_source_is_not_reported_missing(tmp_path):
    # The resolver recognizes the format; bytes that do not decode are never "missing".
    root = tmp_path / 'sessions'
    root.mkdir()
    path = root / f'rollout-test-{SID}.jsonl.zst'
    path.write_bytes(b'compressed bytes are not plain JSONL')

    result = session_paths(root, SID)

    # With a decoder present the resolver tries it: unreadable bytes are a decode failure,
    # never "missing"; without one the file is still reported as present but unavailable.
    import shutil
    assert result['status'] == ('source_decode_failed' if shutil.which('zstd') else 'source_compressed_unavailable')
    assert result['paths'] == [path]
    assert result['coverage']['partial'] is True
    assert result['coverage']['source_presence'] == 'compressed_file_present_unverified'


def test_compressed_only_readback_preserves_unknown_turn_coverage(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    (root / f'rollout-test-{SID}.jsonl.zst').write_bytes(b'not decoded')

    result = read_evidence(SID, root, turn_id='requested-turn', cache_root=tmp_path / 'cache')

    import shutil
    assert result['status'] == ('source_decode_failed' if shutil.which('zstd') else 'source_compressed_unavailable')
    assert result['source'] == {}
    assert result['coverage']['partial'] is True
    assert result['coverage']['matched_messages'] is None
    assert result['coverage']['source_presence'] == 'compressed_file_present_unverified'


def test_archive_compressed_source_is_also_unknown_not_missing(tmp_path):
    root = tmp_path / 'sessions'
    archive = tmp_path / 'archived_sessions'
    archive.mkdir()
    path = archive / f'rollout-test-{SID}.jsonl.zst'
    path.write_bytes(b'not decoded')

    result = session_paths(root, SID)

    import shutil
    assert result['status'] == ('source_decode_failed' if shutil.which('zstd') else 'source_compressed_unavailable')
    assert result['paths'] == [path]


def test_compressed_copy_cannot_be_ignored_when_plain_source_exists(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    plain = root / f'rollout-test-{SID}.jsonl'
    plain.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': SID}}) + '\n')
    compressed = root / f'rollout-test-{SID}.jsonl.zst'
    compressed.write_bytes(b'unverified alternate source')

    result = session_paths(root, SID)

    assert result['status'] == 'source_compressed_unavailable'
    assert set(result['paths']) == {plain, compressed}
    assert result['coverage']['source_presence'] == 'compressed_file_present_unverified'


def test_bounded_raw_scan_does_not_claim_requested_turn_is_absent(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    rows = [
        {'type': 'turn_context', 'payload': {'turn_id': 'early'}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                            'content': [{'text': 'Early request'}]}},
        {'type': 'turn_context', 'payload': {'turn_id': 'late'}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                            'content': [{'text': 'Late request'}]}},
    ]
    lines = [(json.dumps(row) + '\n').encode() for row in rows]
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_bytes(b''.join(lines))
    budget = len(lines[0]) + len(lines[1])

    first = read_evidence(SID, root, turn_id='late', cache_root=tmp_path / 'cache',
                          max_scan_bytes=budget)

    assert first['status'] == 'source_scan_incomplete'
    assert first['source']['text'] == ''
    assert first['coverage']['matched_messages'] == 0
    assert first['coverage']['scan_complete'] is False
    assert first['coverage']['partial'] is True
    assert first['coverage']['scanned_bytes'] <= budget
    # Incremental continuation must preserve turn state and eventually reach
    # the requested turn without a full-file scan on either invocation.
    second = read_evidence(SID, root, turn_id='late', cache_root=tmp_path / 'cache',
                           max_scan_bytes=budget)
    assert second['status'] == 'source_read'
    assert 'Late request' in second['source']['text']
    assert 'Early request' not in second['source']['text']
    assert second['coverage']['scan_complete'] is True


def test_oversized_raw_line_is_bounded_and_reported_unknown(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message',
        'role': 'user', 'content': [{'text': 'x' * 4096}]}}) + '\n')

    result = read_evidence(SID, root, turn_id='unknown', cache_root=tmp_path / 'cache',
                           max_line_bytes=256, max_scan_bytes=1024)

    assert result['status'] == 'source_scan_incomplete'
    assert result['coverage']['scan_complete'] is False
    assert result['coverage']['scanned_bytes'] <= 257
    assert result['coverage']['scan_stop_reason'] == 'line_exceeds_budget'


def test_found_messages_still_report_incomplete_source_scan(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    first = (json.dumps({'type': 'response_item', 'payload': {'type': 'message',
        'role': 'user', 'content': [{'text': 'First request'}]}}) + '\n').encode()
    (root / f'rollout-test-{SID}.jsonl').write_bytes(first + first)

    result = read_evidence(SID, root, cache_root=tmp_path / 'cache', max_scan_bytes=len(first))

    assert result['status'] == 'source_read'
    assert result['coverage']['returned_messages'] == 1
    assert result['coverage']['scan_complete'] is False
    assert result['coverage']['partial'] is True


def test_duplicate_comparison_cannot_read_unbounded_sources(tmp_path):
    root = tmp_path / 'sessions'
    archive = tmp_path / 'archived_sessions'
    root.mkdir()
    archive.mkdir()
    raw = (json.dumps({'type': 'session_meta', 'payload': {'id': SID}}) + '\n').encode()
    for directory in (root, archive):
        (directory / f'rollout-test-{SID}.jsonl').write_bytes(raw)

    result = session_paths(root, SID, max_compare_bytes=len(raw))

    assert result['status'] == 'source_comparison_incomplete'
    assert result['coverage']['partial'] is True
    assert result['coverage']['scan_complete'] is False


def test_cached_readback_cannot_bypass_raw_line_budget(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message',
        'role': 'user', 'content': [{'text': 'x' * 1024}]}}) + '\n')
    cache = tmp_path / 'cache'
    assert read_evidence(SID, root, cache_root=cache)['status'] == 'source_read'

    result = read_evidence(SID, root, cache_root=cache, max_line_bytes=256)

    assert result['status'] == 'source_scan_incomplete'
    assert result['source'] == {}
    assert result['coverage']['partial'] is True
    assert result['coverage']['scan_stop_reason'] == 'readback_line_exceeds_budget'
    assert read_evidence(SID, root, cache_root=cache)['status'] == 'source_read'


@pytest.mark.parametrize('bad,reason', [
    (b'not-json\n', 'invalid_json'),
    (b'\xff\n', 'invalid_json'),
    (b'[]\n', 'invalid_record_shape'),
    (b'null\n', 'invalid_record_shape'),
    (b'{"type":"turn_context","payload":[]}\n', 'invalid_record_payload'),
    (b'{"type":"turn_context","payload":null}\n', 'invalid_record_payload'),
    (b'{"type":"turn_context","payload":{"turn_id":17}}\n', 'invalid_turn_id'),
    (b'{"type":"response_item","payload":"broken"}\n', 'invalid_record_payload'),
    (b'{"type":"response_item","payload":{"type":"message","role":"user","content":17}}\n', 'invalid_message_content'),
    (b'{"type":"response_item","payload":{"type":"message","role":"user","content":[null]}}\n', 'invalid_message_content'),
    (b'{"type":"response_item","payload":{"type":"message","role":"user","content":[{"text":17}]}}\n', 'invalid_message_content'),
    (b'{"type":"response_item","payload":{"type":"message","role":[],"content":[]}}\n', 'invalid_message_role'),
    (b'{"type":"response_item","payload":{"type":"message","role":"assistant","phase":[],"content":[]}}\n', 'invalid_message_phase'),
])
def test_unreadable_records_stop_at_same_offset_and_keep_turn_unknown(tmp_path, bad, reason):
    root = tmp_path / 'sessions'
    root.mkdir()
    prefix = (json.dumps({'type': 'session_meta', 'payload': {'id': SID}}) + '\n').encode()
    following = [
        {'type': 'turn_context', 'payload': {'turn_id': 'requested'}},
        {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                                            'content': [{'text': 'Do not jump past corrupt evidence'}]}},
    ]
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_bytes(prefix + bad + b''.join((json.dumps(row) + '\n').encode() for row in following))
    cache = tmp_path / 'cache'

    for _ in range(2):
        result = read_evidence(SID, root, turn_id='requested', cache_root=cache)
        assert result['status'] == 'source_scan_incomplete'
        assert not result['source'].get('text')
        assert result['coverage']['scan_complete'] is False
        assert result['coverage']['partial'] is True
        assert result['coverage']['scan_stop_reason'] == reason
        with sqlite3.connect(cache / (SID + '.sqlite')) as db:
            assert db.execute('SELECT offset FROM checkpoint').fetchone()[0] == len(prefix)


def test_cached_body_is_not_authority_after_original_line_hash_matches(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message',
        'role': 'user', 'content': [{'text': 'Original verified message'}]}}) + '\n')
    cache = tmp_path / 'cache'
    original = read_evidence(SID, root, cache_root=cache)
    with sqlite3.connect(cache / (SID + '.sqlite')) as db:
        db.execute('UPDATE message SET text=?,at=?', ('Invented cached prose', 'Invented cached timestamp'))

    result = read_evidence(SID, root, cache_root=cache)

    assert result['status'] == 'source_read'
    assert 'Original verified message' in result['source']['text']
    assert 'Invented cached prose' not in result['source']['text']
    assert result['source']['locators'] == original['source']['locators']


def test_cached_role_mismatch_fails_closed_and_next_read_recovers(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message',
        'role': 'user', 'content': [{'text': 'Original user statement'}]}}) + '\n')
    cache = tmp_path / 'cache'
    assert read_evidence(SID, root, cache_root=cache)['status'] == 'source_read'
    with sqlite3.connect(cache / (SID + '.sqlite')) as db:
        db.execute('UPDATE message SET role=?', ('assistant',))

    result = read_evidence(SID, root, cache_root=cache)

    assert result['status'] == 'source_changed'
    assert result['source'] == {}
    assert result['coverage']['partial'] is True
    assert result['coverage']['scan_stop_reason'] == 'cache_role_mismatch'
    recovered = read_evidence(SID, root, cache_root=cache)
    assert recovered['status'] == 'source_read'
    assert recovered['source']['locators'][0]['role'] == 'user'


def test_unknown_record_type_remains_ignorable(tmp_path):
    root = tmp_path / 'sessions'
    root.mkdir()
    path = root / f'rollout-test-{SID}.jsonl'
    path.write_text(json.dumps({'type': 'unrelated_native_event', 'payload': 17}) + '\n')

    result = read_evidence(SID, root, turn_id='requested', cache_root=tmp_path / 'cache')

    assert result['status'] == 'source_empty'
    assert result['coverage']['scan_complete'] is True



def test_a_real_compressed_rollout_reads_like_its_plain_text(tmp_path):
    import json, shutil, subprocess
    import pytest
    if not shutil.which('zstd'):
        pytest.skip('zstd not installed')
    from lib.scenario_source import read_session_source
    root = tmp_path / 'sessions'
    root.mkdir()
    rows = [{'type': 'session_meta', 'payload': {'id': SID, 'cwd': '/tmp/p'}}]
    for role, text in (('user', '把端口改到 8443。'), ('assistant', '已改成 8443，测试通过。')):
        rows.append({'type': 'response_item', 'payload': {'type': 'message', 'role': role, 'phase': 'final_answer',
                     'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}]}})
    plain = root / f'rollout-test-{SID}.jsonl'
    plain.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n')
    expected = read_session_source(SID, root, max_chars=60000)
    subprocess.run(['zstd', '-q', '--rm', str(plain)], check=True)
    assert not plain.exists()
    got = read_session_source(SID, root, max_chars=60000)
    assert got['status'] == 'complete'
    assert [(m['role'], m['text'], m['byte_offset'], m['raw_line_sha256']) for m in got['messages']] == \
        [(m['role'], m['text'], m['byte_offset'], m['raw_line_sha256']) for m in expected['messages']]
    assert got['source_revision'] == expected['source_revision']


def test_a_compressed_rollout_is_decoded_once_into_a_private_bounded_cache(tmp_path, monkeypatch):
    import json, os, shutil, stat, subprocess
    import pytest
    if not shutil.which('zstd'):
        pytest.skip('zstd not installed')
    import lib.session_paths as sp
    cache = tmp_path / 'cache'
    monkeypatch.setenv('EVOLVING_PROFILE_SOURCE_CACHE', str(cache))
    root = tmp_path / 'sessions'
    root.mkdir()
    plain = root / f'rollout-test-{SID}.jsonl'
    plain.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': SID}}) + '\n')
    subprocess.run(['zstd', '-q', '--rm', str(plain)], check=True)
    packed = root / f'rollout-test-{SID}.jsonl.zst'
    first = sp.materialized_source(packed)
    calls = []
    monkeypatch.setattr(sp.subprocess, 'run', lambda *a, **k: calls.append(a) or pytest.fail('decoded twice'))
    assert sp.materialized_source(packed) == first and not calls
    assert stat.S_IMODE(os.stat(cache).st_mode) == 0o700 and stat.S_IMODE(os.stat(first).st_mode) == 0o600
    assert not list(cache.glob('*.part'))
    monkeypatch.setattr(sp, 'SOURCE_CACHE_MAX_BYTES', 0)
    other = cache / 'old.jsonl'
    other.write_text('x')
    os.utime(other, (1, 1))
    sp._evict(cache, first)
    assert first.exists() and not other.exists()


def test_a_failed_decode_leaves_no_partial_file(tmp_path, monkeypatch):
    import shutil
    import pytest
    if not shutil.which('zstd'):
        pytest.skip('zstd not installed')
    import lib.session_paths as sp
    cache = tmp_path / 'cache'
    monkeypatch.setenv('EVOLVING_PROFILE_SOURCE_CACHE', str(cache))
    bad = tmp_path / f'rollout-test-{SID}.jsonl.zst'
    bad.write_bytes(b'\x28\xb5\x2f\xfd' + bytes(64))
    with pytest.raises(OSError):
        sp.materialized_source(bad)
    assert list(cache.iterdir()) == []


@pytest.mark.parametrize('relation,expected', [('same', 'ready'), ('continued', 'ready'), ('diverged', 'source_compressed_unavailable')])
def test_a_plain_copy_beside_its_compressed_rollout_is_used_only_when_it_holds_the_same_bytes(tmp_path, relation, expected):
    import json, shutil, subprocess
    if not shutil.which('zstd'):
        pytest.skip('zstd not installed')
    from lib.session_paths import session_paths
    root = tmp_path / 'sessions'
    root.mkdir()
    plain = root / f'rollout-test-{SID}.jsonl'
    first = json.dumps({'type': 'session_meta', 'payload': {'id': SID}}) + '\n'
    plain.write_text(first + json.dumps({'type': 'x', 'n': 1}) + '\n')
    subprocess.run(['zstd', '-q', '-k', str(plain)], check=True)  # Codex reopened it: both copies exist
    if relation == 'continued':
        plain.write_text(plain.read_text() + json.dumps({'type': 'x', 'n': 2}) + '\n')
    if relation == 'diverged':
        plain.write_text(first + json.dumps({'type': 'x', 'n': 9}) + '\n')
    result = session_paths(root, SID)
    assert result['status'] == expected
    if expected == 'ready':
        assert [str(p) for p in result['paths']] == [str(plain)]


def test_the_source_cache_never_eats_into_the_free_disk_floor(tmp_path, monkeypatch):
    import collections, os
    import lib.session_paths as sp
    cache = tmp_path / 'cache'
    cache.mkdir()
    monkeypatch.setenv('EVOLVING_PROFILE_SOURCE_CACHE', str(cache))
    for i, name in enumerate(['a', 'b', 'c']):
        item = cache / f'{name}.jsonl'
        item.write_bytes(b'x' * 100)
        os.utime(item, (i + 1, i + 1))
    usage = collections.namedtuple('usage', 'total used free')
    monkeypatch.setattr(sp.shutil, 'disk_usage', lambda _p: usage(10_000, 9_900, 50))
    monkeypatch.setattr(sp, 'SOURCE_CACHE_MAX_BYTES', 10_000)
    monkeypatch.setattr(sp, 'SOURCE_CACHE_MIN_FREE_BYTES', 200)
    # 300 cached + 50 free - 200 floor = 150 bytes may stay: the oldest two go.
    report = sp.trim_source_cache()
    assert report == {'kept_bytes': 100, 'removed_bytes': 200, 'limit_bytes': 150}
    assert sorted(p.name for p in cache.iterdir()) == ['c.jsonl']
