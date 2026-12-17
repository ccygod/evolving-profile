"""7.0 基准运行器与对比工具：默认 dry-run、执行前硬检查、证据边界、逐题配对比较。全部用假子进程和临时目录，不联网、不调模型。"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


run70 = load("run_7_0", "run_7_0.py")
cmp_ = load("compare_results", "compare_results.py")


def args_for(tmp_path, *extra):
    base = ["--dataset", str(tmp_path / "d.json"), "--questions-csv", str(tmp_path / "q.csv"), "--contexts-jsonl", str(tmp_path / "c.jsonl"),
            "--out-dir", str(tmp_path / "out"), "--limit", "10"]
    return [*base, *extra]


@pytest.fixture()
def data(tmp_path):
    for n in ("d.json", "q.csv", "c.jsonl"):
        (tmp_path / n).write_text("x")
    return tmp_path


# ---------------------------------------------------------------- 默认 dry-run

def test_default_is_dry_run_and_runs_nothing(data, capsys):
    calls = []
    code = run70.main(args_for(data), runner=lambda *a, **k: calls.append(a))
    out = capsys.readouterr().out
    assert code == 0 and calls == []
    assert "[dry-run]" in out and "EP_SYNTHETIC_TYPE=eval" in out and "证据边界" in out
    assert not (data / "out").exists()
    for profile in run70.PROFILES:
        assert profile in out
    assert "compare_results.py" in out and "longmemeval_s_ep_sota_12q.json" in out


def test_missing_data_paths_are_reported_not_guessed(capsys):
    assert run70.main(["--bench", "longmemeval"]) == 2
    assert "--dataset" in capsys.readouterr().out


def test_print_api_launch_only_prints(capsys):
    assert run70.main(["--print-api-launch", "--profile", "p70-read"]) == 0
    out = capsys.readouterr().out
    assert "EVOLVING_PROFILE_API_RECALL_CJK_BM25=true" in out and "独立测试库" in out and "15432" in out


def test_profiles_map_to_real_api_switch_names():
    p62 = run70.api_env("p62")
    assert p62["EVOLVING_PROFILE_API_RECALL_STABLE_ORDERING"] == "false"
    assert set(run70.api_env("p70-read")) == set(p62)
    assert run70.api_env("p70-default") == {}
    assert all(v == "true" for v in run70.api_env("p70-read").values())


# ---------------------------------------------------------------- 估算

def test_estimates_scale_with_questions_and_are_labelled_as_estimates():
    a, b = run70.estimate("longmemeval", 12, 3), run70.estimate("longmemeval", 24, 3)
    assert b["total_tokens"] == 2 * a["total_tokens"] and "估算" in a["source"]
    assert a["split"]["read_measured"] == 23851 * 12                       # 读取侧来自历史实测均值
    p = run70.estimate("personamem", 30, 3)
    assert p["total_tokens"] > p["split"]["read_measured"] > 0 and p["contexts"] == 3
    assert 30_000 < a["per_question_tokens"] < 100_000


def test_total_is_sum_over_profiles_and_benches(data):
    ns = run70.argparse.Namespace(bench="both", profile="all", limit=10, max_contexts=3, dataset=data / "d.json", questions_csv=data / "q.csv",
                                  contexts_jsonl=data / "c.jsonl", api_url="http://127.0.0.1:12110", llm_url="x", model="m", judge_model="j",
                                  out_dir=str(data / "out"), execute=False)
    plan = run70.build_plan(ns)
    assert len(plan["runs"]) == 6 and plan["total_estimated_tokens"] == sum(r["estimate"]["total_tokens"] for r in plan["runs"])
    paths = {r["output"] for r in plan["runs"]}
    assert len(paths) == 6 and all("/7.0/" not in p and str(data / "out") in p for p in paths)


# ---------------------------------------------------------------- 执行前硬检查

def execute_args(data, *extra):
    return args_for(data, "--execute", "--bench", "longmemeval", "--profile", "p70-read", *extra)


def refuse(data, capsys, *extra, **kw):
    code = run70.main(execute_args(data, *extra), runner=kw.get("runner", lambda *a, **k: pytest.fail("不该执行")),
                      health=kw.get("health", lambda url: True), state_root=data / "state")
    return code, capsys.readouterr().err


def test_execute_refuses_without_budget_or_profile_confirmation(data, capsys):
    code, err = refuse(data, capsys)
    assert code == 2 and "--budget-tokens 不足" in err and "--api-started-with" in err


def test_execute_refuses_insufficient_budget(data, capsys):
    code, err = refuse(data, capsys, "--budget-tokens", "1000", "--api-started-with", "p70-read")
    assert code == 2 and "预估" in err


def test_execute_refuses_profile_all_and_mismatch(data, capsys):
    code, err = refuse(data, capsys, "--budget-tokens", "99999999", "--api-started-with", "p62")
    assert code == 2 and "必须等于 --profile" in err
    code = run70.main(args_for(data, "--execute", "--profile", "all", "--budget-tokens", "999999999"), runner=lambda *a, **k: pytest.fail("x"),
                      health=lambda u: True, state_root=data / "state")
    assert code == 2 and "一次只跑一个" in capsys.readouterr().err


def test_execute_refuses_the_production_api_unless_explicitly_allowed(data, capsys):
    common = ["--budget-tokens", "99999999", "--api-started-with", "p70-read"]
    code, err = refuse(data, capsys, *common, "--api-url", "http://127.0.0.1:12088")
    assert code == 2 and "生产 API" in err
    code, err = refuse(data, capsys, *common, "--api-url", "http://localhost:12088/")
    assert code == 2 and "生产 API" in err
    calls = []
    code = run70.main(execute_args(data, *common, "--api-url", "http://127.0.0.1:12088", "--allow-shared-api"),
                      runner=lambda cmd, env=None: calls.append(env) or subprocess.CompletedProcess(cmd, 0), health=lambda u: True, state_root=data / "state")
    assert code == 0 and calls


def test_execute_refuses_when_output_exists_or_api_down(data, capsys):
    common = ["--budget-tokens", "99999999", "--api-started-with", "p70-read"]
    out = data / "out" / "p70-read" / "longmemeval-10q.json"
    out.parent.mkdir(parents=True)
    out.write_text("{}")
    code, err = refuse(data, capsys, *common)
    assert code == 2 and "输出已存在" in err
    out.unlink()
    code, err = refuse(data, capsys, *common, health=lambda u: False)
    assert code == 2 and "/health" in err


def test_execute_refuses_a_bench_prefixed_main_bank(data, capsys):
    (data / "state" / "guidance-v1").mkdir(parents=True)
    (data / "state" / "guidance-v1" / "guidance-v1.json").write_text(json.dumps({"bank_id": "bench-mine"}))
    code, err = refuse(data, capsys, "--budget-tokens", "99999999", "--api-started-with", "p70-read")
    assert code == 2 and "bench-" in err


def test_execute_runs_with_eval_marker_and_writes_meta_with_evidence_boundary(data, capsys):
    seen = []

    def runner(cmd, env=None):
        seen.append((cmd, env))
        return subprocess.CompletedProcess(cmd, 0)

    code = run70.main(execute_args(data, "--budget-tokens", "99999999", "--api-started-with", "p70-read"), runner=runner,
                      health=lambda u: True, state_root=data / "state")
    assert code == 0
    cmd, env = seen[0]
    assert env["EP_SYNTHETIC_TYPE"] == "eval" and env["EP_BENCH_PROFILE"] == "p70-read"
    assert "--keep-bank" not in cmd and cmd[cmd.index("--output") + 1].endswith("p70-read/longmemeval-10q.json")
    meta = json.loads((data / "out" / "p70-read" / "longmemeval-10q.meta.json").read_text())
    assert meta["synthetic_type"] == "eval" and meta["kept_bank"] is False and meta["api_url_is_production"] is False
    assert meta["api_env"]["EVOLVING_PROFILE_API_RECALL_CJK_BM25"] == "true"
    assert "单次运行" in meta["evidence_boundary"] and "10 题" in meta["evidence_boundary"]
    assert len(meta["dataset_sha256"]["dataset"]) == 64


def test_the_two_runners_still_use_ephemeral_bench_banks_and_delete_them():
    """run_7_0 的隔离前提：两个跑分脚本建的是 bench- 开头的临时 bank，且默认结束即删。"""
    lme = (HERE / "run_longmemeval.py").read_text()
    pm = (HERE / "run_personamem.py").read_text()
    assert 'f"bench-lme-' in lme and 'f"bench-pmem-' in pm
    assert "if not keep_bank" in lme and "keep_bank" in pm


# ---------------------------------------------------------------- 对比工具

def res(bench, correct, errors=()):
    return {"benchmark": bench, "mode": "ep_sota", "config": {}, "results": [
        {"question_id": f"q{i}", "question_type": "t1" if i % 2 else "t2", "correct": c, "error": "x" if f"q{i}" in errors else None}
        for i, c in enumerate(correct)]}


def test_compare_pairs_by_question_and_counts_fixed_and_broken():
    old = res("LongMemEval-S", [True, False, False, True, False, False, False, False])
    new = res("LongMemEval-S", [True, True, True, False, True, True, True, True])
    r = cmp_.compare(old, new)
    assert r["paired"] == 8 and r["fixed"] == ["q1", "q2", "q4", "q5", "q6", "q7"] and r["broken"] == ["q3"]
    assert r["old_correct"] == 2 and r["new_correct"] == 7
    assert r["verdict"].startswith("没有稳定差异")                       # 6:1 不够 8:1
    assert cmp_.verdict(6, 0).startswith("改进") and cmp_.verdict(8, 1).startswith("改进")
    assert cmp_.verdict(2, 2).startswith("退步") and cmp_.verdict(1, 0).startswith("没有稳定差异")


def test_compare_ignores_errored_and_unpaired_questions():
    old = res("PersonaMem-32K", [True, True, False], errors=("q1",))
    new = res("PersonaMem-32K", [False, True])
    r = cmp_.compare(old, new)
    assert r["paired"] == 1 and r["broken"] == ["q0"] and r["only_old"] == 1 and r["only_new"] == 1


def test_mcnemar_exact_values():
    assert cmp_.mcnemar_exact(0, 0) == 1.0
    assert cmp_.mcnemar_exact(6, 0) == pytest.approx(2 / 64)
    assert cmp_.mcnemar_exact(5, 5) == 1.0
    assert cmp_.mcnemar_exact(8, 1) == pytest.approx(2 * (1 + 9) / 512)


def test_compare_cli_and_cross_benchmark_warning(tmp_path, capsys):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(res("LongMemEval-S", [True, False])))
    b.write_text(json.dumps(res("PersonaMem-32K", [True, True])))
    assert cmp_.main([str(a), str(b)]) == 0
    assert "不是同一个基准" in capsys.readouterr().out
    assert cmp_.main([str(a), str(tmp_path / "nope.json")]) == 2


def test_compare_runs_on_the_real_historical_results():
    results = HERE / "results"
    f = results / "longmemeval_s_ep_sota_12q.json"
    if not f.is_file():
        pytest.skip("历史结果文件不在")
    r = cmp_.compare(cmp_.load(f), cmp_.load(f))
    assert r["paired"] == 12 and r["fixed"] == [] and r["broken"] == []
