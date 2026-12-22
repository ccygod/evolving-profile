"""增量写（追加式日志）与临时文件残留清理：开关关闭时逐字节一致；并发、被杀、半行、压实中断都不丢不坏。"""
import json
import multiprocessing as mp
import os
import signal
import time
from pathlib import Path

import pytest

from lib import process_journal as pj
from lib import process_search_view as psv
from lib.process_memory import ProcessMemoryStore

TS = "2026-01-01T00:00:00+00:00"


def _rec(tag, i, text=None):
    return {"process_memory_id": f"pm_trace_{tag}_{i}", "text": text or f"{tag} 第{i}条", "created_at": TS, "updated_at": TS}


def _seed(path, n=3):
    store = ProcessMemoryStore(path)
    for i in range(n):
        store.record_trajectory(_rec("seed", i))
    return store


@pytest.fixture
def journal_on(monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")


def _writer(path, tag, n):
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "1"
    store = ProcessMemoryStore(path)
    for i in range(n):
        store.record_trajectory(_rec(tag, i))


def _loop_writer(path, tag):
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "1"
    store = ProcessMemoryStore(path)
    i = 0
    while True:
        store.record_trajectory(_rec(tag, i, "x" * 20000))
        i += 1


def _compact_forever(path):
    store = ProcessMemoryStore(path)
    while True:
        store.compact_journal()


def test_flag_off_rewrites_the_store_and_creates_no_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")
    path = tmp_path / "records.json"
    store = _seed(path)
    assert not pj.journal_path(path).exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert path.read_text(encoding="utf-8") == json.dumps(data, ensure_ascii=False) + "\n"
    assert len(store.all()) == 3


def test_append_goes_to_journal_and_base_bytes_untouched(tmp_path, journal_on):
    path = tmp_path / "records.json"
    monkey_off = os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"]
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "0"
    _seed(path)
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = monkey_off
    before = path.read_bytes()
    store = ProcessMemoryStore(path)
    store.record_trajectory(_rec("new", 1))
    assert path.read_bytes() == before  # 基线一个字节都没动
    assert pj.journal_path(path).exists()
    ids = [r["process_memory_id"] for r in store._read()["records"]]
    assert len(ids) == 4 and "pm_trace_new_1" in ids
    # 不认识日志的旧读法：合法 JSON，只是少最近几条
    old_view = json.loads(path.read_text(encoding="utf-8"))
    assert len(old_view["records"]) == 3


def test_capability_observation_profile_merges_from_journal(tmp_path, journal_on):
    path = tmp_path / "records.json"
    store = _seed(path)
    obs = {"model_family": "fam", "task_archetype": "other", "phase": "observe", "outcome": "success",
           "verifier_kind": "automated_test", "status": "passed"}
    store.record_capability_observation(dict(obs, sample_id="s1"))
    store.record_capability_observation(dict(obs, sample_id="s2"))
    store.record_capability_observation(dict(obs, sample_id="s1"))  # 幂等
    assert store.capability_profile("fam", "other", "observe")["sample_count"] == 2
    store.compact_journal()
    assert not pj.journal_path(path).exists()
    assert store.capability_profile("fam", "other", "observe")["sample_count"] == 2
    assert len(json.loads(path.read_text(encoding="utf-8"))["records"]) == 5


def test_compaction_folds_journal_atomically(tmp_path, journal_on):
    path = tmp_path / "records.json"
    store = _seed(path)
    for i in range(20):
        store.record_trajectory(_rec("c", i))
    result = store.compact_journal()
    assert result["compacted"] and result["records"] == 23
    assert not pj.journal_path(path).exists()
    assert len(json.loads(path.read_text(encoding="utf-8"))["records"]) == 23
    assert store.compact_journal() == {"compacted": False, "journal_bytes": 0}


def test_auto_compaction_at_threshold(tmp_path, journal_on, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL_COMPACT_BYTES", "4000")
    path = tmp_path / "records.json"
    store = _seed(path)
    for i in range(30):
        store.record_trajectory(_rec("t", i, "y" * 300))
    assert pj.journal_size(path) < 4000 + 3000  # 反复压实，日志不会无限增长
    assert len(store._read()["records"]) == 33


def test_torn_tail_is_ignored_and_next_append_recovers(tmp_path, journal_on):
    path = tmp_path / "records.json"
    store = _seed(path)
    store.record_trajectory(_rec("a", 1))
    with pj.journal_path(path).open("ab") as handle:
        handle.write(b'{"v":1,"at":"x","records":[{"process_memory_id":"pm_trace_torn"')  # 被杀留下的半行，没有换行
    assert len(store._read()["records"]) == 4
    store.record_trajectory(_rec("a", 2))
    ids = [r["process_memory_id"] for r in store._read()["records"]]
    assert "pm_trace_a_2" in ids and "pm_trace_torn" not in ids and len(ids) == 5


def test_crash_between_base_replace_and_journal_removal_has_no_duplicates(tmp_path, journal_on):
    path = tmp_path / "records.json"
    store = _seed(path)
    for i in range(5):
        store.record_trajectory(_rec("d", i))
    store.record_capability_observation({"model_family": "fam", "task_archetype": "other", "phase": "observe", "outcome": "success",
                                         "verifier_kind": "automated_test", "status": "passed", "sample_id": "s"})
    saved = pj.journal_path(path).read_bytes()
    store.compact_journal()
    pj.journal_path(path).write_bytes(saved)  # 模拟：基线已替换，日志还没来得及删
    data = store._read()
    ids = [r.get("process_memory_id") for r in data["records"]]
    assert len(ids) == len(set(ids)) == 9
    assert data["profiles"]["fam|other|observe"]["sample_count"] == 1
    store.record_trajectory(_rec("d", 99))
    assert len(store._read()["records"]) == 10


def test_corrupt_base_is_never_overwritten_by_journal_compaction(tmp_path, journal_on):
    path = tmp_path / "records.json"
    store = _seed(path)
    store.record_trajectory(_rec("e", 1))
    path.write_text('{"schema": "x", "records": [{"broken', encoding="utf-8")
    broken = path.read_bytes()
    with pytest.raises(ValueError, match="process_memory_store_unreadable"):
        store.compact_journal()
    assert path.read_bytes() == broken
    path.write_text("garbage", encoding="utf-8")
    with pytest.raises(ValueError, match="process_memory_store_unreadable"):
        store.record_trajectory(_rec("e", 2))


def test_flag_turned_off_still_reads_and_folds_existing_journal(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    path = tmp_path / "records.json"
    store = _seed(path)
    store.record_trajectory(_rec("f", 1))
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")
    assert len(store._read()["records"]) == 4
    store.record_trajectory(_rec("f", 2))  # 关开关后的整库写：并入日志并删除它
    assert not pj.journal_path(path).exists()
    assert len(json.loads(path.read_text(encoding="utf-8"))["records"]) == 5


def test_five_processes_fifty_each_no_loss_no_damage(tmp_path):
    path = tmp_path / "records.json"
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "0"
    _seed(path)
    ctx = mp.get_context("fork")
    procs = [ctx.Process(target=_writer, args=(str(path), f"p{k}", 50)) for k in range(5)]
    [p.start() for p in procs]
    [p.join(120) for p in procs]
    assert all(p.exitcode == 0 for p in procs)
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "1"
    try:
        store = ProcessMemoryStore(path)
        ids = [r["process_memory_id"] for r in store._read()["records"]]
        assert len(ids) == 3 + 250 and len(set(ids)) == 253
        json.loads(path.read_text(encoding="utf-8"))  # 基线仍是完好的 JSON
        for line in pj.journal_path(path).read_text(encoding="utf-8").splitlines():
            json.loads(line)  # 日志每一行都完整
        store.compact_journal()
        assert len(json.loads(path.read_text(encoding="utf-8"))["records"]) == 253
    finally:
        os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "0"


def test_killed_mid_append_leaves_data_intact_and_next_write_recovers(tmp_path):
    path = tmp_path / "records.json"
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "0"
    _seed(path)
    ctx = mp.get_context("fork")
    for round_ in range(4):
        proc = ctx.Process(target=_loop_writer, args=(str(path), f"k{round_}"))
        proc.start()
        time.sleep(0.15 + 0.05 * round_)
        os.kill(proc.pid, signal.SIGKILL)
        proc.join(10)
    os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "1"
    try:
        store = ProcessMemoryStore(path)
        rows = store._read()["records"]
        assert len(rows) > 3 and len({r["process_memory_id"] for r in rows}) == len(rows)
        json.loads(path.read_text(encoding="utf-8"))
        store.record_trajectory(_rec("after", 1))
        assert "pm_trace_after_1" in [r["process_memory_id"] for r in store._read()["records"]]
        store.compact_journal()
        assert len(json.loads(path.read_text(encoding="utf-8"))["records"]) == len(rows) + 1
    finally:
        os.environ["EVOLVING_PROFILE_PROCESS_JOURNAL"] = "0"


def test_killed_mid_compaction_leaves_base_valid_and_tmp_is_swept(tmp_path, monkeypatch):
    path = tmp_path / "records.json"
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")
    store = ProcessMemoryStore(path)
    for i in range(200):
        store.record_trajectory(_rec("big", i, "z" * 4000))
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    for i in range(30):
        store.record_trajectory(_rec("j", i))
    expected = len(store._read()["records"])
    ctx = mp.get_context("fork")
    for delay in (0.001, 0.004, 0.01):
        proc = ctx.Process(target=_compact_forever, args=(str(path),))
        proc.start()
        time.sleep(delay)
        os.kill(proc.pid, signal.SIGKILL)
        proc.join(10)
        data = json.loads(path.read_text(encoding="utf-8"))  # 任何时刻基线都是完整 JSON
        assert len(ProcessMemoryStore(path)._read()["records"]) == expected
        assert len(data["records"]) in {200, expected}
    leftovers = list(tmp_path.glob("process-memory-*.tmp"))
    swept = pj.sweep_stale_tmp(tmp_path, max_age_s=0, held=lambda p: False)
    assert len(swept["moved"]) == len(leftovers)
    assert not list(tmp_path.glob("process-memory-*.tmp"))


def test_stale_tmp_moved_not_deleted_fresh_and_held_left_alone(tmp_path):
    old, fresh, held = (tmp_path / f"process-memory-{n}.tmp" for n in ("old", "fresh", "held"))
    for p in (old, fresh, held):
        p.write_text("{partial", encoding="utf-8")
    past = time.time() - 7200
    os.utime(old, (past, past)); os.utime(held, (past, past))
    result = pj.sweep_stale_tmp(tmp_path, held=lambda p: p.name == "process-memory-held.tmp")
    assert result["moved"] == ["process-memory-old.tmp"]
    assert (tmp_path / pj.QUARANTINE_DIR / "process-memory-old.tmp").read_text(encoding="utf-8") == "{partial"
    assert fresh.exists() and held.exists() and not old.exists()


def test_quarantine_is_bounded_by_count_and_age(tmp_path):
    q = tmp_path / pj.QUARANTINE_DIR
    q.mkdir()
    now = time.time()
    for i in range(8):
        f = q / f"process-memory-{i}.tmp"
        f.write_text("x"); os.utime(f, (now - i * 60, now - i * 60))
    ancient = q / "process-memory-ancient.tmp"
    ancient.write_text("x"); os.utime(ancient, (now - 9 * 86400, now - 9 * 86400))
    result = pj.sweep_stale_tmp(tmp_path)
    left = sorted(p.name for p in q.glob("*.tmp"))
    assert len(left) == pj.QUARANTINE_MAX_FILES and "process-memory-ancient.tmp" not in left
    assert len(result["pruned"]) == 4


def test_store_sweeps_before_write_and_on_first_use(tmp_path):
    import lib.process_memory as pm
    stale = tmp_path / "process-memory-crash.tmp"
    stale.write_text("{partial", encoding="utf-8")
    past = time.time() - 7200
    os.utime(stale, (past, past))
    pm._SWEPT_DIRS.discard(str(tmp_path))
    ProcessMemoryStore(tmp_path / "records.json")  # 第一次使用就清
    assert not stale.exists() and (tmp_path / pj.QUARANTINE_DIR / "process-memory-crash.tmp").exists()
    later = tmp_path / "process-memory-later.tmp"
    later.write_text("{partial", encoding="utf-8")
    os.utime(later, (past, past))
    ProcessMemoryStore(tmp_path / "records.json").record_trajectory(_rec("s", 1))  # 之后每次写入前也清
    assert not later.exists()


def test_sweep_can_be_disabled(tmp_path, monkeypatch):
    stale = tmp_path / "process-memory-crash.tmp"
    stale.write_text("{partial", encoding="utf-8")
    past = time.time() - 7200
    os.utime(stale, (past, past))
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_TMP_SWEEP", "0")
    ProcessMemoryStore(tmp_path / "records.json").record_trajectory(_rec("s", 1))
    assert stale.exists()


def test_search_view_stays_current_across_journal_appends(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")
    path = tmp_path / "records.json"
    store = _seed(path, 4)
    view = psv.SearchView(psv.view_path_for(path), path)
    assert view.is_current()
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    store.record_trajectory(_rec("v", 1, "分页过滤偏移的新经验"))
    assert pj.journal_path(path).exists() and view.is_current() and view.total() == 5
    store.record_trajectory(_rec("v", 2, "tool=find_sources; outcome=ambiguous"))
    assert view.is_current() and view.total() == 6
    loaded = view.load()
    assert "pm_trace_v_1" in loaded["all_ids"] and "pm_trace_v_2" in loaded["all_ids"]
    # 外部进程（旧代码）直接改基线或日志：视图自愈重建
    store.compact_journal()
    assert not view.is_current() or view.total() == 6
    page = store.search_page("分页 过滤 偏移", include_unverified=True)
    assert "pm_trace_v_1" in [r["process_memory_id"] for r in page["records"]]


_OBS = {"model_family": "fam", "task_archetype": "other", "phase": "observe", "outcome": "success",
        "verifier_kind": "automated_test", "status": "passed"}


def _old_code_rewrites_baseline(path, mutate):
    """模拟不认识日志的旧副本：只读基线、改画像键、整文件重写基线（日志原样留着）。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    time.sleep(0.01)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _seed_base_then_journal(path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")
    store = _seed(path)
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    return store


def test_old_code_rewriting_base_wins_over_stale_journal_profile(tmp_path, monkeypatch):
    path = tmp_path / "records.json"
    store = _seed_base_then_journal(path, monkeypatch)
    store.record_capability_observation(dict(_OBS, sample_id="s1"))  # 基线里没有该键，日志里 sample_count=1
    key = "fam|other|observe"
    time.sleep(0.01)

    def mutate(data):
        data.setdefault("profiles", {})[key] = {"sample_count": 7, "success_count": 7, "failure_count": 0,
                                               "last_observed_at": "2999-01-01T00:00:00+00:00"}
    _old_code_rewrites_baseline(path, mutate)
    assert store.capability_profile("fam", "other", "observe")["sample_count"] == 7
    store.compact_journal()  # 压实后仍是新值，不回退
    assert json.loads(path.read_text(encoding="utf-8"))["profiles"][key]["sample_count"] == 7
    assert store.capability_profile("fam", "other", "observe")["sample_count"] == 7


def test_untouched_profile_keys_still_come_from_journal_after_old_rewrite(tmp_path, monkeypatch):
    path = tmp_path / "records.json"
    store = _seed_base_then_journal(path, monkeypatch)
    store.record_capability_observation(dict(_OBS, sample_id="s1", task_archetype="alpha"))
    _old_code_rewrites_baseline(path, lambda d: d.setdefault("profiles", {}).setdefault("other|key", {"sample_count": 1}))
    assert store.capability_profile("fam", "alpha", "observe")["sample_count"] == 1  # 旧代码没碰这个键，日志里的仍然有效
    # 之后的新提交（基线没再变）照常覆盖
    store.record_capability_observation(dict(_OBS, sample_id="s2", task_archetype="alpha"))
    assert store.capability_profile("fam", "alpha", "observe")["sample_count"] == 2


def test_legacy_commit_without_base_stamp_keeps_overwrite_behaviour(tmp_path, monkeypatch):
    path = tmp_path / "records.json"
    _seed_base_then_journal(path, monkeypatch)
    key = "k"
    base = json.loads(path.read_text(encoding="utf-8"))
    base["profiles"] = {key: {"sample_count": 9, "last_observed_at": "2999-01-01"}}
    merged = pj.merge_into(base, [{"records": [], "profiles": {key: {"sample_count": 1}}}], base_mtime=10**30)
    assert merged["profiles"][key]["sample_count"] == 1


def test_journal_and_view_together_keep_profile_commit_incremental(tmp_path, monkeypatch):
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", "1")
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "0")
    path = tmp_path / "records.json"
    store = _seed(path, 3)
    view = psv.SearchView(psv.view_path_for(path), path)
    assert view.is_current()
    rebuilds = []
    real_rebuild = psv.SearchView.rebuild
    monkeypatch.setattr(psv.SearchView, "rebuild", lambda self, *a, **k: (rebuilds.append(1), real_rebuild(self, *a, **k))[1])
    monkeypatch.setenv("EVOLVING_PROFILE_PROCESS_JOURNAL", "1")
    store.record_capability_observation(dict(_OBS, sample_id="s1"))
    assert view.is_current() and view.total() == 4 and not rebuilds  # 没有整库重建
    assert view.profiles()["fam|other|observe"]["sample_count"] == 1
    store.record_capability_observation(dict(_OBS, sample_id="s2"))
    assert view.profiles()["fam|other|observe"]["sample_count"] == 2 and not rebuilds
    assert store.capability_profile("fam", "other", "observe")["sample_count"] == 2


def test_layer_rollback_refuses_unreadable_base(tmp_path):
    from lib import process_layers
    path = tmp_path / "records.json"
    path.write_text("{not json", encoding="utf-8")
    store = ProcessMemoryStore(path)
    with pytest.raises(ValueError, match="process_memory_store_unreadable"):
        process_layers.rollback_skill_lineage(store, "x", 1)
    assert path.read_text(encoding="utf-8") == "{not json"


def test_journal_and_view_default_to_on(monkeypatch):
    # A host that starts the MCP server without the launcher must not rewrite the whole store per call.
    from lib import process_search_view
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_JOURNAL", raising=False)
    monkeypatch.delenv("EVOLVING_PROFILE_PROCESS_SEARCH_VIEW", raising=False)
    assert pj.journal_enabled() and process_search_view.view_enabled()
