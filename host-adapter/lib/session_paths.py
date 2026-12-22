"""One native rollout-location contract for active and archived sources."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

# ---------------------------------------------------------------- compressed rollouts
#
# Codex keeps its rollouts as rollout-*.jsonl.zst (986 of 992 on 2026-12-09). Refusing them made
# every older Codex Session unreadable, so it could be neither summarized nor re-verified. A
# compressed rollout is read as its decompressed bytes: byte offsets, raw-line hashes and
# revisions everywhere refer to that logical text, and every reader opens a rollout through
# open_source_file so they all agree.
#
# The decompressed text is materialized once into a private on-disk cache (0700/0600, inside the
# EP state directory, never next to the source) keyed by the compressed file's identity, so a
# fresh worker process reuses it and a 3 GB rollout never has to sit in memory. The cache is
# bounded; least recently used entries are removed first.

ZSTD_CANDIDATES = ('/opt/homebrew/bin/zstd', '/usr/local/bin/zstd', '/usr/bin/zstd')
# Upper bound for the cache. The effective bound also shrinks with free disk space: the cache
# never grows into the last SOURCE_CACHE_MIN_FREE_BYTES of the volume, since a full disk breaks
# Postgres and every writer long before a slower re-decode would matter.
SOURCE_CACHE_MAX_BYTES = int(os.environ.get('EVOLVING_PROFILE_SOURCE_CACHE_MAX_BYTES') or 4 * 1024 ** 3)
SOURCE_CACHE_MIN_FREE_BYTES = int(os.environ.get('EVOLVING_PROFILE_SOURCE_CACHE_MIN_FREE_BYTES') or 20 * 1024 ** 3)
DECODE_TIMEOUT_SECONDS = 900


def zstd_decoder():
    return shutil.which('zstd') or next((c for c in ZSTD_CANDIDATES if Path(c).is_file()), None)


def is_compressed(path) -> bool:
    return str(path).endswith('.zst')


def source_cache_dir() -> Path:
    explicit = os.environ.get('EVOLVING_PROFILE_SOURCE_CACHE')
    if explicit:
        return Path(explicit).expanduser()
    state = os.environ.get('EVOLVING_PROFILE_STATE_ROOT') or '~/.evolving-profile'
    return Path(state).expanduser() / 'context' / 'source-cache'


def _cache_limit(cache: Path, total: int) -> int:
    try:
        free = shutil.disk_usage(cache).free
    except OSError:
        return SOURCE_CACHE_MAX_BYTES
    return max(0, min(SOURCE_CACHE_MAX_BYTES, total + free - SOURCE_CACHE_MIN_FREE_BYTES))


def _evict(cache: Path, keep: Path | None):
    entries = []
    for part in cache.glob('.decode-*.part'):   # left by a decode whose process was killed
        try:
            if time.time() - part.stat().st_mtime > 2 * DECODE_TIMEOUT_SECONDS:
                part.unlink()
        except OSError:
            pass
    for item in cache.glob('*.jsonl'):
        try:
            stat = item.stat()
        except OSError:
            continue
        entries.append((stat.st_mtime, stat.st_size, item))
    total = sum(size for _, size, _ in entries)
    limit = _cache_limit(cache, total)
    removed = 0
    for _, size, item in sorted(entries):
        if total <= limit:
            break
        if item == keep:
            continue
        try:
            item.unlink()
            total -= size
            removed += size
        except OSError:
            pass
    return {'kept_bytes': total, 'removed_bytes': removed, 'limit_bytes': limit}


def trim_source_cache() -> dict:
    """Apply the cache bound without decoding anything (run from the daily maintenance job)."""
    cache = source_cache_dir()
    if not cache.is_dir():
        return {'kept_bytes': 0, 'removed_bytes': 0, 'limit_bytes': SOURCE_CACHE_MAX_BYTES}
    return _evict(cache, None)


def materialized_source(path) -> Path:
    """The decompressed text of a .zst rollout, decoded at most once per file identity."""
    path = Path(path)
    stat = path.stat()
    key = hashlib.sha256(f'{path}|{stat.st_size}|{stat.st_mtime_ns}|{stat.st_ino}'.encode()).hexdigest()[:40]
    cache = source_cache_dir()
    target = cache / f'{key}.jsonl'
    if target.is_file():
        os.utime(target)  # recency for eviction
        return target
    decoder = zstd_decoder()
    if decoder is None:
        raise OSError('zstd_decoder_unavailable')
    cache.mkdir(parents=True, exist_ok=True)
    os.chmod(cache, 0o700)
    fd, tmp = tempfile.mkstemp(dir=cache, prefix='.decode-', suffix='.part')
    os.close(fd)
    try:
        done = subprocess.run([decoder, '-d', '-q', '-f', '-o', tmp, '--', str(path)],
                              capture_output=True, timeout=DECODE_TIMEOUT_SECONDS)
        if done.returncode != 0:
            raise OSError('zstd_decode_failed')
        os.chmod(tmp, 0o600)
        # zstd gives its output the source's (months old) mtime; eviction goes by mtime, so without
        # this the file decoded last was the first one thrown away.
        os.utime(tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _evict(cache, target)
    return target


def read_first_line(path, limit: int) -> bytes:
    """At most `limit` bytes of a rollout's first line. A compressed rollout is decoded only that far:
    the background scan reads every header, and unpacking whole files for it wrote gigabytes per pass."""
    path = Path(path)
    if not is_compressed(path):
        with path.open('rb') as stream:
            return stream.readline(limit)
    decoder = zstd_decoder()
    if decoder is None:
        raise OSError('zstd_decoder_unavailable')
    path.stat()
    with subprocess.Popen([decoder, '-d', '-q', '-c', '--', str(path)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        raw = process.stdout.readline(limit)
        if len(raw) < limit and not raw.endswith(b'\n'):   # the stream ended: a short file or a failed decode
            if process.wait() != 0:
                raise OSError('zstd_decode_failed')
        else:
            process.kill()
    return raw


def _plain_continues(plain, packed, chunk=1024*1024):
    """True when the plain file starts with every decoded byte of the compressed copy."""
    try:
        with materialized_source(packed).open('rb') as left, Path(plain).open('rb') as right:
            while True:
                block = left.read(chunk)
                if not block:
                    return True
                if right.read(len(block)) != block:
                    return False
    except OSError:
        return False


def open_source_file(path):
    """A seekable binary stream of a rollout's logical (decompressed) bytes."""
    path = Path(path)
    if is_compressed(path):
        return materialized_source(path).open('rb')
    return path.open('rb')


