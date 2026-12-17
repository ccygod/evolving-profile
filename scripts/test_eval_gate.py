"""B9 记忆侧变更硬门禁：路径判定、三态裁决、机械检查一票否决、钩子样例（全部用构造数据与临时仓库）。"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("eval_gate", HERE / "eval-gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

CONFIG = gate.load_config(HERE.parent / "config" / "eval-gate.json") if (HERE.parent / "config" / "eval-gate.json").is_file() \
    else gate.load_config(None)


def _result(outcomes: dict, *, anchors_failed=(), anchors_unverified=(), errors=0, runs=3):
    qs = [{"id": k, "group": "anchor" if k.startswith("a") else "dev", "outcome": v,
           "runs": [{"outcome": v}] * runs} for k, v in outcomes.items()]
    return {"kind": "run", "meta": {"code_hash": "x", "bank_sha256": "y", "config_hash": "z"}, "questions": qs,
            "summary": {"anchors_failed": list(anchors_failed), "anchors_unverified": list(anchors_unverified),
                        "trap_alarms": [], "matrix": {"errors": errors}}}


def _compare(a, b):
    """与 memory_eval.compare_results 同口径的极简替身（只用于不依赖 host-adapter 的单测）。"""
    oa, ob = gate._outcomes(a), gate._outcomes(b)
    paired = [k for k in oa if k in ob and oa[k] is not None and ob[k] is not None]
    fixed = [k for k in paired if not oa[k] and ob[k]]
    broken = [k for k in paired if oa[k] and not ob[k]]
    decision = "fail" if len(broken) >= 2 else "pass" if len(fixed) >= 3 and not broken else "inconclusive"
    return {"paired": len(paired), "fixed": fixed, "broken": broken, "decision": decision, "same_version": True}


def test_protected_paths_from_config():
    files = ["config/recall-policy.json", "host-adapter/recall.py", "host-adapter/test_recall.py", "README.md",
             "host-adapter/lib/memory_router_v4.py", "./guidance/memory_usage_instructions.py"]
    assert gate.protected_hits(files, CONFIG) == ["config/recall-policy.json", "host-adapter/recall.py",
                                                 "host-adapter/lib/memory_router_v4.py",
                                                 "guidance/memory_usage_instructions.py"]
    assert gate.protected_hits(["console/src/app/page.tsx"], CONFIG) == []


def test_regression_is_rejected():
    before = _result({"a1": True, "d1": True, "d2": True, "d3": True})
    after = _result({"a1": True, "d1": False, "d2": False, "d3": True})
    v = gate.decide(before, after, config=CONFIG, compare=_compare)
    assert v["decision"] == gate.REJECT and v["exit_code"] == 1


def test_anchor_failure_always_rejects_even_with_warn_policy():
    before = _result({"a1": True, "d1": True})
    after = _result({"a1": False, "d1": True}, anchors_failed=["a1"])
    v = gate.decide(before, after, config={**CONFIG, "insufficient_evidence": "warn"}, compare=_compare)
    assert v["decision"] == gate.REJECT and v["blocked"]


def test_mechanical_check_vetoes():
    before = after = _result({"a1": True, "d1": True})
    v = gate.decide(before, after, config=CONFIG, compare=_compare,
                    mechanical=[{"name": "测试 x", "status": "fail"}, {"name": "题库校验", "status": "pass"}])
    assert v["decision"] == gate.REJECT and "机械检查失败：测试 x" in v["reasons"]


def test_no_regression_allows():
    before = _result({"a1": True, "d1": True, "d2": False})
    after = _result({"a1": True, "d1": True, "d2": True})
    v = gate.decide(before, after, config=CONFIG, compare=_compare)
    assert v["decision"] == gate.ALLOW and v["exit_code"] == 0


@pytest.mark.parametrize("policy,blocked", [("warn", False), ("block", True)])
def test_insufficient_evidence_policy(policy, blocked):
    cfg = {**CONFIG, "insufficient_evidence": policy}
    after = _result({"a1": True, "d1": True})
    for before in (None, _result({"a1": True, "d1": True, "d2": True}) | {"questions": []}):
        v = gate.decide(before, after, config=cfg, compare=_compare)
        assert v["decision"] == gate.INSUFFICIENT and v["blocked"] is blocked
    one_broken = gate.decide(_result({"a1": True, "d1": True}), _result({"a1": True, "d1": False}), config=cfg, compare=_compare)
    assert one_broken["decision"] == gate.INSUFFICIENT and one_broken["blocked"] is blocked
    errs = gate.decide(_result({"a1": True}), _result({"a1": True}, errors=2), config=cfg, compare=_compare)
    assert errs["decision"] == gate.INSUFFICIENT
    if not blocked:
        assert any("不阻断" in w for w in one_broken["warnings"])


def test_fixed_sample_is_stable_and_includes_anchors():
    qs = [{"id": f"d{i}", "group": "dev"} for i in range(30)] + [{"id": "a1", "group": "anchor"}, {"id": "h1", "group": "holdout"}]
    ev = {"groups": ["anchor"], "sample": {"groups": ["dev"], "size": 5, "seed": "s"}}
    first = [q["id"] for q in gate.select_gate_questions(qs, ev)]
    assert first[0] == "a1" and len(first) == 6 and "h1" not in first
    more = qs + [{"id": "d99", "group": "dev"}]
    assert len(set(first) & {q["id"] for q in gate.select_gate_questions(more, ev)}) >= 5


def test_find_baseline_prefers_label(tmp_path):
    for name, label in (("20261201T000000.json", "baseline-nightly"), ("20261210T000000.json", None)):
        (tmp_path / name).write_text(json.dumps({**_result({"a1": True}), "label": label}))
    data, name = gate.find_baseline(tmp_path, ["a1"], "baseline")
    assert name == "20261201T000000.json"
    data, name = gate.find_baseline(tmp_path, ["zz"], "baseline")
    assert data is None


def test_run_tests_skips_missing_and_reports_failures(tmp_path):
    (tmp_path / "t.py").write_text("")
    out = gate.run_tests([{"path": "t.py"}, {"path": "missing.py"}], tmp_path, runner=lambda cmd, repo: 1)
    assert [o["status"] for o in out] == ["fail", "skipped"]


def test_gate_without_protected_paths_skips_eval(capsys):
    called = []
    code = gate.main(["gate", "--files", "console/src/app/page.tsx", "docs/x.md"],
                     run_impl=lambda *a: called.append(a) or {})
    assert code == 0 and called == []
    assert "未跑评测" in capsys.readouterr().out


def test_gate_with_protected_path_runs_eval_and_rejects(capsys):
    reject = gate._verdict(gate.REJECT, ["相对基线回归"], [], CONFIG)
    code = gate.main(["gate", "--files", "config/recall-policy.json"], run_impl=lambda *a: dict(reject))
    assert code == 1
    assert "拒绝" in capsys.readouterr().out


def test_compare_command_with_result_files(tmp_path, capsys):
    b, a = tmp_path / "before.json", tmp_path / "after.json"
    b.write_text(json.dumps(_result({"a1": True, "d1": True})))
    a.write_text(json.dumps(_result({"a1": False, "d1": True}, anchors_failed=["a1"])))
    assert gate.main(["--json", "compare", str(b), str(a)]) == 1
    assert json.loads(capsys.readouterr().out)["decision"] == gate.REJECT


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
def test_hook_script_in_temp_repo(tmp_path):
    """在临时仓库里按说明安装样例钩子：改受保护路径且评测回归 → 提交被拒；改其他文件 → 放行。"""
    repo = tmp_path / "repo"
    (repo / "scripts" / "hooks").mkdir(parents=True)
    (repo / "config").mkdir()
    shutil.copy(HERE / "eval-gate.py", repo / "scripts" / "eval-gate.py")
    shutil.copy(HERE / "hooks" / "pre-commit-eval-gate.sh", repo / "scripts" / "hooks" / "pre-commit-eval-gate.sh")
    (repo / "config" / "eval-gate.json").write_text(json.dumps({"protected_paths": ["config/recall-policy.json"]}))
    # 用一个会回归的假评测：把 run 换成直接读两个结果文件的 compare
    before, after = tmp_path / "b.json", tmp_path / "a.json"
    before.write_text(json.dumps(_result({"a1": True, "d1": True})))
    after.write_text(json.dumps(_result({"a1": False, "d1": True}, anchors_failed=["a1"])))
    shim = repo / "scripts" / "eval-gate.py"
    shim.write_text(shim.read_text(encoding="utf-8").replace(
        "verdict = (run_impl or cmd_run)(args, config, repo)\n        verdict[\"protected_hits\"]",
        f"verdict = decide(json.loads(Path({str(before)!r}).read_text()), json.loads(Path({str(after)!r}).read_text()), config=config, compare=lambda a, b: None)\n        verdict[\"protected_hits\"]"))
    env = {**os.environ, "EP_EVAL_GATE_PYTHON": sys.executable, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    run = lambda *cmd: subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True)  # noqa: E731
    assert run("git", "init", "-q").returncode == 0
    hook = repo / ".git" / "hooks" / "pre-commit"
    shutil.copy(repo / "scripts" / "hooks" / "pre-commit-eval-gate.sh", hook)
    hook.chmod(0o755)
    (repo / "notes.txt").write_text("x")
    run("git", "add", "notes.txt")
    ok = run("git", "commit", "-q", "-m", "普通改动")
    assert ok.returncode == 0, ok.stderr + ok.stdout
    (repo / "config" / "recall-policy.json").write_text("{}")
    run("git", "add", "config/recall-policy.json")
    bad = run("git", "commit", "-q", "-m", "改检索配置")
    assert bad.returncode != 0 and "拒绝" in bad.stdout + bad.stderr


def test_full_mode_selects_every_group_without_sampling():
    qs = [{"id": f"{g}{i}", "group": g} for g in ("anchor", "dev", "holdout", "trap") for i in range(5)]
    ev = gate.full_evaluation(CONFIG["evaluation"], qs, repeats=1)
    chosen = gate.select_gate_questions(qs, ev)
    assert {q["id"] for q in chosen} == {q["id"] for q in qs}
    assert ev["repeats"] == 1 and gate.full_evaluation(CONFIG["evaluation"], qs)["repeats"] == CONFIG["evaluation"]["repeats"]
    assert len(gate.select_gate_questions(qs, CONFIG["evaluation"])) < len(qs)   # 默认模式仍是锚点加小抽样


# ---------------------------------------------------------------- known_failing_anchors

def _known(*ids, **kw):
    cfg = {**CONFIG, "known_failing_anchors": [{"id": i, "registered": "2026-12-17", "reason": "虚构原因"} for i in ids]}
    cfg.update(kw)
    return cfg


def test_known_failing_anchor_does_not_block_when_baseline_also_failed():
    before = _result({"a1": False, "a2": True, "d1": True}, anchors_failed=["a1"])
    after = _result({"a1": False, "a2": True, "d1": True}, anchors_failed=["a1"])
    v = gate.decide(before, after, config=_known("a1"), compare=_compare)
    assert v["decision"] == gate.ALLOW and not v["blocked"]
    assert any("a1" in w and "已知失败" in w for w in v["warnings"])


def test_anchor_not_in_list_still_blocks_as_new_regression():
    before = _result({"a1": False, "a2": True}, anchors_failed=["a1"])
    after = _result({"a1": False, "a2": False}, anchors_failed=["a1", "a2"])
    v = gate.decide(before, after, config=_known("a1"), compare=_compare)
    assert v["decision"] == gate.REJECT
    assert any("a2" in r and "a1" not in r for r in v["reasons"])


def test_listed_anchor_that_passed_in_baseline_blocks_when_it_fails_again():
    before = _result({"a1": True}, anchors_failed=[])
    after = _result({"a1": False}, anchors_failed=["a1"])
    v = gate.decide(before, after, config=_known("a1"), compare=_compare)
    assert v["decision"] == gate.REJECT


def test_listed_anchor_without_baseline_is_not_exempt():
    after = _result({"a1": False}, anchors_failed=["a1"])
    assert gate.decide(None, after, config=_known("a1"), compare=_compare)["decision"] == gate.REJECT


def test_passing_listed_anchor_hints_removal():
    before = _result({"a1": False, "d1": True}, anchors_failed=["a1"])
    after = _result({"a1": True, "d1": True})
    v = gate.decide(before, after, config=_known("a1"), compare=_compare)
    assert v["decision"] == gate.ALLOW
    assert any("可从" in w and "移除" in w for w in v["warnings"])


def test_baseline_failure_derived_from_question_outcomes_when_summary_lacks_it():
    before = _result({"a1": False, "d1": True})  # summary.anchors_failed 为空，但题目结果是未过
    after = _result({"a1": False, "d1": True}, anchors_failed=["a1"])
    assert gate.decide(before, after, config=_known("a1"), compare=_compare)["decision"] == gate.ALLOW


def test_known_list_is_capped_and_needs_date_and_reason(tmp_path):
    def load(cfg):
        path = tmp_path / "c.json"
        path.write_text(json.dumps(cfg))
        return gate.load_config(path)

    ok = [{"id": f"a{i}", "registered": "2026-12-17", "reason": "r"} for i in range(5)]
    assert len(load({"known_failing_anchors": ok})["known_failing_anchors"]) == 5
    with pytest.raises(ValueError, match="超过上限"):
        load({"known_failing_anchors": ok + [{"id": "a9", "registered": "2026-12-17", "reason": "r"}]})
    assert len(load({"known_failing_anchors": ok + [{"id": "a9", "registered": "2026-12-17", "reason": "r"}],
                     "known_failing_anchors_max": 6})["known_failing_anchors"]) == 6
    with pytest.raises(ValueError, match="登记日期"):
        load({"known_failing_anchors": [{"id": "a1", "reason": "r"}]})
    with pytest.raises(ValueError, match="原因"):
        load({"known_failing_anchors": [{"id": "a1", "registered": "2026-12-17"}]})
    with pytest.raises(ValueError, match="重复"):
        load({"known_failing_anchors": ok[:1] + ok[:1]})


def test_default_config_has_empty_list_and_shipped_config_is_valid():
    assert gate.load_config(None)["known_failing_anchors"] == []
    assert len(CONFIG["known_failing_anchors"]) <= CONFIG["known_failing_anchors_max"]


def test_hook_script_documents_shared_hooks_and_uninstall():
    text = (HERE / "hooks" / "pre-commit-eval-gate.sh").read_text(encoding="utf-8")
    assert "共享" in text and "git-common-dir" in text and "卸载" in text and "protected_paths" in text
