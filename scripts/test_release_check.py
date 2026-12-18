"""release-check：各步用假对象（假子进程、假 HTTP、假数据库、临时仓库）验证通过/不通过/跳过与原因，且全程无写操作。"""
import importlib.util
import json
import os
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("release_check", HERE / "release-check.py")
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)

PH1 = "[[待发版补" + "：版本号]]"
PH2 = "[[TBD-AT-" + "RELEASE: version]]"


class FakeEnv(rc.Env):
    def __init__(self, repo, state_root=None):
        super().__init__(repo, state_root or repo / "state")
        self.python = "python"
        self.calls = []
        self.responses = {}          # 命令片段 -> (code, out, err)
        self.http = {}               # url -> (status, err)
        self.db = ("evolving_profile", ["head1"])
        self.db_error = None
        self.files = None
        self.api_tests = []

    def run(self, cmd, cwd=None, env_extra=None, timeout=1800, unset=()):
        self.calls.append({"cmd": list(map(str, cmd)), "cwd": str(cwd), "env_extra": env_extra, "unset": unset})
        joined = " ".join(map(str, cmd))
        for frag, resp in self.responses.items():
            if frag in joined:
                return resp
        return 0, "", ""

    def http_status(self, url, timeout=3):
        return self.http.get(url, (200, ""))

    def db_version(self):
        if self.db_error:
            raise RuntimeError(self.db_error)
        return self.db

    def git_files(self):
        if self.files is not None:
            return self.files
        return super().git_files()

    def changed_api_tests(self, base_ref):
        return self.api_tests


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "scripts").mkdir(parents=True)
    (r / "config").mkdir()
    (r / "VERSION").write_text("7.0.0\n")
    (r / "CHANGELOG-7.0.md").write_text("# 更新日志\n\n版本：`7.0.0`　发布日期：`2026-12-30`\n")
    (r / "config" / "release-manifest.json").write_text(json.dumps({"product_version": "7.0.0"}))
    return r


def pytest_out(passed=10, failed=()):
    lines = [f"FAILED {n} - boom" for n in failed]
    tail = ", ".join([f"{len(failed)} failed"] * bool(failed) + [f"{passed} passed"])
    return "\n".join([*lines, f"=== {tail} in 1.0s ==="])


# ---------------------------------------------------------------- 单步

def test_parity_pass_fail_and_skip(repo):
    env = FakeEnv(repo)
    env.responses["release-parity.py"] = (0, json.dumps({"modules": {"host-adapter": {"identical": 5, "code": []}}, "unaccepted": [], "syntax_errors": []}), "")
    assert rc.step_parity(env, {})["status"] == "pass"
    env.responses["release-parity.py"] = (1, json.dumps({"modules": {}, "unaccepted": [{"file": "a.py", "kind": "code"}], "syntax_errors": []}), "")
    out = rc.step_parity(env, {})
    assert out["status"] == "fail" and "1 项未接受" in out["reason"] and out["detail"]["unaccepted"][0]["file"] == "a.py"
    env.responses["release-parity.py"] = (2, "", "config unavailable")
    out = rc.step_parity(env, {})
    assert out["status"] == "skip" and "release-parity.json" in out["reason"]


def test_secrets_reports_paths_only(repo):
    env = FakeEnv(repo)
    env.responses["scan-release-secrets.py"] = (0, json.dumps({"status": "passed", "scanned_text_files": 12, "findings": [],
                                                              "personal_bank_check": "checked"}) + "\nok", "")
    assert rc.step_secrets(env, {})["status"] == "pass"
    env.responses["scan-release-secrets.py"] = (1, json.dumps({"status": "failed", "scanned_text_files": 12,
                                                              "findings": [{"path": "x.py", "line": 3, "reason": "api_key"}]}) + "\nfailed", "")
    out = rc.step_secrets(env, {})
    assert out["status"] == "fail" and out["detail"]["findings"][0] == {"path": "x.py", "line": 3, "reason": "api_key"}


