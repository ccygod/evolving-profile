"""EP 7.0 保留策略：轨迹压缩归档不删、评测结果全留、worker-runs/_archive 过期只出清单（删除类默认关）。临时目录，不碰真实状态。"""
import gzip
import importlib.util
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ep_trace_lifecycle", HERE / "ep-trace-lifecycle.py")
tl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tl)

DAY = 86400
NOW = time.time()


def fresh_stats():
    keys = ["turn_traces_compressed", "turn_traces_bytes", "eval_results_compressed", "worker_run_archive_deleted"]
    stats = {k: 0 for k in keys}
    stats["errors"] = []
    return stats


def make_file(path: Path, text="x" * 100, age_days=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    t = NOW - age_days * DAY
    os.utime(path, (t, t))
    return path


def day_name(days_ago):
    return time.strftime("%Y-%m-%d", time.gmtime(NOW - days_ago * DAY))


def test_default_policy_values():
    assert tl.DEFAULT_POLICY["turn_traces"]["compress_after_days"] == 180
    assert tl.DEFAULT_POLICY["eval_results"] == {"keep_days": None, "compress_after_days": None}
    archive = tl.DEFAULT_POLICY["worker_run_archive"]
    assert archive["delete_after_days"] == 90 and archive["delete_enabled"] is False


def test_policy_file_overrides_only_known_keys(tmp_path):
    cfg = tmp_path / "config" / "trace-retention.json"
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"turn_traces": {"compress_after_days": 30, "bogus": 1},
                               "worker_run_archive": {"delete_enabled": True}, "unknown_section": {"a": 1}}))
    policy = tl.load_policy(tmp_path)
    assert policy["turn_traces"] == {"compress_after_days": 30}
    assert policy["worker_run_archive"]["delete_enabled"] is True and policy["worker_run_archive"]["delete_after_days"] == 90
    assert "unknown_section" not in policy
    assert tl.load_policy(tmp_path / "missing")["turn_traces"]["compress_after_days"] == 180


def test_old_turn_traces_are_compressed_not_deleted(tmp_path):
    traces = tmp_path / "audit" / "turn-traces"
    body = '{"kind":"injection"}\n' * 50
    old = make_file(traces / f"{day_name(200)}.jsonl", body, 200)
    edge = make_file(traces / f"{day_name(100)}.jsonl", body, 100)
    today = make_file(traces / f"{day_name(0)}.jsonl", body, 0)
    stats = fresh_stats()
    tl.turn_traces(tmp_path, NOW, False, tl.load_policy(tmp_path), stats)
    archived = traces / "archive" / f"{old.name}.gz"
    assert not old.exists() and archived.is_file()
    assert gzip.decompress(archived.read_bytes()).decode() == body          # 内容逐字节一致
    assert edge.exists() and today.exists()
    assert stats["turn_traces_compressed"] == 1 and stats["errors"] == []


def test_turn_traces_dry_run_changes_nothing(tmp_path):
    traces = tmp_path / "audit" / "turn-traces"
    old = make_file(traces / f"{day_name(300)}.jsonl", "a\n", 300)
    stats = fresh_stats()
    tl.turn_traces(tmp_path, NOW, True, tl.load_policy(tmp_path), stats)
    assert old.exists() and not (traces / "archive").exists() and stats["turn_traces_compressed"] == 1


def test_turn_traces_ignores_other_names_and_disabled_policy(tmp_path):
    traces = tmp_path / "audit" / "turn-traces"
    odd = make_file(traces / "notes.jsonl", "a", 400)
    old = make_file(traces / f"{day_name(400)}.jsonl", "a", 400)
    policy = tl.load_policy(tmp_path)
    policy["turn_traces"]["compress_after_days"] = None
    stats = fresh_stats()
    tl.turn_traces(tmp_path, NOW, False, policy, stats)
    assert odd.exists() and old.exists()
    policy["turn_traces"]["compress_after_days"] = 180
    tl.turn_traces(tmp_path, NOW, False, policy, stats)
    assert odd.exists() and not old.exists()


