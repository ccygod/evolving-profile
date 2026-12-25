"""An exclusive lock on an open file, on Windows as well. Closing the file releases it."""

import os


def lock_exclusive(stream) -> None:
    if os.name == "nt":
        import msvcrt

        position = stream.tell()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)  # tries for ten seconds, then raises OSError
        stream.seek(position)
    else:
        import fcntl

        fcntl.flock(stream, fcntl.LOCK_EX)