def _normalize_base_roots(root):
    if isinstance(root, (list, tuple)):
        items = [Path(r).expanduser() for r in root if r]
    else:
        items = [Path(root).expanduser()]
    return list(dict.fromkeys(items))


def session_roots(root):
    roots = []
    for item in _normalize_base_roots(root):
        roots.append(item)
        # The sibling archive belongs to Codex's documented directory layout,
        # not to arbitrary user-selected folders.
        if item.name == 'sessions':
            roots.append(item.parent / 'archived_sessions')
    return list(dict.fromkeys(roots))


def session_paths(root,session_id,*,max_compare_bytes=16*1024*1024):
    if type(max_compare_bytes) is not int or max_compare_bytes<1:
        raise ValueError('source_comparison_budget_must_be_positive_integer')
    sid=str(uuid.UUID(str(session_id)))
    paths=[]
    compressed=[]
    for location in session_roots(root):
        if location.is_dir():
            paths.extend(sorted(location.rglob(f'rollout-*-{sid}.jsonl')))
            compressed.extend(sorted(location.rglob(f'rollout-*-{sid}.jsonl.zst')))
    paths=list(dict.fromkeys(paths))
    if compressed and paths and zstd_decoder() is not None:
        # Codex decompresses an old rollout while it is reopened and compresses it again later,
        # so a plain and a compressed copy can sit side by side (019fa17f, 2026-12-09). Drop the
        # compressed copy when the plain copy holds exactly its bytes or continues them; any
        # other pair stays unresolved below.
        kept=[]
        for path in compressed:
            plain=Path(str(path)[:-len('.zst')])
            if str(plain) in map(str,paths) and _plain_continues(plain,path):continue
            kept.append(path)
        compressed=kept
    if compressed and not paths and zstd_decoder() is not None:
        # Only a compressed copy: read it through the decoder. A plain and a compressed
        # copy side by side still stop below; which one is authoritative is not known.
        compressed=list(dict.fromkeys(compressed))
        try:
            for path in compressed:
                materialized_source(path)
        except OSError:
            return {'status':'source_decode_failed','paths':compressed,
                    'coverage':{'partial':True,'source_presence':'compressed_file_present_unverified',
                                'source_identity':'unknown','scan_complete':False,
                                'reason':'compressed_source_decode_failed'}}
        paths,compressed=compressed,[]
    if compressed:
        # A filename is a presence clue, not an authenticated native identity.
        # Do not claim absence or choose a conflicting plain copy without
        # bounded decompression and content-equivalence validation.
        return {'status':'source_compressed_unavailable','paths':list(dict.fromkeys(paths+compressed)),
                'coverage':{'partial':True,'source_presence':'compressed_file_present_unverified',
                            'source_identity':'unknown','scan_complete':False,
                            'reason':'compressed_source_readback_not_supported'}}
    if not paths:return {'status':'source_missing','paths':[]}
    if len(paths)>8:return {'status':'too_many_source_files','paths':paths}
    archive_roots=[r.parent/'archived_sessions' for r in _normalize_base_roots(root) if r.name=='sessions']
    def _in_archive(p): return any(p.is_relative_to(a) for a in archive_roots)
    for path in paths:
        try:
            with open_source_file(path) as stream:
                first=stream.readline(1024*1024+1)
            header=json.loads(first)
        except OSError:
            return {'status':'source_incomplete','paths':paths}
        except (ValueError,UnicodeError):
            # Active legacy files may begin with a partial append; the
            # incremental reader retains its old checkpoint/empty behavior.
            # An archive must carry a complete native identity header.
            if _in_archive(path):
                return {'status':'source_incomplete','paths':paths}
            continue
        if isinstance(header,dict) and header.get('type')=='session_meta':
            payload=header.get('payload')
            if not isinstance(payload,dict) or payload.get('id')!=sid:
                return {'status':'source_identity_mismatch','paths':paths}
        elif _in_archive(path):
            return {'status':'source_identity_mismatch','paths':paths}
    if len(paths)>1:
        digests=[]
        remaining=max_compare_bytes
        try:
            for path in paths:
                digest=hashlib.sha256()
                with open_source_file(path) as stream:
                    size=stream.seek(0,2);stream.seek(0)
                    while True:
                        if remaining<=0:
                            if stream.tell()<size:
                                return {'status':'source_comparison_incomplete','paths':paths,
                                        'coverage':{'partial':True,'scan_complete':False,
                                                    'reason':'duplicate_comparison_budget_exhausted'}}
                            break
                        block=stream.read(min(1024*1024,remaining))
                        if not block:break
                        digest.update(block);remaining-=len(block)
                digests.append(digest.digest())
        except OSError:
            return {'status':'source_incomplete','paths':paths}
        if len(set(digests))!=1:return {'status':'source_ambiguous','paths':paths}
    return {'status':'ready','paths':paths[:1],'duplicate_copy_count':len(paths)-1}


def scenario_source_roots(state_root=None):
    """Every directory the Scenario Summary worker reads rollouts from (v6/daemon.py --session-root).

    Summaries are written from all of them, so every reader of a summary's source must search all of
    them too: the MCP once searched ~/.codex/sessions only, and every episode of a Claude, Antigravity,
    WorkBuddy, Trae or Doubao Session read back as episode_source_unavailable (2026-12-10).
    test_scenario_source_roots_match_daemon keeps this list equal to the daemon's."""
    state = Path(state_root).expanduser() if state_root else Path.home() / '.evolving-profile'
    return [Path.home() / '.codex' / 'sessions', state / 'claude-code' / 'rollouts',
            state / 'antigravity' / 'rollouts', state / 'host-rollouts' / 'workbuddy',
            state / 'host-rollouts' / 'trae', state / 'host-rollouts' / 'doubao']


def root_for_session(roots, session_id):
    """The one root (archives included) holding this Session's rollout; None when none does."""
    for root in session_roots(roots):
        if root.is_dir() and any(root.rglob(f'rollout-*-{session_id}.jsonl*')):
            return root
    return None