def test_secrets_without_personal_bank_check_is_a_warning_not_a_pass(repo):
    """复审 A1：扫描没查个人库编号时不能报"通过"；扫描子进程拿到的是同一个状态目录。"""
    env = FakeEnv(repo)
    env.responses["scan-release-secrets.py"] = (0, json.dumps({"status": "passed", "scanned_text_files": 12, "findings": [],
                                                              "personal_bank_check": "not_checked"}) + "\nok", "")
    out = rc.step_secrets(env, {})
    assert out["status"] == "warn" and "未检查个人库编号" in out["reason"]
    env.responses["scan-release-secrets.py"] = (0, json.dumps({"status": "passed", "scanned_text_files": 12, "findings": []}), "")
    assert rc.step_secrets(env, {})["status"] == "warn"  # 旧版扫描输出没有该字段，也不算查过
    call = [c for c in env.calls if any("scan-release-secrets.py" in x for x in c["cmd"])][-1]
    assert call["env_extra"]["EVOLVING_PROFILE_STATE_ROOT"] == str(env.state_root)


def test_mechanisms_check(repo):
    env = FakeEnv(repo)
    assert rc.step_mechanisms(env, {})["status"] == "skip"
    (repo / "host-adapter").mkdir()
    (repo / "host-adapter" / "mechanism-registry.py").write_text("")
    env.responses["mechanism-registry.py"] = (0, json.dumps({"problems": []}), "")
    assert rc.step_mechanisms(env, {})["status"] == "pass"
    env.responses["mechanism-registry.py"] = (1, json.dumps({"problems": ["x"]}), "")
    assert rc.step_mechanisms(env, {})["status"] == "fail"


def test_pytest_known_failures_are_whitelisted_and_shown(repo):
    (repo / "host-adapter").mkdir()
    env = FakeEnv(repo)
    env.responses["pytest"] = (1, pytest_out(40, ["test_x.py::T::test_runtime_recovery_tool_is_listed_and_callable"]), "")
    out = rc.step_unit(env, {}, "host-adapter")
    assert out["status"] == "pass" and "白名单" in out["reason"]
    assert out["detail"]["known_failures"][0]["test"].endswith("callable") and out["detail"]["new_failures"] == []


def test_new_failure_is_not_whitelisted(repo):
    (repo / "controller").mkdir()
    env = FakeEnv(repo)
    env.responses["pytest"] = (1, pytest_out(5, ["test_a.py::test_new_bug",
                                               "test_retrieval_quality_contract.py::test_short_two_character_chinese_subjects_are_valid_graph_anchors"]), "")
    out = rc.step_unit(env, {}, "controller")
    assert out["status"] == "fail" and out["detail"]["new_failures"] == ["test_a.py::test_new_bug"] and len(out["detail"]["known_failures"]) == 1
    # 同名失败出现在别的目录不享受白名单
    (repo / "guidance").mkdir()
    env.responses["pytest"] = (1, pytest_out(5, ["t.py::test_short_two_character_chinese_subjects_are_valid_graph_anchors"]), "")
    assert rc.step_unit(env, {}, "guidance")["status"] == "fail"


def test_pytest_collection_error_and_timeout_and_empty(repo):
    (repo / "status").mkdir()
    env = FakeEnv(repo)
    env.responses["pytest"] = (2, "ImportError while collecting", "")
    out = rc.step_unit(env, {}, "status")
    assert out["status"] == "fail" and "没有解析到失败用例" in out["reason"]
    env.responses["pytest"] = (124, "", "超时 2400 秒")
    assert rc.step_unit(env, {}, "status")["status"] == "fail"
    env.responses["pytest"] = (5, "no tests ran", "")
    assert rc.step_unit(env, {}, "status")["status"] == "skip"
    assert rc.step_unit(env, {}, "events")["status"] == "skip"           # 目录不存在


def test_unit_commands_run_in_each_dir_without_bytecode_or_cache(repo):
    (repo / "events").mkdir()
    env = FakeEnv(repo)
    env.responses["pytest"] = (0, pytest_out(3), "")
    rc.step_unit(env, {}, "events")
    call = env.calls[0]
    assert call["cwd"].endswith("events") and "no:cacheprovider" in call["cmd"] and "-m" in call["cmd"]


