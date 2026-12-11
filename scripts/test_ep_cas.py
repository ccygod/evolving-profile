import hashlib, io, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ep_cas


class CasTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.key = self.root / 'key'; self.key.write_text('s3cret-passphrase\n'); self.key.chmod(0o600)
        self.store = ep_cas.Store(self.root / 'cas', self.key)

    def tearDown(self): self.tmp.cleanup()

    def mkset(self, name, files):
        rows = []
        for path, data in files.items():
            r = self.store.put_stream(io.BytesIO(data))
            rows.append({'archive_path': path, 'bytes': r['bytes'], 'sha256': r['sha256'], 'cas': {'chunks': r['chunks']}})
        out = self.root / 'sets' / name
        out.parent.mkdir(exist_ok=True)
        self.store.write_set(out, {'files': rows, 'file_count': len(rows)})
        return out

    def test_roundtrip_dedup_and_big_multichunk(self):
        big = os.urandom(ep_cas.CHUNK * 2 + 123)
        s1 = self.mkset('evolving-profile-config-20260101-000000.cas-set.enc', {'a': big, 'b': b'', 'c': b'hello' * 1000})
        before = dict(self.store.stats)
        s2 = self.mkset('evolving-profile-config-20260102-000000.cas-set.enc', {'a': big, 'c': b'hello' * 1000, 'd': b'new'})
        self.assertEqual(self.store.stats['new_objects'] - before['new_objects'], 1)  # only 'd' is new
        self.assertEqual(self.store.verify_set(s1, deep=True)['verified_file_count'], 3)
        out = self.store.restore_set(s2, self.root / 'restore')
        self.assertEqual((self.root / 'restore/a').read_bytes(), big)
        self.assertEqual(out['restored_files'], 3)

    def test_wrong_key_rejected_and_tamper_detected(self):
        s = self.mkset('evolving-profile-config-20260101-000000.cas-set.enc', {'a': b'x' * 100})
        bad = self.root / 'bad'; bad.write_text('other\n')
        with self.assertRaises(ValueError): ep_cas.Store(self.root / 'cas', bad)
        oid = self.store.read_set(s)['files'][0]['cas']['chunks'][0]
        p = self.store.path(oid); b = bytearray(p.read_bytes()); b[-1] ^= 1; p.write_bytes(bytes(b))
        with self.assertRaises(Exception): self.store.verify_set(s, deep=True)

    def test_gc_keeps_referenced_and_refuses_without_sets(self):
        s1 = self.mkset('evolving-profile-config-20260101-000000.cas-set.enc', {'a': b'one'})
        s2 = self.mkset('evolving-profile-config-20260102-000000.cas-set.enc', {'a': b'two'})
        self.assertEqual(self.store.gc(self.root / 'sets')['removed_objects'], 0)
        s1.unlink()
        r = self.store.gc(self.root / 'sets'); self.assertEqual(r['removed_objects'], 1)
        self.store.verify_set(s2, deep=True)
        s2.unlink()
        with self.assertRaises(ValueError): self.store.gc(self.root / 'sets')

    def test_mirror_hardlinks_and_prunes(self):
        s1 = self.mkset('evolving-profile-config-20260101-000000.cas-set.enc', {'a': b'one'})
        s2 = self.mkset('evolving-profile-config-20260102-000000.cas-set.enc', {'a': b'two'})
        m = ep_cas.mirror_objects(self.store, self.root / 'mirror', [s1])
        self.assertEqual(m['linked'], 1)
        m = ep_cas.mirror_objects(self.store, self.root / 'mirror', [s2])
        self.assertEqual((m['linked'], m['removed']), (1, 1))
        oid = self.store.read_set(s2)['files'][0]['cas']['chunks'][0]
        self.assertEqual(os.stat(self.store.path(oid)).st_ino, os.stat(self.root / 'mirror/objects' / oid[:2] / oid).st_ino)

if __name__ == '__main__': unittest.main()
