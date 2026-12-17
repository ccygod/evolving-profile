"""评测门禁 pre-push 钩子安装脚本：在临时仓库里装、触发、卸（门禁脚本用假的，不连线上服务）。"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("install_eval_gate_hook", HERE / "install-eval-gate-hook.py")
inst = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inst)

FAKE_GATE = r'''
import json, os, sys, time
args = sys.argv[1:]
cfg = json.load(open(args[args.index("--config") + 1]))
json.dump({"argv": args, "evaluation": cfg["evaluation"], "tests": cfg["mechanical"]["tests"]},
          open(os.environ["FAKE_RECORD"], "w"))
mode = os.environ.get("FAKE_MODE", "allow")
if mode == "hang":
    time.sleep(30)
if mode == "crash":
    sys.stderr.write("ConnectionRefusedError: evaluation service unreachable\n"); sys.exit(1)
if mode == "plain":
    print("[gate] not protected, passing"); sys.exit(0)
if mode == "reject":
    print(json.dumps({"decision": "REJECT", "reasons": ["anchor mg-x failed"], "warnings": ["w1"]})); sys.exit(1)
if mode == "insufficient":
    print(json.dumps({"decision": "INSUFFICIENT", "reasons": ["no baseline"], "warnings": []})); sys.exit(0)
print(json.dumps({"decision": "ALLOW", "reasons": [], "warnings": []}))
'''

HOOKS_PATH_KEY = "core." + "hooksPath"


def git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                          capture_output=True, text=True, check=check)


@pytest.fixture()
def repos(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    main = tmp_path / "main"
    subprocess.run(["git", "init", "-q", "-b", "main", str(main)], check=True)
    (main / "scripts").mkdir()
    (main / "config").mkdir()
    (main / "scripts" / "eval-gate.py").write_text(FAKE_GATE)
    (main / "config" / "eval-gate.json").write_text(json.dumps(
        {"evaluation": {"groups": ["anchor"], "sample": {"groups": ["dev"], "size": 8, "seed": "s"}, "repeats": 3},
         "mechanical": {"tests": [{"path": "guidance/test_x.py"}]}}))
    (main / "a.txt").write_text("1")
    git(main, "add", "-A")
    git(main, "commit", "-qm", "init")
    git(main, "remote", "add", "origin", str(remote))
    git(main, "push", "-q", "origin", "main")
    return tmp_path, main, remote


def commit(repo, name="b.txt"):
    (repo / name).write_text(name)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", name)


def push(repo, record, **env):
    full = {**os.environ, "FAKE_RECORD": str(record), "EP_EVAL_GATE_PYTHON": sys.executable, **env}
    return subprocess.run(["git", "-C", str(repo), "push", "origin", "HEAD:main"], capture_output=True, text=True, env=full)


def test_dry_run_default_writes_nothing(repos, capsys):
    _, main, _ = repos
    assert inst.main(["--repo", str(main)]) == 0
    assert not (main / ".git" / "hooks" / "pre-push").exists()
    assert "dry-run" in capsys.readouterr().out


def test_install_trigger_and_uninstall(repos):
    tmp, main, _ = repos
    assert inst.main(["--repo", str(main), "--apply"]) == 0
    hook = main / ".git" / "hooks" / "pre-push"
    assert hook.is_file() and os.access(hook, os.X_OK) and inst.MARKER in hook.read_text()
    assert not (main / ".git" / "hooks" / "pre-commit").exists()
    record = tmp / "rec.json"
    # 放行 + 快速档配置：不抽 dev、重复 1 次、不跑机械测试，文件列表是这次推送带出的改动
    commit(main)
    ok = push(main, record, FAKE_MODE="allow")
    assert ok.returncode == 0, ok.stderr
    rec = json.loads(record.read_text())
    assert rec["evaluation"]["sample"]["size"] == 0 and rec["evaluation"]["repeats"] == 1 and rec["tests"] == []
    assert rec["argv"][rec["argv"].index("--files") + 1] == "b.txt"
    # 明确 REJECT 才拦
    commit(main, "c.txt")
    bad = push(main, record, FAKE_MODE="reject")
    assert bad.returncode != 0 and "拒绝推送" in bad.stderr and "anchor mg-x failed" in bad.stderr
    # 卸载后同样的推送不再被拦
    assert inst.main(["--repo", str(main), "--uninstall", "--apply"]) == 0
    assert not hook.exists()
    assert push(main, record, FAKE_MODE="reject").returncode == 0


@pytest.mark.parametrize("mode,text", [("crash", "放行"), ("plain", None), ("insufficient", "证据不足")])
def test_unreachable_or_unreadable_gate_lets_push_through(repos, mode, text):
    tmp, main, _ = repos
    inst.main(["--repo", str(main), "--apply"])
    commit(main)
    res = push(main, tmp / "rec.json", FAKE_MODE=mode)
    assert res.returncode == 0, res.stderr
    if text:
        assert text in res.stderr


def test_timeout_lets_push_through_with_notice(repos):
    tmp, main, _ = repos
    inst.main(["--repo", str(main), "--apply"])
    commit(main)
    res = push(main, tmp / "rec.json", FAKE_MODE="hang", EP_EVAL_GATE_TIMEOUT="1")
    assert res.returncode == 0 and "放行" in res.stderr and "超过" in res.stderr


def test_skip_and_missing_gate_script(repos):
    tmp, main, _ = repos
    inst.main(["--repo", str(main), "--apply"])
    commit(main)
    assert push(main, tmp / "rec.json", FAKE_MODE="reject", EP_EVAL_GATE_SKIP="1").returncode == 0
    (main / "scripts" / "eval-gate.py").unlink()
    git(main, "add", "-A")
    git(main, "commit", "-qm", "rm gate")
    res = push(main, tmp / "rec.json", FAKE_MODE="reject")
    assert res.returncode == 0 and "放行" in res.stderr


def test_existing_foreign_hook_is_never_overwritten(repos, capsys):
    _, main, _ = repos
    hook = main / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\necho mine\n")
    assert inst.main(["--repo", str(main), "--apply"]) == 1
    assert hook.read_text() == "#!/bin/sh\necho mine\n" and "手工合并" in capsys.readouterr().out
    assert inst.main(["--repo", str(main), "--uninstall", "--apply"]) == 1  # 也不删别人的
    assert hook.exists()


def test_reinstall_updates_own_hook(repos):
    _, main, _ = repos
    inst.main(["--repo", str(main), "--apply"])
    hook = main / ".git" / "hooks" / "pre-push"
    hook.write_text(hook.read_text() + "\n# stale\n")
    assert inst.plan(main, False)["action"] == "update"
    inst.main(["--repo", str(main), "--apply"])
    assert "# stale" not in hook.read_text()


def test_worktrees_share_one_hook_dir(repos):
    tmp, main, _ = repos
    wt = tmp / "wt"
    git(main, "worktree", "add", "-q", "-b", "feat", str(wt))
    assert inst.hooks_dir(wt) == inst.hooks_dir(main) == (main / ".git" / "hooks").resolve()
    assert inst.main(["--repo", str(wt), "--apply"]) == 0
    assert (main / ".git" / "hooks" / "pre-push").is_file()
    # 在工作树里推送：钩子按这个工作树去找门禁脚本
    commit(wt, "w.txt")
    res = push(wt, tmp / "rec.json", FAKE_MODE="reject")
    assert res.returncode != 0 and "拒绝推送" in res.stderr


def test_configured_hooks_dir_is_honoured(repos):
    tmp, main, _ = repos
    shared = tmp / "hooks-shared"
    git(main, "config", HOOKS_PATH_KEY, str(shared))
    assert inst.main(["--repo", str(main), "--apply"]) == 0
    assert (shared / "pre-push").is_file()
