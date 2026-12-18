"""backup-retention: complete sets are pruned by age/count as before; a run that never completed is cleaned up once stale."""
import importlib.util
import os
import time
from pathlib import Path

spec = importlib.util.spec_from_file_location("backup_retention", Path(__file__).with_name("backup-retention.py"))
br = importlib.util.module_from_spec(spec)
spec.loader.exec_module(br)


def make(directory, stamp, *, complete, age_hours=1):
    files = [f"evolving-profile-db-{stamp}.dump", f"evolving-profile-capture-{stamp}.sqlite.gz.enc"]
    if complete:
        files += [f"evolving-profile-complete-{stamp}.ok", f"SHA256SUMS-{stamp}"]
    for name in files:
        path = directory / name
        path.write_text("x")
        old = time.time() - age_hours * 3600
        os.utime(path, (old, old))
    return files


def test_stale_incomplete_run_is_removed_but_a_recent_or_partial_one_is_kept(tmp_path):
    make(tmp_path, "20260101-032500", complete=True)
    stale = make(tmp_path, "20260102-032500", complete=False, age_hours=72)
    make(tmp_path, "20260103-032500", complete=False, age_hours=2)  # may still be running
    (tmp_path / "evolving-profile-db-20260104-032500.partial.dump").write_text("x")
    old = time.time() - 100 * 3600
    os.utime(tmp_path / "evolving-profile-db-20260104-032500.partial.dump", (old, old))
    targets = {p.name for p in br.prune(tmp_path, days=14, maximum=14, minimum=2, dry_run=True)}
    assert targets == set(stale)


def test_dry_run_deletes_nothing_and_real_run_deletes_only_the_orphan(tmp_path):
    keep = make(tmp_path, "20260101-032500", complete=True)
    stale = make(tmp_path, "20260102-032500", complete=False, age_hours=72)
    br.prune(tmp_path, 14, 14, 2, dry_run=True)
    assert all((tmp_path / n).exists() for n in keep + stale)
    br.prune(tmp_path, 14, 14, 2, dry_run=False)
    assert all((tmp_path / n).exists() for n in keep) and not any((tmp_path / n).exists() for n in stale)