def test_api_subset_uses_shim_and_unsets_database_url(repo):
    (repo / "api" / "tests").mkdir(parents=True)
    (repo / "api" / "tests" / "test_a.py").write_text("")
    env = FakeEnv(repo)
    env.api_tests = ["tests/test_a.py", "tests/test_gone.py"]
    env.responses["pytest"] = (0, pytest_out(7), "")
    out = rc.step_unit(env, {}, "api")
    call = env.calls[0]
    assert out["status"] == "pass" and out["detail"]["tests"] == ["tests/test_a.py"]
    assert "xdist_shim" in call["cmd"] and "addopts=" in call["cmd"] and "EVOLVING_PROFILE_API_DATABASE_URL" in call["unset"]
    assert "PYTHONPATH" in call["env_extra"]
    assert not Path(call["env_extra"]["PYTHONPATH"]).exists()               # 临时替身目录已清理


def test_llm_single_entry(repo):
    env = FakeEnv(repo)
    assert rc.step_llm_single_entry(env, {})["status"] == "skip"
    (repo / "guidance").mkdir()
    (repo / "guidance" / "test_llm_single_entry.py").write_text("")
    env.responses["pytest"] = (1, pytest_out(2, ["guidance/test_llm_single_entry.py::test_no_direct_calls"]), "")
    assert rc.step_llm_single_entry(env, {})["status"] == "fail"


def test_eval_gate_skipped_by_default_and_needs_a_baseline(repo):
    env = FakeEnv(repo)
    out = rc.step_eval_gate(env, {})
    assert out["status"] == "skip" and "--with-eval" in out["reason"] and env.calls == []
    assert rc.step_eval_gate(env, {"with_eval": True})["status"] == "fail"


def test_eval_gate_release_mode_runs_full_against_baseline_in_scratch_dir(repo):
    env = FakeEnv(repo)
    env.responses["eval-gate.py"] = (0, json.dumps({"decision": "ALLOW", "reasons": ["ok"], "warnings": [], "comparison": {"paired": 200}, "questions": 242}), "")
    out = rc.step_eval_gate(env, {"with_eval": True, "eval_baseline": "base.json", "eval_repeats": 1})
    cmd = env.calls[0]["cmd"]
    assert out["status"] == "pass" and "--full" in cmd and cmd[cmd.index("--baseline") + 1] == "base.json"
    gate_dir = Path(cmd[cmd.index("--gate-dir") + 1])
    assert not gate_dir.exists()                                            # 评测结果只落临时目录，结束即删
    assert env.calls[0]["env_extra"]["EP_SYNTHETIC_TYPE"] == "eval"
    env.responses["eval-gate.py"] = (1, json.dumps({"decision": "REJECT", "reasons": ["相对基线回归：改坏 3 题"]}), "")
    assert rc.step_eval_gate(env, {"with_eval": True, "eval_baseline": "b"})["status"] == "fail"
    env.responses["eval-gate.py"] = (0, json.dumps({"decision": "INSUFFICIENT", "reasons": ["没有可比的基线结果"]}), "")
    assert rc.step_eval_gate(env, {"with_eval": True, "eval_baseline": "b"})["status"] == "fail"
    assert rc.step_eval_gate(env, {"with_eval": True, "eval_baseline": "b", "eval_insufficient_ok": True})["status"] == "warn"


def test_placeholders_counts_both_token_forms(repo):
    (repo / "docs").mkdir()
    (repo / "CHANGELOG-7.0.md").write_text(f"版本：`7.0.0` {PH1}\n")
    (repo / "docs" / "a.md").write_text(f"x {PH2} y {PH2}\n")
    (repo / "docs" / "clean.md").write_text("no placeholders\n")
    env = FakeEnv(repo)
    env.files = ["CHANGELOG-7.0.md", "docs/a.md", "docs/clean.md", "scripts/release-check.py"]
    out = rc.step_placeholders(env, {})
    assert out["status"] == "fail" and out["detail"]["total"] == 3 and set(out["detail"]["files"]) == {"CHANGELOG-7.0.md", "docs/a.md"}
    (repo / "docs" / "a.md").write_text("done\n")
    (repo / "CHANGELOG-7.0.md").write_text("版本：`7.0.0`\n")
    assert rc.step_placeholders(env, {})["status"] == "pass"