def test_eval_results_are_kept_in_full_by_default(tmp_path):
    results = tmp_path / "eval" / "memory-golden" / "results"
    for i in range(3):
        make_file(results / f"2025010{i}T000000.json", "{}", 700)
    stats = fresh_stats()
    stats.update(eval_results_kept=0, eval_results_kept_bytes=0)
    tl.eval_results(tmp_path, NOW, False, tl.load_policy(tmp_path), stats)
    assert len(list(results.glob("*.json"))) == 3 and stats["eval_results_kept"] == 3 and stats["eval_results_compressed"] == 0


def test_eval_results_can_be_compressed_when_configured(tmp_path):
    results = tmp_path / "eval" / "memory-golden" / "results"
    make_file(results / "a.json", '{"k":1}', 700)
    make_file(results / "b.json", '{"k":2}', 1)
    policy = tl.load_policy(tmp_path)
    policy["eval_results"]["compress_after_days"] = 365
    stats = fresh_stats()
    stats.update(eval_results_kept=0, eval_results_kept_bytes=0)
    tl.eval_results(tmp_path, NOW, False, policy, stats)
    assert (results / "a.json.gz").is_file() and not (results / "a.json").exists() and (results / "b.json").exists()
    assert gzip.decompress((results / "a.json.gz").read_bytes()) == b'{"k":1}'


def archive_dir(tmp_path, ages):
    adir = tmp_path / "guidance-v1" / "worker-runs" / "_archive"
    return [make_file(adir / f"run{i:03d}.tar.gz", "z" * 1000, age) for i, age in enumerate(ages)]


def stats_with_archive():
    s = fresh_stats()
    s.update(worker_run_archive_deleted=0)
    return s


def test_worker_archive_expiry_lists_but_does_not_delete_by_default(tmp_path):
    files = archive_dir(tmp_path, [200, 120, 95, 80, 10, 1])
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"]["keep_newest"] = 0
    stats = stats_with_archive()
    tl.worker_run_archive(tmp_path, NOW, False, policy, stats)
    assert all(f.exists() for f in files)                      # 默认一个也不删
    assert stats["worker_run_archive_candidates"] == 3 and stats["worker_run_archive_deletion"].startswith("off")
    listing = json.loads((tmp_path / "state" / "retention-candidates.json").read_text())
    assert {Path(c["path"]).name for c in listing["candidates"]} == {"run000.tar.gz", "run001.tar.gz", "run002.tar.gz"}
    assert listing["deletion"].startswith("off")


def test_worker_archive_delete_switch_deletes_only_expired(tmp_path):
    files = archive_dir(tmp_path, [200, 120, 95, 80, 10, 1])
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"].update(delete_enabled=True, keep_newest=0)
    stats = stats_with_archive()
    tl.worker_run_archive(tmp_path, NOW, False, policy, stats)
    assert [f.exists() for f in files] == [False, False, False, True, True, True]
    assert stats["worker_run_archive_deleted"] == 3


def test_worker_archive_cli_flag_switches_deletion_on(tmp_path):
    files = archive_dir(tmp_path, [200, 1])
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"]["keep_newest"] = 0
    tl.worker_run_archive(tmp_path, NOW, False, policy, stats_with_archive(), enable_delete=True)
    assert [f.exists() for f in files] == [False, True]


def test_worker_archive_dry_run_never_deletes_even_when_enabled(tmp_path):
    files = archive_dir(tmp_path, [200])
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"].update(delete_enabled=True, keep_newest=0)
    tl.worker_run_archive(tmp_path, NOW, True, policy, stats_with_archive())
    assert files[0].exists() and not (tmp_path / "state" / "retention-candidates.json").exists()


def test_worker_archive_respects_protected_paths_and_keeps_newest(tmp_path):
    files = archive_dir(tmp_path, [300, 250, 200])
    guard = tmp_path / "state" / "protected-paths.json"
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text(json.dumps({"paths": {str(files[0]): {}}}))
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"].update(delete_enabled=True, keep_newest=1)
    tl.worker_run_archive(tmp_path, NOW, False, policy, stats_with_archive())
    # 最旧的受保护，最新的（按修改时间）保留，只有中间那份被删
    assert files[0].exists()
    assert not files[1].exists()


