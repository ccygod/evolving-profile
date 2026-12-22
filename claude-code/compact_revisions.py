#!/usr/bin/env python3
"""Turn existing transcript revisions into copy-on-write clones (same path, bytes and mtime).

For each session the revisions are ordered by size; a revision that starts with the one before it is
rebuilt as clone + tail, checked against its folder name (the SHA-256 of its content) and swapped in
atomically. Anything that is not an exact extension, or fails the check, is left as it is.
Dry run by default."""
import argparse, hashlib, json, os, sys, tempfile, time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from hook_bridge_desktop import clone_file  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--root', type=Path, default=Path.home() / '.evolving-profile/claude-code/transcripts/revisions')
    ap.add_argument('--min-age', type=int, default=3600, help='leave revisions younger than this many seconds alone')
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args()
    sessions = defaultdict(list)
    for path in a.root.glob('*/*.jsonl'):
        sessions[path.name].append((path.stat().st_size, path))
    out = {'sessions': len(sessions), 'files': 0, 'bytes': 0, 'cloned': 0, 'shared_bytes': 0, 'kept_whole': 0, 'failed': 0}
    for files in sessions.values():
        previous = None
        for size, path in sorted(files):
            out['files'] += 1; out['bytes'] += size
            data, name = path.read_bytes(), path.parent.name
            if hashlib.sha256(data).hexdigest() != name:
                out['failed'] += 1; continue
            base, previous = previous, (path, size, name)
            if (not base or not 0 < base[1] < size or hashlib.sha256(data[:base[1]]).hexdigest() != base[2]
                    or time.time() - path.stat().st_mtime < a.min_age):
                out['kept_whole'] += 1; continue
            out['cloned'] += 1; out['shared_bytes'] += base[1]
            if not a.apply:
                continue
            stat = path.stat()
            temporary = Path(tempfile.mktemp(prefix='.clone-', dir=path.parent))
            try:
                ok = clone_file(base[0], temporary)
                if ok:
                    with open(temporary, 'ab') as handle:
                        handle.write(data[base[1]:])
                    ok = hashlib.sha256(temporary.read_bytes()).hexdigest() == name
                if not ok:
                    out['failed'] += 1; out['cloned'] -= 1; continue
                os.chmod(temporary, stat.st_mode & 0o777)
                os.utime(temporary, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    print(json.dumps({**out, 'applied': a.apply}))


if __name__ == '__main__':
    main()