def test_version_consistency(repo):
    env = FakeEnv(repo)
    assert rc.step_version(env, {})["status"] == "pass"
    (repo / "VERSION").write_text("7.0.1\n")
    out = rc.step_version(env, {})
    assert out["status"] == "fail" and "CHANGELOG-7.0.md 写的是 7.0.0" in out["reason"] and "product_version" in out["reason"]
    (repo / "VERSION").write_text("7.0.0\n")
    (repo / "CHANGELOG-7.0.md").write_text(f"版本：`{PH1}`\n")
    assert rc.step_version(env, {})["status"] == "fail"
    (repo / "CHANGELOG-7.0.md").unlink()
    assert "没有 CHANGELOG-7.0.md" in rc.step_version(env, {})["reason"]


def make_migrations(repo, chain):
    vdir = repo / "api" / "evolving_profile_api" / "alembic" / "versions"
    vdir.mkdir(parents=True)
    prev = None
    for rev in chain:
        (vdir / f"{rev}_x.py").write_text(f'revision = "{rev}"\ndown_revision = {json.dumps(prev) if prev else "None"}\n')
        prev = rev
    return vdir


def test_alembic_graph_head_and_merge_points(tmp_path):
    v = tmp_path / "v"
    v.mkdir()
    (v / "a.py").write_text('revision: str = "a"\ndown_revision: Union[str, None] = None\n')
    (v / "b.py").write_text('revision = "b"\ndown_revision = "a"\n')
    (v / "c.py").write_text('revision = "c"\ndown_revision = ("a", "b")\n')
    graph, heads = rc.alembic_graph(v)
    assert graph["c"] == ["a", "b"] and heads == ["c"]


def test_migrations_match_behind_unknown_and_unreachable(repo):
    make_migrations(repo, ["m1", "m2", "m3"])
    env = FakeEnv(repo)
    env.db = ("evolving_profile", ["m3"])
    assert rc.step_migrations(env, {})["status"] == "pass"
    env.db = ("evolving_profile", ["m1"])
    out = rc.step_migrations(env, {})
    assert out["status"] == "warn" and out["detail"]["pending_migrations"] == 2
    env.db = ("evolving_profile", ["zzz"])
    out = rc.step_migrations(env, {})
    assert out["status"] == "fail" and "只报告" in out["reason"]
    env.db = ("some_other_db", ["m3"])
    assert rc.step_migrations(env, {})["status"] == "fail"
    env.db_error = "connection refused"
    assert rc.step_migrations(env, {})["status"] == "skip"


def test_migrations_with_two_heads_fails(repo):
    vdir = make_migrations(repo, ["m1"])
    (vdir / "other.py").write_text('revision = "o1"\ndown_revision = "m1"\n')
    (vdir / "m2.py").write_text('revision = "m2"\ndown_revision = "m1"\n')
    assert rc.step_migrations(FakeEnv(repo), {})["status"] == "fail"


def test_services_probe(repo):
    env = FakeEnv(repo)
    assert rc.step_services(env, {})["status"] == "pass"
    env.http["http://127.0.0.1:12079/health"] = (None, "URLError")
    env.http["http://127.0.0.1:12098/api/status"] = (500, "")
    out = rc.step_services(env, {})
    assert out["status"] == "fail" and "controller" in out["reason"] and "status" in out["reason"]
    assert len(out["detail"]["services"]) == 5
    env.http["http://127.0.0.1:9999/"] = (307, "")        # 控制台返回重定向算活着
    assert rc.step_services(env, {"services": [("console", "http://127.0.0.1:9999/", range(200, 400))]})["status"] == "pass"


