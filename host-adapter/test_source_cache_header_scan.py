"""Header scans must not unpack whole compressed rollouts, and the cache must drop the oldest use first."""
import json
import os
import shutil
import subprocess
import time
import uuid

import pytest

import lib.context_incremental as ci
import lib.session_paths as sp

pytestmark = pytest.mark.skipif(not shutil.which('zstd'), reason='zstd CLI not installed')


def rollout(folder, sid, filler=0, old=True, header=None):
    folder.mkdir(parents=True, exist_ok=True)
    first = json.dumps(header or {'type': 'session_meta', 'timestamp': '2026-12-01T00:00:00Z',
                                  'payload': {'id': sid, 'cwd': '/tmp/p', 'timestamp': '2026-12-01T00:00:00Z'}})
    raw = (first + '\n').encode() + os.urandom(filler).hex().encode() + b'\n'
    path = folder / f'rollout-2026-12-01T00-00-00-{sid}.jsonl.zst'
    path.write_bytes(subprocess.run(['zstd', '-q', '-c'], input=raw, capture_output=True, check=True).stdout)
    if old:
        os.utime(path, (time.time() - 90 * 86400,) * 2)
    return path


def cached():
    return sorted(p.name for p in sp.source_cache_dir().glob('*.jsonl'))


def test_header_read_leaves_nothing_in_the_cache_and_matches_the_full_decode(tmp_path):
    sid = str(uuid.uuid4())
    path = rollout(tmp_path / 'sessions', sid, filler=3_000_000)
    read = ci._read_session_header(path)
    assert read['status'] == 'ok' and read['header']['payload']['id'] == sid
    assert cached() == []
    with sp.open_source_file(path) as stream:
        assert sp.read_first_line(path, 1 << 20) == stream.readline(1 << 20)


def test_header_failures_keep_their_names(tmp_path):
    path = rollout(tmp_path / 'sessions', str(uuid.uuid4()), header={'x': 'y' * (ci.MAX_HEADER_BYTES + 10)})
    assert ci._read_session_header(path)['status'] == 'oversized_headers'
    path.write_bytes(b'broken')
    assert ci._read_session_header(path)['status'] == 'unreadable_headers'
    path.unlink()
    assert ci._read_session_header(path)['status'] == 'unreadable_headers'


def test_file_decoded_last_survives_the_next_decode(tmp_path, monkeypatch):
    paths = [rollout(tmp_path / 'sessions', str(uuid.uuid4()), filler=200_000) for _ in range(3)]
    monkeypatch.setattr(sp, 'SOURCE_CACHE_MAX_BYTES', 900_000)   # room for two
    kept = []
    for path in paths:
        kept.append(sp.materialized_source(path).name)
        time.sleep(0.02)
    assert cached() == sorted(kept[1:])


def test_only_abandoned_decodes_are_removed(tmp_path):
    cache = sp.source_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    dead, live = cache / '.decode-dead.part', cache / '.decode-live.part'
    for part in (dead, live):
        part.write_bytes(b'x')
    os.utime(dead, (time.time() - 3 * sp.DECODE_TIMEOUT_SECONDS,) * 2)
    sp.trim_source_cache()
    assert not dead.exists() and live.exists()
