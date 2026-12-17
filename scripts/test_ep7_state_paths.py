"""7.0 状态清单的口径一致性：受保护路径、备份清单、保留策略读同一份数据，受保护路径消失必须告警。"""
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hw = load("ep_health_watch", "ep-health-watch.py")
ep7 = load("ep7_state_paths", "ep7_state_paths.py")


def run(home, manifest):
    return hw.check_protected_paths(plist_dir=home / "Library" / "LaunchAgents", manifest=manifest, home=home)


def test_ep7_state_is_protected_once_it_exists(tmp_path):
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    state = home / ".evolving-profile"
    bank = state / "eval/memory-golden" / ("gold" + "en.jsonl")
    bank.parent.mkdir(parents=True)
    bank.write_text("{}\n")
    (state / "audit/turn-traces").mkdir(parents=True)
    manifest = state / "state" / "protected-paths.json"
    assert run(home, manifest)["status"] == "ok"
    recorded = json.loads(manifest.read_text())["paths"]
    assert str(bank) in recorded and str(state / "audit/turn-traces") in recorded
    assert recorded[str(bank)]["referenced_by"] == ["ep7-state"]
    # 没出现过的路径（例如还没生成的 mechanisms/）不告警
    assert str(state / "mechanisms") not in recorded
    bank.unlink()
    out = run(home, manifest)
    assert out["status"] == "critical" and str(bank) in out["details"]["missing"]


def test_backed_up_state_is_protected():
    for rel in (*ep7.BACKUP_FILES, *ep7.BACKUP_TREES):
        if rel in ep7.PROTECTED_EXEMPT:
            continue
        assert any(rel == p or rel.startswith(p + "/") for p in ep7.PROTECTED), rel


def test_protected_state_is_backed_up():
    for rel in ep7.PROTECTED:
        covered = rel in ep7.BACKUP_FILES or rel in ep7.BACKUP_TREES \
            or any(f.startswith(rel + "/") for f in ep7.BACKUP_FILES) \
            or any(t.startswith(rel + "/") or rel.startswith(t + "/") for t in ep7.BACKUP_TREES)
        assert covered, rel


def test_lists_have_no_duplicates_or_absolute_paths():
    assert len(set(ep7.BACKUP_FILES)) == len(ep7.BACKUP_FILES) and len(set(ep7.PROTECTED)) == len(ep7.PROTECTED)
    for rel in (*ep7.BACKUP_FILES, *ep7.BACKUP_TREES, *ep7.PROTECTED, *ep7.NOT_BACKED_UP):
        assert not rel.startswith("/") and ".." not in rel.split("/")


def test_scratch_prefix_pattern_covers_numbered_work_dirs(tmp_path):
    state = tmp_path
    (state / "eval/memory-golden/work-b").mkdir(parents=True)
    (state / "eval/memory-golden/work-b/x.py").write_text("1")
    (state / "eval/memory-golden/worker").mkdir()
    (state / "eval/memory-golden/other").mkdir()
    (state / "eval/memory-golden/other/y.bin").write_text("1")
    assert ep7.uncovered(state) == ["eval/memory-golden/other/y.bin"]


def test_rebuild_after_restore_lists_derived_artifacts_not_in_backup():
    assert "process-memory/records.search-view.sqlite" in ep7.REBUILD_AFTER_RESTORE
    for rel in ep7.REBUILD_AFTER_RESTORE:
        assert not ep7.is_backed_up(rel), rel  # 派生物不进备份，恢复后重建
        assert not rel.startswith("/") and ".." not in rel.split("/")


def test_process_memory_journal_and_other_70_state_files_are_backed_up_and_scanned(tmp_path):
    for rel in ("process-memory/records.journal.jsonl", "process-memory/records.untrusted.json",
                "process-memory/records.distill-gate.jsonl", "intents/forward-intents.jsonl",
                "guidance-v1/preference-conflicts/decisions.jsonl", "audit/synthetic-sessions.jsonl"):
        assert ep7.is_backed_up(rel), rel
    for root in ("process-memory", "intents", "guidance-v1/preference-conflicts"):
        assert root in ep7.SCAN_ROOTS
    state = tmp_path / "state"
    for rel, body in (("process-memory/records.json", "{}"), ("process-memory/records.json.lock", ""),
                      ("process-memory/records.journal.jsonl", "{}\n"), ("process-memory/records.search-view.sqlite", "x"),
                      ("process-memory/workspaces/w1/a.json", "{}"), ("process-memory/quarantine-tmp/process-memory-x.tmp", "x"),
                      ("intents/forward-intents.jsonl", "{}\n"), ("guidance-v1/preference-conflicts/decisions.jsonl", "{}\n"),
                      ("intents/new-store.sqlite", "x")):
        path = state / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    assert ep7.uncovered(state) == ["intents/new-store.sqlite"]  # 新增而没登记的文件会被报出来


def test_golden_directory_top_level_files_are_backed_up_but_scratch_subdirs_are_not(tmp_path):
    assert ep7.is_backed_up("eval/memory-golden/staged-v2.jsonl") and ep7.is_backed_up("eval/memory-golden/fixes-pending.json")
    assert not ep7.is_backed_up("eval/memory-golden/work/draft.json")          # 子目录里的草稿不算
    assert not ep7.is_backed_up("eval/memory-golden/validate.py")
    state = tmp_path / "state"
    for rel in ("eval/memory-golden/staged-v2.jsonl", "eval/memory-golden/work/draft.json", "eval/memory-golden/results/r.json"):
        path = state / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    assert ep7.uncovered(state) == []