def test_freshness_step(repo):
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "process-freshness.py").write_text("#")
    env = FakeEnv(repo)
    clean = {"checked": 3, "stale": 0, "possible": 0, "pending_hot_reload": 1, "processes": []}
    env.responses["process-freshness.py"] = (0, json.dumps(clean), "")
    assert rc.step_freshness(env, {})["status"] == "pass"
    stale = {"checked": 3, "stale": 1, "possible": 1, "processes": [
        {"name": "worker", "pid": 7, "status": "stale", "fix": "launchctl kickstart -k x", "findings": [
            {"kind": "code", "scope": "primary", "file": "~/a.py", "newer_by": "2 天", "hint": "h"}]}]}
    env.responses["process-freshness.py"] = (0, json.dumps(stale), "")
    out = rc.step_freshness(env, {})
    assert out["status"] == "warn" and "worker" in out["reason"] and out["detail"]["processes"][0]["fix"].startswith("launchctl")
    env.responses["process-freshness.py"] = (0, json.dumps({"checked": 0, "stale": 0, "possible": 0, "processes": []}), "")
    assert rc.step_freshness(env, {})["status"] == "skip"
    env.responses["process-freshness.py"] = (1, "oops", "boom")
    assert rc.step_freshness(env, {})["status"] == "fail"


def test_backup_coverage(tmp_path, repo):
    state = tmp_path / "st"
    (state / "model-tiers").mkdir(parents=True)
    (state / "model-tiers" / "calibration.json").write_text("{}")
    env = FakeEnv(repo, state)
    assert rc.step_backup_coverage(env, {})["status"] == "pass"
    (state / "model-tiers" / "mystery.bin").write_text("x")
    out = rc.step_backup_coverage(env, {})
    assert out["status"] == "fail" and out["detail"]["uncovered"] == ["model-tiers/mystery.bin"]
    assert rc.step_backup_coverage(FakeEnv(repo, tmp_path / "nope"), {})["status"] == "skip"


# ---------------------------------------------------------------- 编排

def test_select_steps_only_skip_and_unit_alias():
    assert rc.select_steps(None, None) == rc.STEP_ORDER
    assert rc.select_steps("version,parity", None) == ["parity", "version"]
    assert rc.select_steps("unit", "unit:api") == [f"unit:{d}" for d in rc.UNIT_DIRS if d != "api"]
    assert "services" not in rc.select_steps(None, "services")
    with pytest.raises(ValueError):
        rc.select_steps("nope", None)


def test_run_checks_summary_and_verdict(repo):
    env = FakeEnv(repo)
    env.responses["release-parity.py"] = (0, json.dumps({"modules": {}, "unaccepted": [], "syntax_errors": []}), "")
    env.http["http://127.0.0.1:12088/health"] = (None, "URLError")
    doc = rc.run_checks(env, ["parity", "version", "services"], {})
    assert doc["schema"] == "ep.release-check.v1" and doc["verdict"] == "fail"
    assert doc["counts"] == {"pass": 2, "fail": 1, "warn": 0, "skip": 0}
    assert [s["id"] for s in doc["steps"]] == ["parity", "version", "services"]
    text = rc.render_text(doc)
    assert "不通过" in text and "services" in text and "结论：不通过" in text
    assert {w["dir"] for w in doc["known_failures_whitelist"]} >= {"host-adapter", "controller", "api"}


def test_a_crashing_step_is_reported_not_raised(repo, monkeypatch):
    env = FakeEnv(repo)
    monkeypatch.setitem(rc.STEPS, "parity", lambda e, o: (_ for _ in ()).throw(RuntimeError("boom")))
    doc = rc.run_checks(env, ["parity"], {})
    assert doc["steps"][0]["status"] == "fail" and "检查本身出错" in doc["steps"][0]["reason"]


