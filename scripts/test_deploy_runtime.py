import importlib.util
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
