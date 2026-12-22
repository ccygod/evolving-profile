"""Work that takes seconds on large input must not run on the event loop."""

import threading

import pytest

from evolving_profile_api import runtime_identity
from evolving_profile_api.engine import memory_engine
from evolving_profile_api.engine.db.postgresql import _local_ssl_kwargs


class _Encoding:
    def __init__(self):
        self.threads = []

    def encode(self, text):
        self.threads.append(threading.current_thread())
        return [0] * len(text)


async def test_only_large_text_is_encoded_in_a_thread():
    encoding = _Encoding()
    assert len(await memory_engine._encode_off_loop(encoding, "a" * 10)) == 10
    large = memory_engine._ENCODE_OFF_LOOP_CHARS
    assert len(await memory_engine._encode_off_loop(encoding, "a" * large)) == large
    assert encoding.threads[0] is threading.current_thread()
    assert encoding.threads[1] is not threading.current_thread()


def test_source_fingerprint_reads_the_tree_once(monkeypatch):
    monkeypatch.delenv("EVOLVING_PROFILE_BUILD_SHA", raising=False)
    runtime_identity._source_build_sha.cache_clear()
    reads = []
    real = runtime_identity.Path.read_bytes
    monkeypatch.setattr(runtime_identity.Path, "read_bytes", lambda self: reads.append(self) or real(self))
    first = runtime_identity.get_runtime_identity()["build_sha"]
    count = len(reads)
    assert first.startswith("source-") and count > 0
    assert runtime_identity.get_runtime_identity()["build_sha"] == first
    assert len(reads) == count


@pytest.mark.parametrize(
    ("dsn", "expected"),
    [
        ("postgresql://u:p@127.0.0.1:5432/d", {"ssl": False}),
        ("postgresql://u@localhost/d", {"ssl": False}),
        ("postgresql://u@[::1]:5432/d", {"ssl": False}),
        ("postgresql://u@db.example.com/d", {}),
        ("postgresql://u@127.0.0.1/d?sslmode=require", {}),
        ("postgresql:///d?host=/tmp", {}),
    ],
)
def test_ssl_negotiation_is_skipped_only_on_loopback(monkeypatch, dsn, expected):
    monkeypatch.delenv("PGSSLMODE", raising=False)
    assert _local_ssl_kwargs(dsn) == expected


def test_pgsslmode_wins_over_the_loopback_shortcut(monkeypatch):
    monkeypatch.setenv("PGSSLMODE", "require")
    assert _local_ssl_kwargs("postgresql://u@127.0.0.1/d") == {}
