"""The parsed entries of long transcripts, so that a prompt reads what was added and not the whole file again.

A transcript only grows. Parsing 190 MB took 0.6 s on every prompt and again at every stop, for entries that were the
same as the time before. ``entries`` returns exactly what a full parse returns. What it keeps is derived: deleting the
folder costs one full parse per session.

Kept per transcript: ``<key>.jsonl`` (one reduced entry a line) and ``<key>.json`` (how far it reaches). A full parse is
done whenever the kept part cannot be proven to be the start of this file: another inode, a shorter file, another
beginning, another end of the part already read, other parser code.
"""
import hashlib
import json
import os
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: an overlapping write costs one full parse, nothing else
    fcntl = None

MIN_BYTES = 4_000_000   # below this a full parse is as fast
EDGE = 65536            # bytes compared at the beginning of the file and before the offset
KEEP_DAYS = 14


def _parse(handle, reduce):
    """(entries, offset after the last complete line, entries of an unfinished last line)"""
    found, offset, rest = [], handle.tell(), []
    for raw in handle:
        whole = raw.endswith(b"\n")
        try:
            entry = reduce(json.loads(raw.decode("utf-8", errors="replace")))
        except ValueError:
            entry = None
        if whole:
            offset += len(raw)
        if entry is not None:
            (found if whole else rest).append(entry)
    return found, offset, rest


def _edges(handle, offset):
    handle.seek(0)
    digest = hashlib.sha256(handle.read(min(EDGE, offset)))
    handle.seek(max(0, offset - EDGE))
    digest.update(handle.read(min(EDGE, offset)))
    return digest.hexdigest()


def _dump(entries):
    return "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in entries).encode("utf-8", "surrogatepass")


def _drop_old(folder):
    limit = time.time() - KEEP_DAYS * 86400
    for path in folder.iterdir():
        if path.stat().st_mtime < limit:
            path.unlink(missing_ok=True)


def _kept(handle, stat, meta_path, data_path, code):
    """(entries, offset, the data file as far as it counts) or None."""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if (meta["code"], meta["inode"], meta["device"]) != (code, stat.st_ino, stat.st_dev) or meta["offset"] > stat.st_size:
            return None
        if _edges(handle, meta["offset"]) != meta["edges"]:
            return None
        with data_path.open("rb") as data:
            blob = data.read(meta["bytes"])
        if len(blob) != meta["bytes"] or hashlib.sha256(blob).hexdigest() != meta["sha256"]:
            return None
        return [json.loads(line) for line in blob.decode("utf-8", "surrogatepass").split("\n") if line], meta["offset"], blob
    except (OSError, ValueError, KeyError, TypeError):
        return None


def entries(path, reduce, code, folder):
    """All entries of the transcript after ``reduce`` (None = left out). ``code`` names the version of ``reduce``."""
    path, folder = Path(path), Path(folder)
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        if stat.st_size < MIN_BYTES:
            found, _, rest = _parse(handle, reduce)
            return found + rest
        key = hashlib.sha256(str(path).encode("utf-8", "surrogatepass")).hexdigest()[:32]
        meta_path, data_path = folder / f"{key}.json", folder / f"{key}.jsonl"
        kept = _kept(handle, stat, meta_path, data_path, code)
        before, offset, blob = kept or ([], 0, b"")
        handle.seek(offset)
        found, reached, rest = _parse(handle, reduce)
        if reached > offset:
            try:
                _keep(folder, meta_path, data_path, blob, found, {
                    "code": code, "inode": stat.st_ino, "device": stat.st_dev, "offset": reached, "edges": _edges(handle, reached)})
            except OSError:
                pass  # the next prompt parses the whole file again
        return before + found + rest


def _keep(folder, meta_path, data_path, blob, found, meta):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / ".lock").open("w") as lock:
        try:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # another hook is writing; what it keeps is as good
        added = _dump(found)
        # The lines behind ``bytes`` are not read, so an append that is cut off leaves the old state valid.
        in_place = bool(blob) and data_path.is_file() and data_path.stat().st_size >= len(blob)
        if in_place:
            with data_path.open("r+b") as data:
                data.truncate(len(blob))
                data.seek(len(blob))
                data.write(added)
        else:
            fresh = data_path.with_suffix(".tmp")
            fresh.write_bytes(blob + added)
            os.chmod(fresh, 0o600)
            os.replace(fresh, data_path)
        digest = hashlib.sha256(blob)
        digest.update(added)
        meta_tmp = meta_path.with_suffix(".tmp2")
        meta_tmp.write_text(json.dumps({**meta, "bytes": len(blob) + len(added), "sha256": digest.hexdigest()}), encoding="utf-8")
        os.replace(meta_tmp, meta_path)
        if not in_place:
            _drop_old(folder)
