"""The v6 services must be able to start from the deployed copy, and the switch must undo itself when they do not."""
import importlib.util
import os
import plistlib
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("switch_v6", Path(__file__).with_name("switch-v6-runtime.py"))
switch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(switch)

LAUNCHER = 'export EP_CODE_ROOT="${EP_CODE_ROOT:-/src/checkout}"\nexec python controller.py\n'
HOOK = 'EP_V6_CODE = Path(os.environ.get("EP_CODE_ROOT", "/src/checkout"))\n'


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """The installed layout, built from this checkout."""
    root, agents, hook = tmp_path / "state", tmp_path / "agents", tmp_path / "hook.py"
    skip = shutil.ignore_patterns("__pycache__", "tests", "test_*", ".*")
    for name in ("v6", "host-adapter", "guidance"):
        shutil.copytree(REPO / name, root / "runtime" / name, ignore=skip)
    for name in ("events", "claude-code"):
        shutil.copytree(REPO / name, root / name, ignore=skip)
    (root / "bin").mkdir()
    for name in ("ep-injection-probe.py", "ep-random-audit.py", "ep-sample-gates-watch.py", "ep-restore-drill.py"):
        shutil.copy2(REPO / "scripts" / name, root / "bin" / name)
    (root / "bin/evolving-profile-controller-shadow.zsh").write_text(LAUNCHER)
    hook.write_text(HOOK)
    agents.mkdir()
    for label in switch.SERVICES:
        (agents / f"{label}.plist").write_bytes(plistlib.dumps({
            "Label": label, "WorkingDirectory": "/src/checkout",
            "EnvironmentVariables": {"EP_CODE_ROOT": "/src/checkout", "PYTHONPATH": "/src/checkout", "LOCAL_NAME": "kept"}}))
    monkeypatch.setattr(switch, "running_jobs", lambda: [])
    monkeypatch.setattr(switch, "wrong_directory", lambda root: [])

    def run(*args):
        return switch.main([*args, "--state-root", str(root), "--agents-dir", str(agents), "--antigravity-hook", str(hook)])

    def files():
        return {p.name: p.read_bytes() for p in (*agents.iterdir(), hook, root / "bin/evolving-profile-controller-shadow.zsh")}

    return root.resolve(), run, files


def test_every_job_and_module_resolves_inside_the_installation(layout):
    root, _run, _files = layout
    report = switch.probe(root)
    assert report["problems"] == []
    assert report["listed"] == len(report["jobs"]) > 30
    assert report["loaded"]["daemon"] == str(root / "runtime/v6/daemon.py")
    assert not (root / "state").exists()  # the probe wrote only to its own temporary root


def test_probe_reports_a_missing_script_and_a_module_from_elsewhere(layout, tmp_path):
    root, _run, _files = layout
    (root / "bin/ep-random-audit.py").unlink()
    shutil.move(root / "runtime/v6/entity_graph.py", tmp_path / "entity_graph.py")
    (root / "runtime/v6/entity_graph.py").symlink_to(tmp_path / "entity_graph.py")
    problems = "\n".join(switch.probe(root)["problems"])
    assert "random-audit" in problems and "outside the installation: entity-graph" in problems


def test_check_writes_nothing_apply_edits_only_paths_and_rollback_restores(layout, monkeypatch):
    root, run, files = layout
    before, restarted = files(), []
    monkeypatch.setattr(switch, "restart_all", lambda agents, controller: restarted.append(controller))
    assert run() == 0 and files() == before and not restarted
    assert run("--apply") == 0 and restarted == [True]
    after = files()
    for label in switch.SERVICES:
        data = plistlib.loads(after[f"{label}.plist"])
        env = data["EnvironmentVariables"]
        assert {data["WorkingDirectory"], env["EP_CODE_ROOT"], env["PYTHONPATH"]} == {str(root / "runtime")}
        assert env["LOCAL_NAME"] == "kept"
    assert not any(b"/src/checkout" in content for content in after.values())
    assert run("--apply") == 0 and restarted == [True]  # already switched
    assert run("--rollback") == 0 and files() == before


def test_failed_restart_puts_the_old_files_back(layout, monkeypatch):
    _root, run, files = layout
    before, calls = files(), []

    def restart(agents, controller):
        calls.append(files() == before)
        if len(calls) == 1:
            raise RuntimeError("bootstrap failed")

    monkeypatch.setattr(switch, "restart_all", restart)
    assert run("--apply") == 1
    assert calls == [False, True] and files() == before


def test_nothing_is_written_while_a_job_runs_or_before_v6_is_deployed(layout, monkeypatch):
    root, run, files = layout
    before = files()
    monkeypatch.setattr(switch, "running_jobs", lambda: ["events-sync"])
    assert run("--apply", "--wait-seconds", "0") == 1 and files() == before
    shutil.rmtree(root / "runtime/v6")
    assert run("--apply") == 1 and files() == before


def test_bootstrap_is_retried(monkeypatch, tmp_path):
    answers = {"bootstrap": iter([5, 5, 0])}
    monkeypatch.setattr(switch.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(switch, "healthy", lambda *a: True)
    monkeypatch.setattr(switch, "launchctl", lambda *a: switch.subprocess.CompletedProcess(
        a, next(answers[a[0]]) if a[0] in answers else 1, "", ""))
    switch.restart("label", "url", tmp_path)
    assert list(answers["bootstrap"]) == []
