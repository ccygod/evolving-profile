import hashlib, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

CC = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CC))
import hook_bridge_desktop as B


class RevisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'transcripts'
        self.clones = []
        real = B.clone_file
        self.clone = lambda a, b: self.clones.append(real(a, b)) or self.clones[-1]

    def write(self, body, sid='s'):
        name = hashlib.sha256(body).hexdigest()
        target = self.root / 'revisions' / name / f'{sid}.jsonl'
        with mock.patch.object(B, 'clone_file', self.clone):
            B.write_revision(target, body, self.root / 'latest' / f'{sid}.rev')
        self.assertEqual(target.read_bytes(), body)
        self.assertEqual([p.name for p in target.parent.iterdir()], [f'{sid}.jsonl'])
        return target

    def test_growth_is_cloned_and_old_revisions_stay_intact(self):
        first = self.write(b'a\n' * 5000); second = self.write(b'a\n' * 5000 + b'b\n'); self.write(b'a\n' * 5000 + b'b\nc\n')
        self.assertEqual(first.read_bytes(), b'a\n' * 5000)
        self.assertEqual(second.read_bytes(), b'a\n' * 5000 + b'b\n')
        self.assertEqual(len(self.clones), 2)
        if sys.platform == 'darwin':
            self.assertEqual(self.clones, [True, True])

    def test_changed_prefix_missing_or_damaged_previous_is_written_whole(self):
        self.write(b'one\ntwo\n'); self.write(b'ONE\ntwo\nthree\n'); self.assertEqual(self.clones, [])
        previous = self.write(b'x\n'); previous.write_bytes(b'y\n'); self.write(b'x\nz\n'); self.assertEqual(self.clones, [])
        (self.root / 'latest' / 's.rev').write_text('nowhere'); self.write(b'q\nr\n')

    def test_without_clone_support(self):
        with mock.patch.object(B, 'clone_file', lambda a, b: False):
            for body in (b'a\n', b'a\nb\n'):
                target = self.root / 'revisions' / hashlib.sha256(body).hexdigest() / 's.jsonl'
                B.write_revision(target, body, self.root / 'latest/s.rev'); self.assertEqual(target.read_bytes(), body)

    def test_stock_conversion_keeps_path_bytes_and_time(self):
        files = {}
        for i in range(1, 6):
            body = b'line\n' * i * 1000; p = self.root / 'revisions' / hashlib.sha256(body).hexdigest() / 's.jsonl'
            p.parent.mkdir(parents=True); p.write_bytes(body); os.utime(p, (1000 + i, 1000 + i)); files[p] = body
        bad = self.root / 'revisions' / ('0' * 64) / 's.jsonl'; bad.parent.mkdir(); bad.write_bytes(b'line\n' * 9000)
        out = json.loads(subprocess.run([sys.executable, str(CC / 'compact_revisions.py'), '--root', str(self.root / 'revisions'), '--apply'],
                                        capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out['failed'], 1 if sys.platform == 'darwin' else 5)
        for i, (p, body) in enumerate(files.items(), 1):
            self.assertEqual(p.read_bytes(), body); self.assertEqual(p.stat().st_mtime, 1000 + i)
        self.assertEqual(bad.read_bytes(), b'line\n' * 9000)


if __name__ == '__main__':
    unittest.main()
