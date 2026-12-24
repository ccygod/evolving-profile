import importlib.util
import json
import plistlib
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("deploy_runtime", Path(__file__).with_name("deploy-runtime.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

BODY = "BANK = 'default'\n" + "".join(f"A{i} = {i}\n" for i in range(8))


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo, live = tmp_path / "repo", tmp_path / "live"
    (repo / "guidance").mkdir(parents=True)
    (live / "runtime/guidance").mkdir(parents=True)

    def git(*args):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def commit(**files):
        for name, content in files.items():
            path = repo / "guidance" / f"{name}.py"
            path.unlink() if content is None else path.write_text(content)
        git("add", "-A")
        git("commit", "-qm", "x")

    git("init", "-q")
    monkeypatch.setattr(deploy, "ROOT", repo)
    commit(a=BODY, gone="OLD = 1\n")
    target = live / "runtime/guidance"
    (target / "a.py").write_text(BODY.replace("default", "mine"))  # the local value
    (target / "gone.py").write_text("OLD = 1\n")

    def run(*args):
        return deploy.main([*args, "--state-root", str(live)])

    assert run() == 2  # refuses to guess what is deployed
    run("--adopt", "HEAD")
    return target, commit, run


def test_change_is_merged_local_value_kept_and_rolled_back(env, capsys):
    target, commit, run = env
    before = {p.name: p.read_text() for p in target.iterdir()}
    commit(a=BODY.replace("A7 = 7", "A7 = 70"), new="N = 1\n", gone=None)
    assert run() == 0 and {p.name: p.read_text() for p in target.iterdir()} == before  # preview only
    assert run("--apply") == 0
    text = (target / "a.py").read_text()
    assert "'mine'" in text and "A7 = 70" in text
    assert (target / "new.py").exists() and not (target / "gone.py").exists()
    assert "com.evolving-profile.status-shadow" in capsys.readouterr().out
    assert run("--rollback") == 0
    assert {p.name: p.read_text() for p in target.iterdir()} == before


@pytest.mark.parametrize("content", [BODY.replace("default", "other"), "def broken(:\n"])
def test_conflict_or_broken_file_writes_nothing(env, content):
    target, commit, run = env
    before = (target / "a.py").read_text()
    commit(a=content, new="N = 1\n")
    assert run("--apply") == 1
    assert (target / "a.py").read_text() == before and not (target / "new.py").exists()


def test_module_added_later_is_copied_whole_and_not_deleted_under_a_running_service(env, tmp_path, monkeypatch, capsys):
    target, commit, run = env
    repo, live = deploy.ROOT, target.parents[1]
    (repo / "v6").mkdir()
    (repo / "v6/daemon.py").write_text("D = 1\n")
    (repo / "v6/artifact_index.py").write_text("I = 1\n")
    commit(a=BODY)
    record = json.loads((live / deploy.STATE).read_text())
    # the record an older version of the tool left: v6 was in the repository, but not deployed
    deploy.write_state(live, {"commit": deploy.commit_id("HEAD")})
    assert "v6/" not in record["modules"]
    assert run() == 0 and not (live / "runtime/v6").exists()
    assert run("--apply") == 0
    assert (live / "runtime/v6/daemon.py").read_text() == "D = 1\n"
    out = capsys.readouterr().out
    assert "v6-daemon" in out and "v6-model-router" in out and "query-controller-shadow" in out
    agents = tmp_path / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    plist = agents / "com.evolving-profile.v6-daemon.plist"
    monkeypatch.setenv("HOME", str(tmp_path))
    plist.write_bytes(plistlib.dumps({"WorkingDirectory": str(live.resolve() / "runtime")}))
    assert run("--rollback") == 1 and (live / "runtime/v6/daemon.py").exists()
    plist.write_bytes(plistlib.dumps({"WorkingDirectory": "/elsewhere"}))
    assert run("--rollback") == 0 and not (live / "runtime/v6/daemon.py").exists()
    assert run("--apply") == 0 and (live / "runtime/v6/daemon.py").exists()  # still known as not deployed


def test_script_new_in_the_repository_needs_an_explicit_replace(env, capsys):
    target, commit, run = env
    repo, live = deploy.ROOT, target.parents[1]
    (live / "bin").mkdir()
    (live / "bin/tool.py").write_text("BANK = 'mine'\n")
    (repo / "scripts").mkdir()
    (repo / "scripts/tool.py").write_text("import os\n")
    commit(new="N = 1\n")
    assert run("--apply") == 1 and "--replace" in capsys.readouterr().out
    assert not (target / "new.py").exists() and "mine" in (live / "bin/tool.py").read_text()
    assert run("--apply", "--replace", "scripts/absent.py") == 2
    assert run("--apply", "--replace", "scripts/tool.py") == 0
    assert (live / "bin/tool.py").read_text() == "import os\n"
    assert run("--rollback") == 0 and "mine" in (live / "bin/tool.py").read_text()


STUB = """
import json
def read_questions(root): return [1]
def relevant(paths): return [p for p in paths if p.endswith(".py")]
def report(result, count): return "said: " + str(result["passed"])
def compare(root, actions): return {}
"""


@pytest.mark.parametrize("outcome, code", [("{'passed': True}", 0), ("{'passed': False}", 1), ("1/0", 1)])
def test_a_change_that_reaches_recall_is_installed_only_after_the_replay_passes(env, capsys, outcome, code):
    target, commit, run = env
    (deploy.ROOT / "scripts").mkdir()
    (deploy.ROOT / "scripts/hook-replay.py").write_text(STUB.replace("return {}", f"return {outcome}"))
    commit(a=BODY.replace("A7 = 7", "A7 = 70"))
    assert run() == 0  # the preview does not replay
    assert "said" not in capsys.readouterr().out
    assert run("--apply") == code
    out = capsys.readouterr().out
    assert ("A7 = 70" in (target / "a.py").read_text()) is (code == 0)
    assert ("could not run" in out) if outcome == "1/0" else ("said" in out)
    if code:
        assert "nothing written" in out
        assert run("--apply", "--skip-replay", "services are down") == 0
        assert "A7 = 70" in (target / "a.py").read_text()
