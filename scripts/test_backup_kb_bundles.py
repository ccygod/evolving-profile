"""backup-kb-bundles: git bundles for knowledge repos, sidecar inventory, health-watch protected paths."""
import importlib.util
import json
import subprocess
from pathlib import Path

HERE = Path(__file__).parent


def load(name, fname):
    spec = importlib.util.spec_from_file_location(name, HERE / fname)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


kb = load("backup_kb_bundles", "backup-kb-bundles.py")
sidecars = load("backup_data_sidecars", "backup-data-sidecars.py")
hw = load("ep_health_watch_kb", "ep-health-watch.py")


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def make_repo(path, text="a"):
    path.mkdir(parents=True)
    git(path, "init", "-q")
    (path / "n.md").write_text(text)
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "c")
    return path


def make_state(tmp_path, mounts):
    root = tmp_path / "state"
    (root / "knowledge-plane").mkdir(parents=True)
    (root / "knowledge-plane" / "config.json").write_text(json.dumps({"mounts": mounts}))
    return root


def run(root, *extra):
    return kb.main(["--state-root", str(root), *extra])


def status(root):
    return json.loads((root / "knowledge-plane" / "bundle-status.json").read_text())


def test_bundles_each_repo_and_verifies(tmp_path):
    a = make_repo(tmp_path / "a")
    root = make_state(tmp_path, [{"id": "kb-a", "path": str(a)}])
    assert run(root) == 0
    st = status(root)
    assert st["failed"] == [] and st["mounts"][0]["status"] == "ok"
    bundle = root / "knowledge-plane" / "bundles" / st["mounts"][0]["bundle"]
    assert subprocess.run(["git", "-C", str(a), "bundle", "verify", str(bundle)], capture_output=True).returncode == 0


def test_missing_and_broken_repo_do_not_stop_others(tmp_path):
    good = make_repo(tmp_path / "good")
    plain = tmp_path / "plain"
    plain.mkdir()
    root = make_state(tmp_path, [{"id": "gone", "path": str(tmp_path / "nope")},
                                 {"id": "plain", "path": str(plain)},
                                 {"id": "good", "path": str(good)}])
    assert run(root) == 0
    st = status(root)
    by_id = {m["id"]: m for m in st["mounts"]}
    assert by_id["gone"]["status"] == "failed" and by_id["plain"]["status"] == "failed"
    assert by_id["good"]["status"] == "ok"
    assert st["failed"] == ["gone", "plain"]
    assert run(root, "--strict") == 1


def test_atomic_replace_updates_and_leaves_no_temp(tmp_path):
    a = make_repo(tmp_path / "a")
    root = make_state(tmp_path, [{"id": "kb-a", "path": str(a)}])
    run(root)
    out = root / "knowledge-plane" / "bundles"
    before = next(out.glob("*.bundle")).read_bytes()
    (a / "n.md").write_text("changed")
    git(a, "commit", "-q", "-am", "c2")
    run(root)
    assert next(out.glob("*.bundle")).read_bytes() != before
    assert [p.name for p in out.iterdir() if p.name.startswith(".")] == []


def test_verify_failure_keeps_old_bundle(tmp_path, monkeypatch):
    a = make_repo(tmp_path / "a")
    root = make_state(tmp_path, [{"id": "kb-a", "path": str(a)}])
    run(root)
    out = root / "knowledge-plane" / "bundles"
    old = next(out.glob("*.bundle")).read_bytes()
    (a / "n.md").write_text("changed")
    git(a, "commit", "-q", "-am", "c2")
    real = kb._git

    def fake(repo, *args):
        if args[:2] == ("bundle", "verify"):
            return subprocess.CompletedProcess(args, 1, "", "bad")
        return real(repo, *args)
    monkeypatch.setattr(kb, "_git", fake)
    run(root)
    assert next(out.glob("*.bundle")).read_bytes() == old
    assert status(root)["failed"] == ["kb-a"]
    assert [p.name for p in out.iterdir() if p.name.startswith(".")] == []


def test_dry_run_writes_nothing_and_unreadable_config_is_recorded(tmp_path, capsys):
    a = make_repo(tmp_path / "a")
    root = make_state(tmp_path, [{"id": "kb-a", "path": str(a)}])
    assert run(root, "--dry-run") == 0
    assert json.loads(capsys.readouterr().out)["mounts"][0]["repo_exists"] is True
    assert not (root / "knowledge-plane" / "bundles").exists()
    (root / "knowledge-plane" / "config.json").write_text("{broken")
    assert run(root) == 0
    assert status(root)["failed"] == ["<config>"]


def test_safe_name_is_filesystem_safe_and_distinct():
    n1, n2 = kb.safe_name("../x/y"), kb.safe_name("..-x-y")
    assert "/" not in n1 and n1 != n2
    assert kb.safe_name("个人库").startswith("kb-")