def test_worker_archive_size_cap_adds_oldest_first_candidates(tmp_path):
    files = archive_dir(tmp_path, [50, 40, 30, 20])
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"].update(max_total_gb=2500 / 1024 ** 3, keep_newest=0)
    stats = stats_with_archive()
    tl.worker_run_archive(tmp_path, NOW, False, policy, stats)
    listing = json.loads((tmp_path / "state" / "retention-candidates.json").read_text())
    assert [Path(c["path"]).name for c in listing["candidates"]] == ["run000.tar.gz", "run001.tar.gz"]
    assert all(f.exists() for f in files)
    assert all("above" in c["reason"] for c in listing["candidates"])


def test_main_dry_run_end_to_end(tmp_path, monkeypatch, capsys):
    traces = tmp_path / "audit" / "turn-traces"
    make_file(traces / f"{day_name(500)}.jsonl", "a\n", 500)
    monkeypatch.setattr(sys, "argv", ["ep-trace-lifecycle.py", "--dry-run", "--root", str(tmp_path)])
    assert tl.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["stats"]["turn_traces_compressed"] == 1
    assert out["policy"]["worker_run_archive"]["delete_enabled"] is False
    assert (traces / f"{day_name(500)}.jsonl").exists()


def test_worker_archive_age_uses_packing_time_in_file_name(tmp_path):
    # 修改时间被迁移刷新成“刚刚”，但文件名记着 100 天前打的包：应按文件名算，过期。
    adir = tmp_path / "guidance-v1" / "worker-runs" / "_archive"
    adir.mkdir(parents=True)
    old_name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(NOW - 100 * 86400)) + ".tar.gz"
    new_name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(NOW - 2 * 86400)) + ".tar.gz"
    for name in (old_name, new_name, "unnamed.tar.gz"):
        (adir / name).write_bytes(b"x")
        os.utime(adir / name, (NOW - 3600, NOW - 3600))
    policy = tl.load_policy(tmp_path)
    policy["worker_run_archive"].update(delete_enabled=True, keep_newest=0, delete_after_days=30)
    stats = stats_with_archive()
    tl.worker_run_archive(tmp_path, NOW, False, policy, stats)
    assert not (adir / old_name).exists()
    assert (adir / new_name).exists() and (adir / "unnamed.tar.gz").exists()


def workspace_file(root, name, age_days, *, updated_days=None, pad=600_000):
    d = root / "process-memory" / "workspaces"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name}.json"
    updated = tl.datetime.fromtimestamp(NOW - (updated_days if updated_days is not None else age_days) * tl.DAY, tl.timezone.utc)
    p.write_text(json.dumps({"workspace_id": name, "updated_at": updated.isoformat(), "candidate_annotations": "x" * pad,
                             "relevance_audit": {}}))
    os.utime(p, (NOW - age_days * tl.DAY,) * 2)
    return p


def run_workspaces(root):
    stats = defaultdict(int)
    tl.workspaces(root, NOW, False, True, stats)
    return stats


def test_workspace_is_not_rewritten_when_nothing_changes_and_keeps_its_age(tmp_path):
    p = workspace_file(tmp_path, "a", 3)
    assert run_workspaces(tmp_path)["workspaces_slimmed"] == 1     # once: compact separators
    assert abs(p.stat().st_mtime - (NOW - 3 * tl.DAY)) < 1
    inode = p.stat().st_ino
    assert run_workspaces(tmp_path)["workspaces_slimmed"] == 0 and p.stat().st_ino == inode


def test_workspace_whose_file_time_was_refreshed_is_archived_by_its_own_date(tmp_path):
    p = workspace_file(tmp_path, "b", 1, updated_days=20)
    young = workspace_file(tmp_path, "c", 1, updated_days=2)
    assert run_workspaces(tmp_path)["workspaces_archived"] == 1
    gz = p.parent / "archive" / "b.json.gz"
    assert not p.exists() and young.exists() and json.loads(gzip.decompress(gz.read_bytes()))["workspace_id"] == "b"
    assert abs(gz.stat().st_mtime - (NOW - 20 * tl.DAY)) < 1        # the archive's own expiry counts from the last use
