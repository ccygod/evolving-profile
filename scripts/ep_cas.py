#!/usr/bin/env python3
"""Encrypted, deduplicated, content-addressed chunk store for EP backups.

Layout (under the CAS root):
  store.json                 public parameters (KDF salt/iterations, canary); contains no key material
  objects/<id[:2]>/<id>      one chunk: MAGIC | nonce(12) | AES-256-GCM(zstd(chunk)), AAD = object id
Set manifests live next to the classic backup artifacts as
  evolving-profile-config-<stamp>.cas-set.enc   (zstd(JSON) encrypted with the same AES-256-GCM key)

Key handling: the passphrase is the SAME Keychain secret the classic backup feeds to
`openssl enc -pbkdf2 -iter 600000`.  It is stretched ONCE per process with
PBKDF2-HMAC-SHA256 (600000 iterations, per-store random salt) into an AES-256 key and an
independent HMAC key.  Object ids are HMAC-SHA256(hmac_key, plaintext chunk), so the
store dedups identical content but does not leak plaintext hashes to the cloud.
Nothing in this module prints or logs key material.
"""
from __future__ import annotations
import argparse, base64, hashlib, hmac, json, os, re, secrets, shutil, subprocess, sys, tarfile, time
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC_OBJ = b'EPCASO1\0'
MAGIC_SET = b'EPCASS1\0'
CHUNK = 4 * 1024 * 1024
KDF_ITER = 600000
ZSTD = shutil.which('zstd') or '/opt/homebrew/bin/zstd'
ZLEVEL = '-3'
SET_GLOB = 'evolving-profile-config-*.cas-set.enc'
SET_AAD = b'epcas-set-v1'
CANARY = b'ep-cas-canary-v1'


def _zstd(data: bytes, decompress=False) -> bytes:
    args = [ZSTD, '-q', '-d', '-c'] if decompress else [ZSTD, '-q', ZLEVEL, '-c']
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, check=True).stdout


def _atomic_write(path: Path, data: bytes):
    tmp = path.with_name('.tmp-' + secrets.token_hex(6))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


