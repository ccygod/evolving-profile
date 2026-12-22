"""7.0 新状态进入备份：清单、归档路径白名单、配置密钥筛查、覆盖检查，以及备份必须加密的脚本约束。全部用临时目录。"""
import importlib.util
import json
import sqlite3
import tarfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("backup_sidecars", HERE / "backup-data-sidecars.py")
bs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bs)
ep7 = bs.ep7


def make_state(root: Path) -> None:
    def w(rel, text="{}\n"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    w("eval/memory-golden/golden.jsonl", '{"id":"q1"}\n')
    w("eval/memory-golden/results/20260101T000000.json", '{"kind":"run"}')
    w("eval/memory-golden/results/results.jsonl", '{"label":"x"}\n')
    w("eval/memory-golden/work/draft.py", "print(1)\n")  # 临时草稿：有意不备份
    w("eval/utility/router-shadow.jsonl", '{"d":1}\n')
    w("eval/utility/replay/r1.json", '{"turn":"t"}')
    w("audit/turn-traces/2026-01-01.jsonl", '{"kind":"injection"}\n')
    w("model-tiers/calibration.json", '{"m":1}')
    w("mechanisms/verification.json", '{"a":1}')
    w("knowledge-plane/merge-ledger.jsonl", '{"id":"l1"}\n')
    w("guidance-v1/preference-review-queue.json", '{"items":[]}')
    w("guidance-v1/preference-backfill/batch-1/before.json", '{"rows":[]}')
    w("runtime/config/eval-gate.json", '{"protected_paths":[]}')
    w("runtime/config/utility.json", '{"replay":{"model_env":{"api_key":"EP_UTILITY_REPLAY_API_KEY"}}}')
    w("runtime/config/model-tiers.json", '{"api_key":"' + "sk" + '-abcdefghijklmnopqrstuv"}')  # 含密钥：整份跳过
    db = root / "eval/outcome-signals/signals.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.execute("create table s(id integer)")
        conn.execute("insert into s values (1)")


@pytest.fixture()
def built(tmp_path):
    state = tmp_path / "state"
    make_state(state)
    out = tmp_path / "out" / "data.tar.gz"
    report = tmp_path / "out" / "report.json"
    result = bs.build(state, tmp_path / "home", out, report)
    with tarfile.open(out, "r:gz") as archive:
        names = set(archive.getnames())
        manifest = json.load(archive.extractfile("DATA_MANIFEST.json"))
    return state, names, manifest, result, out


def test_new_state_is_archived(built):
    _, names, _, _, _ = built
    for expected in ("ep/eval/memory-golden/golden.jsonl", "ep/eval/memory-golden/results/20260101T000000.json",
                     "ep/eval/memory-golden/results/results.jsonl", "ep/eval/outcome-signals/signals.sqlite",
                     "ep/eval/utility/router-shadow.jsonl", "ep/eval/utility/replay/r1.json",
                     "ep/audit/turn-traces/2026-01-01.jsonl", "ep/model-tiers/calibration.json",
                     "ep/mechanisms/verification.json", "ep/knowledge-plane/merge-ledger.jsonl",
                     "ep/guidance-v1/preference-review-queue.json",
                     "ep/guidance-v1/preference-backfill/batch-1/before.json",
                     "ep/config-7/eval-gate.json", "ep/config-7/utility.json"):
        assert expected in names, expected


def test_scratch_and_secret_config_are_left_out(built):
    _, names, manifest, _, _ = built
    assert "ep/eval/memory-golden/work/draft.py" not in names
    assert "ep/config-7/model-tiers.json" not in names
    assert manifest["ep7_state"]["config_skipped_for_secret_like_content"] == ["model-tiers.json"]
    assert "eval/memory-golden/work*" in manifest["ep7_state"]["not_backed_up_by_design"]


def test_archive_verifies_and_sqlite_is_a_consistent_snapshot(built):
    _, _, _, result, out = built
    verified = bs.verify_archive(out)
    assert verified["verified_file_count"] == result["verified_file_count"] > 10


def test_restore_instructions_cover_new_state(built):
    _, _, manifest, _, _ = built
    text = " ".join(manifest["restore"]["order"])
    assert "ep/eval/memory-golden" in text and "ep/audit/turn-traces" in text and "preference-backfill" in text


def test_permitted_archive_path_accepts_only_listed_new_paths():
    ok = bs.permitted_archive_path
    assert ok("ep/eval/memory-golden/results/a.json")
    assert ok("ep/audit/turn-traces/2026-01-01.jsonl.gz")
    assert ok("ep/config-7/eval-gate.json")
    assert not ok("ep/config-7/evil.json")
    assert not ok("ep/config-7/sub/eval-gate.json")
    assert not ok("ep/eval/memory-golden/results/.hidden.json")
    assert not ok("ep/eval/memory-golden/results/a.bak.json")
    assert not ok("ep/eval/memory-golden/work/draft.py")
    assert not ok("ep/eval/ep4-quality-20260927/anything.json")
    assert not ok("ep/audit/turn-traces/../../x.jsonl")


def test_every_listed_path_is_permitted():
    for rel in ep7.BACKUP_FILES:
        assert bs.permitted_archive_path("ep/" + rel), rel
    for tree, suffixes in ep7.BACKUP_TREES.items():
        for suffix in suffixes:
            assert bs.permitted_archive_path(f"ep/{tree}/x{suffix}"), (tree, suffix)


def test_coverage_check_flags_unlisted_new_state(tmp_path):
    state = tmp_path / "s"
    make_state(state)
    assert ep7.uncovered(state) == []
    (state / "model-tiers" / "surprise.dat").write_text("x")
    (state / "eval/utility/new-ledger.sqlite3").write_text("x")
    assert set(ep7.uncovered(state)) == {"model-tiers/surprise.dat", "eval/utility/new-ledger.sqlite3"}


def test_secret_screen_allows_env_names_and_flags_real_secrets():
    assert not ep7.config_has_secret('{"replay":{"api_key":"EP_UTILITY_REPLAY_API_KEY","h":"x-api-key"}}')
    assert ep7.config_has_secret('{"api_key":"0123456789abcdef0123456789abcdef"}')
    assert ep7.config_has_secret("not json")


def test_backup_script_never_leaves_an_unencrypted_sidecar_archive():
    """个人信息（题库）只能经加密落盘：tar 模式必须先 openssl 加密再删明文，CAS 模式走 AES-GCM。"""
    text = (HERE / "evolving-profile-backup.zsh").read_text(encoding="utf-8")
    assert 'openssl enc -aes-256-cbc' in text and 'rm -f "$config_archive"' in text
    assert text.index('openssl enc -aes-256-cbc -salt -pbkdf2 -iter 600000 -md sha256 -in "$config_archive"') < text.index('rm -f "$config_archive"', text.index("encrypted=\"$target/evolving-profile-config"))
    assert 'encrypted_data_sidecars_backup' in text
    assert "AES-256-GCM" in (HERE / "backup-data-sidecars.py").read_text(encoding="utf-8")
    assert "operational_credential_files_included" in (HERE / "backup-data-sidecars.py").read_text(encoding="utf-8")


def test_top_level_golden_work_files_are_archived_but_scratch_dir_is_not(tmp_path):
    state = tmp_path / "state"
    make_state(state)
    for rel, text in (("eval/memory-golden/candidates-v9.jsonl", '{"id":"c"}\n'), ("eval/memory-golden/fixes-v9.json", "{}")):
        path = state / rel
        path.write_text(text, encoding="utf-8")
    out = tmp_path / "out" / "data.tar.gz"
    bs.build(state, tmp_path / "home", out, tmp_path / "out" / "report.json")
    with tarfile.open(out, "r:gz") as archive:
        names = set(archive.getnames())
    assert "ep/eval/memory-golden/candidates-v9.jsonl" in names and "ep/eval/memory-golden/fixes-v9.json" in names
    assert "ep/eval/memory-golden/work/draft.py" not in names
    assert bs.permitted_archive_path("ep/eval/memory-golden/candidates-v9.jsonl")
    assert not bs.permitted_archive_path("ep/eval/memory-golden/work/x.json")


def test_core_snapshot_and_flat_dir_do_not_duplicate_an_archive_path(tmp_path):
    """Regression: a BACKUP_FILES entry frozen into the core snapshot is also hit by the flat-dir pass. The duplicate row
    made the CAS ingest unlink the staged copy and the second ingest fail (the daily backup exited 1)."""
    import ep_cas
    state = tmp_path / "state"
    make_state(state)
    core = tmp_path / "core"
    bs.freeze_core(state, core)
    key = tmp_path / "key"
    key.write_text("passphrase-for-test\n")
    key.chmod(0o600)
    store = ep_cas.Store(tmp_path / "cas", key)
    out = tmp_path / "out" / "set.cas-set.enc"
    bs.build(state, tmp_path / "home", out, tmp_path / "out" / "report.json", core_snapshot=core, cas=store)
    paths = [r["archive_path"] for r in store.read_set(out)["files"]]
    assert len(paths) == len(set(paths))
    assert "ep/eval/memory-golden/" + "golden.jsonl" in paths


def test_summary_index_store_is_backed_up_with_rows_still_in_the_wal(tmp_path):
    """库里最近的写入可能还在 WAL 里；归档必须含这些行，并从行里找出证据来源路径。"""
    state = tmp_path / "state"
    (state / "context").mkdir(parents=True)
    source = state / "claude-code/rollouts/rollout-2026-01-01-00000000-0000-4000-8000-000000000001.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({"type": "session_meta", "payload": {"id": "00000000-0000-4000-8000-000000000001"}}) + "\n", encoding="utf-8")
    db = sqlite3.connect(state / "context/context-index.sqlite", isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE sessions(seq INTEGER PRIMARY KEY,data TEXT)")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.execute("INSERT INTO sessions(data) VALUES(?)", (json.dumps({"raw_source_files": [str(source)]}),))
    out = tmp_path / "out/data.tar.gz"
    bs.build(state, tmp_path / "home", out, tmp_path / "out/report.json")
    db.close()
    assert bs.permitted_archive_path("ep/context/context-index.sqlite")
    with tarfile.open(out, "r:gz") as archive:
        archive.extract("ep/context/context-index.sqlite", tmp_path / "restored", filter="data")
        manifest = json.load(archive.extractfile("DATA_MANIFEST.json"))
    with sqlite3.connect(tmp_path / "restored/ep/context/context-index.sqlite") as copy:
        assert copy.execute("SELECT count(*) FROM sessions").fetchone() == (1,)
    assert {(r["category"], r["snapshot"]["method"]) for r in manifest["files"] if r["archive_path"].endswith("context-index.sqlite")} == {
        ("sqlite_data", "sqlite_online_backup")}
    values = list(bs.staged_documents(Path("context-index.sqlite"), tmp_path / "restored/ep/context/context-index.sqlite"))
    paths, ids = set(), set()
    bs.references(values[0], paths, ids)
    assert paths == {str(source)}
