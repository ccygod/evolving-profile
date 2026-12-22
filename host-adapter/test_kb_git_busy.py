"""别的程序正在提交时：等一等再试；一直占着也不把提案记成“被拦下”。"""
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import knowledge_plane as kp  # noqa: E402


def _repo(tmp_path):
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    (tmp_path / "a.md").write_text("a")
    return tmp_path


def test_waits_for_a_short_lock(tmp_path):
    lock = _repo(tmp_path) / ".git" / "index.lock"
    lock.write_text("")
    threading.Thread(target=lambda: (time.sleep(0.3), lock.unlink())).start()
    assert kp._git(str(tmp_path), "add", "a.md").returncode == 0


def test_long_lock_is_reported_as_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(kp, "GIT_BUSY_WAITS", (0.01,))
    (_repo(tmp_path) / ".git" / "index.lock").write_text("")
    res = kp._git(str(tmp_path), "add", "a.md")
    assert res.returncode and kp._git_busy(res.stderr)
    assert not kp._git_busy("hook refused the change")
