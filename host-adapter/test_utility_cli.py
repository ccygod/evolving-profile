"""CLI：dry-run 不写任何文件、不调模型；报告在没有信用库时只读运行。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(*args, env_root):
    env = {"PATH": "/usr/bin:/bin", "EVOLVING_PROFILE_STATE_ROOT": str(env_root), "HOME": str(env_root)}
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, env=env, cwd=HERE)


def seed(root: Path):
    (root / "audit" / "hook-output-receipts" / "production").mkdir(parents=True)
    (root / "audit" / "hook-output-receipts" / "production" / "r.json").write_text(json.dumps({
        "hook_invocation_id": "c1", "session_id": "s", "at": "2099-01-01T00:00:00+00:00", "prompt_origin": "user_direct",
        "injected_ids": ["m1"], "injected_items": [{"id": "m1", "text_preview": "虚构记忆"}]}), encoding="utf-8")
    (root / "audit" / "prompt-ingress.jsonl").write_text(json.dumps({
        "hook_invocation_id": "c1", "host_id": "claude-code", "prompt_preview": "虚构提问", "prompt_fingerprint": "f",
        "session_id": "s", "prompt_origin": "user_direct", "model": "x"}) + "\n", encoding="utf-8")


def snapshot(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_plan_is_dry_run_and_writes_nothing(tmp_path):
    seed(tmp_path)
    before = snapshot(tmp_path)
    r = run("utility-replay.py", "plan", "--json", env_root=tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["mode"] == "dry-run" and out["will_replay_turns"] == 1 and out["estimated_tokens"] > 0
    assert snapshot(tmp_path) == before


def test_run_without_execute_does_not_call_model(tmp_path):
    r = run("utility-replay.py", "run", "--pack", str(tmp_path / "none"), env_root=tmp_path)
    assert r.returncode == 0 and "不调模型" in r.stdout


def test_report_runs_readonly_without_credits_db(tmp_path):
    seed(tmp_path)
    before = snapshot(tmp_path)
    r = run("utility-report.py", env_root=tmp_path)
    assert r.returncode == 0, r.stderr
    rep = json.loads(r.stdout)
    assert rep["credits_db_present"] is False and rep["active"]["replayed_pairs"] == 0 and rep["passive"]["causal"] is False
    assert snapshot(tmp_path) == before