def test_skipped_steps_appear_with_reason_and_jobs_run_in_order(repo):
    env = FakeEnv(repo)
    doc = rc.run_checks(env, ["version", "placeholders"], {}, skipped={"parity": "按 --only/--skip 跳过"}, jobs=2)
    ids = [s["id"] for s in doc["steps"]]
    assert ids == ["parity", "placeholders", "version"] and doc["counts"]["skip"] == 1


def test_main_exit_codes_list_json_and_out(repo, tmp_path, capsys):
    env = FakeEnv(repo)
    assert rc.main(["--list"]) == 0 and "backup-coverage" in capsys.readouterr().out
    assert rc.main(["--only", "nope"]) == 2
    out_file = tmp_path / "r.json"
    code = rc.main(["--only", "version", "--json", "--out", str(out_file)], env=env)
    doc = json.loads(capsys.readouterr().out)
    assert code == 0 and doc["verdict"] == "pass" and json.loads(out_file.read_text())["counts"]["pass"] == 1
    (repo / "VERSION").write_text("9.9.9\n")
    assert rc.main(["--only", "version"], env=env) == 1


def test_no_step_writes_into_the_repo_or_state(repo, tmp_path):
    """假环境下跑完全部步骤：仓库与状态目录的文件清单不变（只读）。"""
    state = tmp_path / "st"
    state.mkdir()
    before = sorted(str(p) for p in list(repo.rglob("*")) + list(state.rglob("*")))
    env = FakeEnv(repo, state)
    env.responses["release-parity.py"] = (2, "", "")
    env.responses["scan-release-secrets.py"] = (0, json.dumps({"status": "passed", "scanned_text_files": 1, "findings": []}), "")
    env.responses["pytest"] = (0, pytest_out(1), "")
    rc.run_checks(env, rc.STEP_ORDER, {})
    after = sorted(str(p) for p in list(repo.rglob("*")) + list(state.rglob("*")))
    assert before == after


def test_source_has_no_write_primitives_outside_scratch_dirs():
    """静态约束：写文件只出现在 --out 和临时目录里。"""
    text = (HERE / "release-check.py").read_text(encoding="utf-8")
    assert text.count(".write_text(") == 2        # xdist 替身（临时目录）与 --out
    assert "git\", \"-C\", str(self.repo), \"add" not in text and "rm -" not in text and "alembic upgrade" not in text


def test_checklist_names_real_files_and_real_steps():
    """发版清单与脚本不脱节：清单里的 bin 文件、检查步骤都真实存在。"""
    import re
    text = (HERE / "RELEASE-CHECKLIST-7.0.md").read_text(encoding="utf-8")
    section = text.split("### 4.1")[1].split("### 4.2")[0]
    for name in re.findall(r"^\| `([^`]+)` \|", section, re.M):
        assert (HERE / name).is_file(), name
    steps = text.split("## 1.")[1].split("## 2.")[0]
    for name in re.findall(r"^\| `([^`]+)` \|", steps, re.M):
        assert name.rstrip("*").rstrip(":") in " ".join(rc.STEP_ORDER) or name == "unit:*", name
    assert "/Users/" not in text


def test_version_flags_a_changelog_newer_than_version(repo):
    (repo / "VERSION").write_text("6.2.11\n")
    (repo / "config" / "release-manifest.json").write_text(json.dumps({"product_version": "6.2.11"}))
    (repo / "CHANGELOG-6.2.md").write_text("版本：`6.2.11`\n")
    out = rc.step_version(FakeEnv(repo), {})
    assert out["status"] == "fail" and "CHANGELOG-7.0.md" in out["reason"]
    (repo / "CHANGELOG-7.0.md").unlink()
    assert rc.step_version(FakeEnv(repo), {})["status"] == "pass"


def test_service_probe_retries_once_after_a_slow_first_answer(repo):
    class Slow(FakeEnv):
        n = 0

        def http_status(self, url, timeout=15):
            Slow.n += 1
            return (None, "TimeoutError") if Slow.n == 1 else (200, "")

    out = rc.step_services(Slow(repo), {"services": [("worker", "http://127.0.0.1:12089/health", range(200, 300))]})
    assert out["status"] == "pass"
