import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

KIT = Path(__file__).with_name("ep-rebuild-kit.py")


def test_kit_holds_config_and_restore_steps(tmp_path):
    state = tmp_path / ".evolving-profile"
    (state / "profiles").mkdir(parents=True)
    (state / "profiles/a.env").write_text("K=v\n")
    (state / "bin").mkdir()
    (state / "bin/run.zsh").write_text("#!/bin/zsh\n")
    (state / "bin/run.zsh.bak").write_text("old")
    env = {**os.environ, "EP_KIT_HOME": str(tmp_path), "EP_CODE_ROOT": str(tmp_path / "no-repo")}
    out = tmp_path / "kit.tgz"
    subprocess.run([sys.executable, str(KIT), "--output", str(out)], check=True, env=env)
    assert oct(out.stat().st_mode & 0o777) == "0o600"
    with tarfile.open(out) as tar:
        names = set(tar.getnames())
        assert {"home/.evolving-profile/profiles/a.env", "home/.evolving-profile/bin/run.zsh", "post-restore.sql", "RESTORE.txt", "KIT.json"} <= names
        assert not any(n.endswith(".bak") for n in names)
        assert len(json.load(tar.extractfile("KIT.json"))["files"]) == 2
