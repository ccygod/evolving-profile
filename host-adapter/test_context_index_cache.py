"""read_context_index_cached：命中返回同一对象；文件改写/替换/消失即失效；条目数有上限；写路径不受影响；可关闭。"""
import json
import os
import time

import pytest

from lib import context_summary as cs


def _write(path, sessions):
    path.write_text(json.dumps({"schema": cs.SCHEMA, "status": "ready", "sessions": sessions, "projects": []}), encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean():
    cs.clear_context_index_cache()
    yield
    cs.clear_context_index_cache()


def test_hit_returns_same_object_without_rereading(tmp_path, monkeypatch):
    path = tmp_path / "idx.json"
    _write(path, [{"session_id": "a"}])
    first = cs.read_context_index_cached(path)
    monkeypatch.setattr(cs, "read_context_index", lambda p: (_ for _ in ()).throw(AssertionError("命中时不该再读文件")))
    assert cs.read_context_index_cached(path) is first


def test_changed_file_invalidates_even_with_same_size_and_mtime_bump(tmp_path):
    path = tmp_path / "idx.json"
    _write(path, [{"session_id": "a"}])
    first = cs.read_context_index_cached(path)
    _write(path, [{"session_id": "b"}])  # 同样大小，内容变了
    os.utime(path, ns=(time.time_ns() + 5_000_000, time.time_ns() + 5_000_000))
    second = cs.read_context_index_cached(path)
    assert second is not first and second["sessions"][0]["session_id"] == "b"


def test_atomic_replace_invalidates_via_inode(tmp_path):
    path = tmp_path / "idx.json"
    _write(path, [{"session_id": "a"}])
    st = path.stat()
    first = cs.read_context_index_cached(path)
    other = tmp_path / "other.json"
    _write(other, [{"session_id": "z"}])
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(other, path)
    assert cs.read_context_index_cached(path)["sessions"][0]["session_id"] == "z"
    assert cs.read_context_index_cached(path) is not first


def test_missing_and_invalid_are_not_cached(tmp_path):
    path = tmp_path / "idx.json"
    assert cs.read_context_index_cached(path)["status"] == "unavailable_missing_index"
    path.write_text("{bad", encoding="utf-8")
    assert cs.read_context_index_cached(path)["status"] == "unavailable_invalid_index"
    _write(path, [])
    assert cs.read_context_index_cached(path)["status"] == "ready"
    path.unlink()
    assert cs.read_context_index_cached(path)["status"] == "unavailable_missing_index"
    assert not cs._CTX_CACHE or str(path) in cs._CTX_CACHE  # 缺失后不返回旧值（上一行已断言）


def test_cache_entries_are_bounded(tmp_path):
    for i in range(cs._CTX_CACHE_MAX + 5):
        path = tmp_path / f"idx{i}.json"
        _write(path, [{"session_id": str(i)}])
        cs.read_context_index_cached(path)
    assert len(cs._CTX_CACHE) == cs._CTX_CACHE_MAX
    assert str(tmp_path / "idx0.json") not in cs._CTX_CACHE and str(tmp_path / f"idx{cs._CTX_CACHE_MAX + 4}.json") in cs._CTX_CACHE


def test_write_path_keeps_returning_fresh_objects(tmp_path):
    path = tmp_path / "idx.json"
    _write(path, [{"session_id": "a"}])
    cached = cs.read_context_index_cached(path)
    fresh = cs.read_context_index(path)
    assert fresh is not cached and fresh == cached
    fresh["sessions"].append({"session_id": "mutated"})
    assert cs.read_context_index_cached(path)["sessions"] == [{"session_id": "a"}]


def test_can_be_disabled_and_oversize_file_not_cached(tmp_path, monkeypatch):
    path = tmp_path / "idx.json"
    _write(path, [])
    monkeypatch.setenv("EVOLVING_PROFILE_CONTEXT_INDEX_CACHE", "0")
    assert cs.read_context_index_cached(path) is not cs.read_context_index_cached(path)
    monkeypatch.delenv("EVOLVING_PROFILE_CONTEXT_INDEX_CACHE")
    monkeypatch.setattr(cs, "_CTX_CACHE_MAX_FILE_BYTES", 1)
    assert cs.read_context_index_cached(path) is not cs.read_context_index_cached(path) and not cs._CTX_CACHE


def test_idle_eviction_releases_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "_CTX_CACHE_TTL_S", 0.05)
    path = tmp_path / "idx.json"
    _write(path, [])
    cs.read_context_index_cached(path)
    assert cs._CTX_CACHE
    time.sleep(0.4)
    assert not cs._CTX_CACHE


def test_context_navigation_reads_only_its_rows(tmp_path):
    path = tmp_path / "idx.json"
    _write(path, [{"session_id": "s1", "context_id": "c1", "summary": {"compact": "x"}, "source_ids": [], "status": "ready"}])
    assert "c1" in cs.context_navigation("s1", "", path)
    assert not cs._CTX_CACHE      # one session and one project are looked up directly; nothing to keep in memory