def test_sidecar_inventory_includes_bundles_and_kb_data():
    assert "knowledge-plane/bundles" in sidecars.TREES
    assert {"knowledge-plane/config.json", "knowledge-plane/audit.jsonl",
            "knowledge-plane/bundle-status.json"} <= set(sidecars.FILES)
    assert "knowledge-plane/index.sqlite" in " ".join(sidecars.EXCLUDED)
    assert sidecars.permitted_archive_path("ep/knowledge-plane/bundles/kb-a-1234.bundle")
    assert not sidecars.permitted_archive_path("ep/knowledge-plane/bundles/../x.bundle")
    assert not sidecars.permitted_archive_path("ep/knowledge-plane/bundles/.kb.bundle.tmp")


def _home(tmp_path, repo, with_config=True):
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    if with_config:
        cfg = home / ".evolving-profile" / "knowledge-plane"
        cfg.mkdir(parents=True)
        (cfg / "config.json").write_text(json.dumps({"mounts": [{"id": "k", "path": str(repo)}]}))
    return home, home / ".evolving-profile" / "state" / "protected-paths.json"


def _check(home, manifest):
    return hw.check_protected_paths(plist_dir=home / "Library" / "LaunchAgents", manifest=manifest, home=home)


def test_protected_paths_include_knowledge_repos_and_alert_on_loss(tmp_path):
    repo = make_repo(tmp_path / "kbrepo")
    home, manifest = _home(tmp_path, repo)
    assert _check(home, manifest)["status"] == "ok"
    recorded = json.loads(manifest.read_text())["paths"]
    assert recorded[str(repo)]["referenced_by"] == ["knowledge-plane"]
    (repo / "n.md").unlink()
    git(repo, "rm", "-q", "-r", "--cached", ".")
    import shutil
    shutil.rmtree(repo)
    out = _check(home, manifest)
    assert out["status"] == "critical" and "knowledge-plane" in out["alerts"][0]["message"]


def test_protected_paths_fall_back_when_config_missing(tmp_path):
    home, manifest = _home(tmp_path, tmp_path / "x", with_config=False)
    assert _check(home, manifest)["status"] == "ok"
    cfg = home / ".evolving-profile" / "knowledge-plane"
    cfg.mkdir(parents=True)
    (cfg / "config.json").write_text("{broken")
    assert _check(home, manifest)["status"] == "ok"


def test_uncommitted_and_untracked_files_are_packed_beside_the_bundle(tmp_path):
    import tarfile
    a = make_repo(tmp_path / "a")
    root = make_state(tmp_path, [{"id": "kb-a", "path": str(a)}])
    run(root)
    assert status(root)["mounts"][0]["uncommitted"] == 0
    (a / "n.md").write_text("改过")
    (a / "新目录").mkdir()
    (a / "新目录" / "笔 记.md").write_text("未跟踪")
    assert run(root) == 0
    entry = status(root)["mounts"][0]
    assert entry["uncommitted"] == 2
    with tarfile.open(root / "knowledge-plane" / "bundles" / entry["uncommitted_pack"]) as pack:
        assert sorted(pack.getnames()) == ["n.md", "新目录/笔 记.md"]
        assert pack.extractfile("n.md").read().decode() == "改过"


def test_code_repo_is_restored_from_base_and_later_bundle(tmp_path):
    repo = make_repo(tmp_path / "code")
    root = make_state(tmp_path, [])
    (root / "config").mkdir()
    (root / kb.CODE_REPOS).write_text(json.dumps({"repos": [{"id": "ep-code", "path": str(repo)}]}))
    out, name = root / "knowledge-plane" / "bundles", kb.safe_name("ep-code")
    base, later = out / f"{name}.base.bundle", out / f"{name}.bundle"
    run(root)
    first = base.read_bytes()
    assert status(root)["failed"] == [] and not later.exists()
    git(repo, "checkout", "-q", "-b", "work")
    (repo / "n.md").write_text("b")
    git(repo, "commit", "-q", "-am", "c2")
    run(root)
    assert base.read_bytes() == first and later.exists()
    assert sidecars_accept(later.name) and sidecars_accept(base.name)
    copy = tmp_path / "copy"
    subprocess.run(["git", "clone", "-q", "--bare", str(base), str(copy)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(copy), "fetch", "-q", str(later), "+refs/*:refs/*"], check=True, capture_output=True)
    shown = subprocess.run(["git", "-C", str(copy), "show", "work:n.md"], capture_output=True, text=True)
    assert shown.stdout == "b"


def sidecars_accept(name):
    import re
    return bool(re.fullmatch(r"[A-Za-z0-9._-]+[.](?:bundle|uncommitted[.]tar[.]gz)", name))


def test_missing_code_repo_is_reported_and_the_others_still_run(tmp_path):
    a = make_repo(tmp_path / "a")
    root = make_state(tmp_path, [{"id": "kb-a", "path": str(a)}])
    (root / "config").mkdir()
    (root / kb.CODE_REPOS).write_text(json.dumps({"repos": [{"id": "gone", "path": str(tmp_path / "gone")}]}))
    assert run(root) == 0
    assert status(root)["failed"] == ["gone"] and status(root)["mounts"][0]["status"] == "ok"
