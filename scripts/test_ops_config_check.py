"""ops-config-check.py: launchd paths, env duplicates, documentation-page model addresses, config drift, dead doc keys."""
import importlib.util
import json
import plistlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ops_config_check", HERE / "ops-config-check.py")
occ = importlib.util.module_from_spec(spec)
spec.loader.exec_module(occ)


def ids(findings):
    return {f["id"] for f in findings}


def test_endpoint_problem_flags_pages_not_apis():
    assert occ.endpoint_problem("https://docs.example.com/zh/model-studio/get-api-key")
    assert occ.endpoint_problem("https://example.com/help/index.html")
    assert occ.endpoint_problem("example.com")
    assert occ.endpoint_problem("") is None
    assert occ.endpoint_problem("https://api.example.com/v1") is None
    assert occ.endpoint_problem("http://127.0.0.1:12088") is None


def test_env_duplicates_and_bad_base_url_but_not_database_url(tmp_path):
    env = tmp_path / "x.env"
    env.write_text("\n".join([
        "EVOLVING_PROFILE_API_PORT=8888", "EVOLVING_PROFILE_API_PORT=12088", "EVOLVING_PROFILE_API_HOST=127.0.0.1",
        "EVOLVING_PROFILE_API_HOST=127.0.0.1",  # same value twice: harmless
        "EVOLVING_PROFILE_API_DATABASE_URL=postgresql://u:p@127.0.0.1:1/db",
        "EVOLVING_PROFILE_API_LLM_1_BASE_URL=https://docs.example.com/zh/get-api-key",
        "EVOLVING_PROFILE_API_LLM_2_BASE_URL='https://api.example.com/v1'",
    ]))
    found = ids(occ.check_env_file(env))
    assert found == {"env:duplicate_key:EVOLVING_PROFILE_API_PORT", "env:bad_endpoint:EVOLVING_PROFILE_API_LLM_1_BASE_URL"}


def test_secret_values_are_not_echoed(tmp_path):
    env = tmp_path / "x.env"
    env.write_text("EVOLVING_PROFILE_API_LLM_API_KEY=first-secret\nEVOLVING_PROFILE_API_LLM_API_KEY=second-secret\n")
    text = json.dumps(occ.check_env_file(env))
    assert "first-secret" not in text and "second-secret" not in text


def test_providers_screen(tmp_path):
    path = tmp_path / "runtime-settings.json"
    path.write_text(json.dumps({"providers": {"primary": {"name": "a", "base_url": "https://api.example.com/v1"},
                                              "fallbacks": [{"name": "b", "base_url": "https://docs.example.com/get-api-key"}]}}))
    assert ids(occ.check_providers(path)) == {"providers:bad_endpoint:fallbacks[0]"}


def _plist(dirpath, label, **body):
    (dirpath / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, **body}))


def test_launchd_missing_dated_and_residue(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    real = tmp_path / "real.py"
    real.write_text("x")
    dated = tmp_path / "work" / "2026-11-01-22-30-00" / "bridge.py"
    dated.parent.mkdir(parents=True)
    dated.write_text("x")
    _plist(agents, "com.evolving-profile.ok", ProgramArguments=["/bin/sh", str(real)], StandardOutPath=str(tmp_path / "logs" / "o.log"))
    _plist(agents, "com.evolving-profile.gone", ProgramArguments=["/bin/sh", str(tmp_path / "nope.py")])
    _plist(agents, "com.evolving-profile.dated", ProgramArguments=["/bin/sh", str(dated)])
    _plist(agents, "com.other.thing", ProgramArguments=["/nonexistent"])  # not ours: ignored
    (agents / "com.evolving-profile.ok.plist.pre-scenario-20260926").write_text("x")
    found = ids(occ.check_launchd(agents))
    assert "launchd:missing_path:com.evolving-profile.gone:ProgramArguments[1]" in found
    assert "launchd:dated_path:com.evolving-profile.dated:ProgramArguments[1]" in found
    assert "launchd:residue:com.evolving-profile.ok.plist.pre-scenario-20260926" in found
    assert not any("com.other" in i for i in found)
    assert not any(i.startswith("launchd:missing_path:com.evolving-profile.ok:ProgramArguments") for i in found)


def test_config_drift_ignores_formatting(tmp_path):
    repo, state = tmp_path / "repo", tmp_path / "state"
    (repo / "config").mkdir(parents=True)
    (state / "runtime" / "config").mkdir(parents=True)
    (repo / "config" / "a.json").write_text('{"x": 1, "y": [1,2]}')
    (state / "runtime" / "config" / "a.json").write_text('{\n "x":1,\n "y":[1,2]}')
    (repo / "config" / "b.json").write_text('{"x": 1}')
    (state / "runtime" / "config" / "b.json").write_text('{"x": 2}')
    assert ids(occ.check_config_drift(repo, state)) == {"config-drift:b.json"}


def test_doc_keys_flag_documented_but_unread(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "docs" / "CONFIG-REFERENCE.md").write_text("`EVOLVING_PROFILE_READ_ME` `EVOLVING_PROFILE_DEAD_KEY` `EVOLVING_PROFILE_PREFIX_`")
    (tmp_path / "scripts" / "x.py").write_text('os.environ.get("EVOLVING_PROFILE_READ_ME"); "EVOLVING_PROFILE_PREFIX_ONE"')
    assert ids(occ.check_doc_keys(tmp_path)) == {"doc-keys:documented_but_unread:EVOLVING_PROFILE_DEAD_KEY"}


def test_run_aggregates_status(tmp_path):
    (tmp_path / "state" / "profiles").mkdir(parents=True)
    (tmp_path / "state" / "profiles" / "evolving-profile-api.env").write_text("A_BASE_URL=https://docs.x.com/get-api-key\n")
    (tmp_path / "repo").mkdir()
    report = occ.run(tmp_path / "state", tmp_path / "repo", tmp_path / "agents")
    assert report["status"] == "warn"


def _git_repo(tmp_path, email):
    import subprocess
    repo = tmp_path / "r"
    repo.mkdir()
    for args in (["init", "-q"], ["config", "user.email", email], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    (repo / "tracked.txt").write_text("a")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "x"], check=True)
    # the identity checks only apply to a repository that can be pushed
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://example.invalid/x.git"], check=True)
    return repo


def test_repo_hygiene_flags_untracked_files_and_hostname_emails(tmp_path):
    repo = _git_repo(tmp_path, "someone@host-1.local")
    (repo / "result.json").write_text("{}")
    found = ids(occ.check_repo_hygiene(repo))
    assert found == {"repo:untracked:result.json", "repo:author_email_has_hostname"}


def test_repo_hygiene_flags_an_unset_author_email(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path, "x@y.example")
    import subprocess
    subprocess.run(["git", "-C", str(repo), "config", "--unset", "user.email"], check=True)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "no-system"))
    assert "repo:author_email_unset" in ids(occ.check_repo_hygiene(repo))


def test_repo_hygiene_is_quiet_for_a_clean_repo_with_a_normal_email(tmp_path):
    assert occ.check_repo_hygiene(_git_repo(tmp_path, "1+login@users.noreply.github.com")) == []
    assert occ.check_repo_hygiene(tmp_path / "not-a-repo") == []