class Store:
    def __init__(self, root, key_file, create=True):
        self.root = Path(root)
        passphrase = Path(key_file).read_bytes().split(b'\n', 1)[0]
        if not passphrase:
            raise ValueError('cas_key_empty')
        meta = self.root / 'store.json'
        if meta.exists():
            m = json.loads(meta.read_text())
            if m.get('schema') != 'evolving-profile.cas-store.v1':
                raise ValueError('cas_store_schema_invalid')
            salt = base64.b64decode(m['kdf_salt'])
            iters = int(m['kdf_iterations'])
        else:
            if not create:
                raise ValueError('cas_store_missing')
            salt = secrets.token_bytes(16)
            iters = KDF_ITER
            m = None
        dk = hashlib.pbkdf2_hmac('sha256', passphrase, salt, iters, 64)
        self.aes = AESGCM(dk[:32])
        self.idkey = dk[32:]
        if m is None:
            (self.root / 'objects').mkdir(parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
            nonce = secrets.token_bytes(12)
            canary = base64.b64encode(nonce + self.aes.encrypt(nonce, CANARY, b'canary')).decode()
            m = {'schema': 'evolving-profile.cas-store.v1', 'chunk_bytes': CHUNK, 'compression': 'zstd' + ZLEVEL,
                 'cipher': 'AES-256-GCM', 'kdf': 'PBKDF2-HMAC-SHA256', 'kdf_iterations': iters,
                 'kdf_salt': base64.b64encode(salt).decode(), 'object_id': 'HMAC-SHA256(plaintext chunk)',
                 'key_source': 'same Keychain secret as the classic AES-256-CBC+PBKDF2 backup',
                 'canary': canary, 'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
            _atomic_write(meta, json.dumps(m, indent=2).encode())
        else:
            raw = base64.b64decode(m['canary'])
            try:
                ok = self.aes.decrypt(raw[:12], raw[12:], b'canary') == CANARY
            except Exception:
                ok = False
            if not ok:
                raise ValueError('cas_key_does_not_match_store')
        self.meta = m
        self.stats = {'new_objects': 0, 'new_stored_bytes': 0, 'reused_objects': 0, 'logical_bytes': 0}
        self.new_ids: set[str] = set()

    # ---- objects -------------------------------------------------------
    def path(self, oid: str) -> Path:
        if not re.fullmatch('[0-9a-f]{64}', oid):
            raise ValueError('cas_object_id_invalid')
        return self.root / 'objects' / oid[:2] / oid

    def oid(self, data: bytes) -> str:
        return hmac.new(self.idkey, data, 'sha256').hexdigest()

    def has(self, oid: str) -> bool:
        return self.path(oid).is_file()

    def put_chunk(self, data: bytes) -> str:
        oid = self.oid(data)
        self.stats['logical_bytes'] += len(data)
        p = self.path(oid)
        if p.is_file():
            self.stats['reused_objects'] += 1
            return oid
        p.parent.mkdir(parents=True, exist_ok=True)
        nonce = secrets.token_bytes(12)
        blob = MAGIC_OBJ + nonce + self.aes.encrypt(nonce, _zstd(data), oid.encode())
        _atomic_write(p, blob)
        self.stats['new_objects'] += 1
        self.stats['new_stored_bytes'] += len(blob)
        self.new_ids.add(oid)
        return oid

    def get_chunk(self, oid: str) -> bytes:
        blob = self.path(oid).read_bytes()
        if blob[:8] != MAGIC_OBJ:
            raise ValueError('cas_object_magic_invalid')
        data = _zstd(self.aes.decrypt(blob[8:20], blob[20:], oid.encode()), decompress=True)
        if self.oid(data) != oid:
            raise ValueError('cas_object_id_mismatch')
        return data

    # ---- files / bytes ------------------------------------------------
    def put_stream(self, stream, expect_sha=None, expect_bytes=None):
        h = hashlib.sha256()
        chunks = []
        total = 0
        while True:
            block = stream.read(CHUNK)
            if not block:
                break
            h.update(block)
            total += len(block)
            chunks.append(self.put_chunk(block))
        digest = h.hexdigest()
        if (expect_sha is not None and digest != expect_sha) or (expect_bytes is not None and total != expect_bytes):
            raise ValueError('referenced_blob_hash_mismatch')
        return {'chunks': chunks, 'bytes': total, 'sha256': digest}

    def put_file(self, path, expect_sha=None, expect_bytes=None):
        with Path(path).open('rb') as f:
            return self.put_stream(f, expect_sha, expect_bytes)

    def plan_bytes(self, blob: bytes):
        """Chunk ids a byte string would have, plus whether all already exist (no writes)."""
        ids = [self.oid(blob[i:i + CHUNK]) for i in range(0, len(blob), CHUNK)]
        return ids, all(self.has(i) for i in ids)

    def note_reused(self, ids, nbytes):
        self.stats['reused_objects'] += len(ids)
        self.stats['logical_bytes'] += nbytes

    def read_file_chunks(self, chunks):
        for oid in chunks:
            yield self.get_chunk(oid)

    # ---- set manifests ---------------------------------------------------
    def write_set(self, path, manifest: dict):
        data = json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode()
        nonce = secrets.token_bytes(12)
        _atomic_write(Path(path), MAGIC_SET + nonce + self.aes.encrypt(nonce, _zstd(data), SET_AAD))

    def read_set(self, path) -> dict:
        blob = Path(path).read_bytes()
        if blob[:8] != MAGIC_SET:
            raise ValueError('cas_set_magic_invalid')
        return json.loads(_zstd(self.aes.decrypt(blob[8:20], blob[20:], SET_AAD), decompress=True))

    def verify_set(self, path, deep=False, deep_ids=None):
        """Fast: every referenced chunk exists. Deep: decrypt chunks and re-hash every file."""
        m = self.read_set(path)
        files = m['files']
        total = 0
        for row in files:
            chunks = row['cas']['chunks']
            for oid in chunks:
                if not self.has(oid):
                    raise ValueError('cas_object_missing:' + row['archive_path'])
            if deep:
                h = hashlib.sha256()
                n = 0
                for data in self.read_file_chunks(chunks):
                    h.update(data)
                    n += len(data)
                if n != row['bytes'] or h.hexdigest() != row['sha256']:
                    raise ValueError('cas_file_hash_mismatch:' + row['archive_path'])
            total += row['bytes']
        if deep_ids and not deep:
            for oid in deep_ids:
                self.get_chunk(oid)
        if m.get('file_count') is not None and m['file_count'] != len(files):
            raise ValueError('cas_set_file_count_mismatch')
        return {'verified_file_count': len(files), 'verified_payload_bytes': total}

    def restore_set(self, path, dest):
        dest = Path(dest)
        if dest.exists() and any(dest.iterdir()):
            raise ValueError('restore_dest_must_be_empty')
        m = self.read_set(path)
        dest.mkdir(parents=True, exist_ok=True)
        count = 0
        for row in m['files']:
            name = row['archive_path']
            if name.startswith('/') or '..' in Path(name).parts:
                raise ValueError('restore_path_invalid')
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            n = 0
            with target.open('wb') as out:
                for data in self.read_file_chunks(row['cas']['chunks']):
                    out.write(data)
                    h.update(data)
                    n += len(data)
            if n != row['bytes'] or h.hexdigest() != row['sha256']:
                raise ValueError('restore_hash_mismatch:' + name)
            os.chmod(target, 0o600)
            count += 1
        (dest / 'DATA_MANIFEST.json').write_text(json.dumps({k: v for k, v in m.items()}, ensure_ascii=False, indent=2))
        return {'restored_files': count, 'dest': str(dest)}

    def referenced_ids(self, set_files):
        ref = set()
        for f in set_files:
            for row in self.read_set(f)['files']:
                ref.update(row['cas']['chunks'])
        return ref

    def gc(self, sets_dir, dry_run=False):
        files = sorted(Path(sets_dir).glob(SET_GLOB))
        if not files:
            raise ValueError('gc_refused_no_retained_sets')
        ref = self.referenced_ids(files)  # any failure aborts before deleting anything
        removed = kept = freed = 0
        now = time.time()
        for d in (self.root / 'objects').iterdir():
            if not d.is_dir():
                continue
            for p in d.iterdir():
                if p.name.startswith('.tmp-'):
                    if now - p.stat().st_mtime > 3600 and not dry_run:
                        p.unlink()
                    continue
                if p.name in ref:
                    kept += 1
                    continue
                freed += p.stat().st_size
                removed += 1
                if not dry_run:
                    p.unlink()
            if not dry_run:
                try:
                    d.rmdir()
                except OSError:
                    pass
        return {'retained_sets': len(files), 'referenced_objects': len(ref), 'kept_objects': kept,
                'removed_objects': removed, 'freed_bytes': freed, 'dry_run': dry_run,
                'missing_referenced': sum(1 for i in ref if not self.has(i))}


def mirror_objects(store: Store, dest_root, set_files):
    """Make dest_root/objects contain exactly the chunks the given sets reference.
    Hardlinks (same volume) so no second copy occupies space; falls back to copy."""
    dest = Path(dest_root) / 'objects'
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_root, 0o700)
    ref = store.referenced_ids(set_files)
    linked = copied = present = 0
    for oid in sorted(ref):
        src = store.path(oid)
        dst = dest / oid[:2] / oid
        if dst.is_file() and dst.stat().st_size == src.stat().st_size:
            present += 1
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst.unlink()
        try:
            os.link(src, dst)
            linked += 1
        except OSError:
            tmp = dst.with_name('.tmp-' + secrets.token_hex(6))
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
            copied += 1
    removed = 0
    for d in dest.iterdir():
        if not d.is_dir():
            continue
        for p in d.iterdir():
            if p.name not in ref:
                p.unlink()
                removed += 1
        try:
            d.rmdir()
        except OSError:
            pass
    shutil.copyfile(store.root / 'store.json', Path(dest_root) / 'store.json')
    for oid in ref:
        if not (dest / oid[:2] / oid).is_file():
            raise ValueError('mirror_object_missing')
    return {'referenced': len(ref), 'present': present, 'linked': linked, 'copied': copied, 'removed': removed}


def convert_tar(store: Store, tar_enc, key_file, set_out):
    """Ingest a classic evolving-profile-config-*.tar.gz.enc into the CAS (no plaintext on disk)."""
    p = subprocess.Popen(['openssl', 'enc', '-d', '-aes-256-cbc', '-pbkdf2', '-iter', '600000', '-md', 'sha256',
                          '-in', str(tar_enc), '-pass', 'file:' + str(key_file)], stdout=subprocess.PIPE)
    got = {}
    manifest = None
    with tarfile.open(fileobj=p.stdout, mode='r|gz') as tf:
        for member in tf:
            if not member.isfile() or member.name.startswith('/') or '..' in Path(member.name).parts:
                raise ValueError('archive_member_invalid')
            f = tf.extractfile(member)
            if member.name == 'DATA_MANIFEST.json':
                manifest = json.loads(f.read())
            else:
                got[member.name] = store.put_stream(f)
    p.stdout.close()
    if p.wait() != 0 or manifest is None:
        raise ValueError('convert_decrypt_or_manifest_failed')
    declared = {r['archive_path']: r for r in manifest['files']}
    if set(declared) != set(got):
        raise ValueError('convert_member_set_mismatch')
    for name, row in declared.items():
        if got[name]['sha256'] != row['sha256'] or got[name]['bytes'] != row['bytes']:
            raise ValueError('convert_hash_mismatch:' + name)
        row['cas'] = {'chunks': got[name]['chunks']}
    manifest['storage'] = {'format': 'ep-cas-v1', 'converted_from': Path(tar_enc).name}
    store.write_set(set_out, manifest)
    return store.verify_set(set_out, deep=False, deep_ids=store.new_ids)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('command', choices=['gc', 'verify', 'restore', 'mirror', 'convert-tar', 'list-new'])
    ap.add_argument('--cas-root', type=Path, required=True)
    ap.add_argument('--key-file', type=Path, required=True)
    ap.add_argument('--sets-dir', type=Path)
    ap.add_argument('--set', type=Path, action='append', default=[])
    ap.add_argument('--dest', type=Path)
    ap.add_argument('--deep', action='store_true')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--tar-enc', type=Path)
    ap.add_argument('--set-out', type=Path)
    a = ap.parse_args()
    store = Store(a.cas_root, a.key_file, create=(a.command == 'convert-tar'))
    if a.command == 'gc':
        out = store.gc(a.sets_dir, a.dry_run)
    elif a.command == 'verify':
        out = [{**store.verify_set(s, deep=a.deep), 'set': s.name} for s in a.set]
    elif a.command == 'restore':
        out = store.restore_set(a.set[0], a.dest)
    elif a.command == 'mirror':
        out = mirror_objects(store, a.dest, a.set)
    elif a.command == 'convert-tar':
        out = {**convert_tar(store, a.tar_enc, a.key_file, a.set_out), 'cas': store.stats}
    else:
        out = {}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == '__main__':
    main()
