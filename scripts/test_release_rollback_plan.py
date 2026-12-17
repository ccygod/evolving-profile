"""回滚演练：只生成计划，不执行；逐文件恢复、新文件隔离不删除、服务与开关清单。全部用临时备份目录。"""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("release_rollback_plan", HERE / "release-rollback-plan.py")
rb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rb)


@pytest.fixture()
def world(tmp_path):
    """两次上线：d1 新增 a.py、改 b.py；d2 改 b.py、新增 c.py、改 config。live 文件已是上线后的样子。"""
    state = tmp_path / ".evolving-profile"
    adapter = state / "runtime" / "host-adapter"
    api = state / "runtime" / "api"
    cfg = state / "runtime" / "config"
    for d in (adapter, api, cfg, tmp_path / "backups"):
        d.mkdir(parents=True)
    live = {"a": adapter / "a.py", "b": adapter / "b.py", "c": api / "c.py", "cfg": cfg / "recall-policy.json"}
    live["a"].write_text("a = 0\n")
    live["b"].write_text("b = 3\n")
    live["c"].write_text("c = 0\n")
    live["cfg"].write_text(json.dumps({"delivery": {"mode": "annotate", "annotate": {"enabled": True}}, "other": {"apply_enabled": False}}))

    def deploy(name, files):
        d = tmp_path / "backups" / name
        d.mkdir()
        rows = []
        for path, kind, old in files:
            backup = None
            if old is not None:
                backup = d / path.name
                backup.write_text(old)
            rows.append({"live": str(path), "backup": str(backup) if backup else None, "kind": kind})
        (d / "manifest.json").write_text(json.dumps({"base": "aaa", "head": "bbb", "files": rows}))

    deploy("deploy-20261217-010000", [(live["a"], "new", None), (live["b"], "patched", "b = 1\n")])
    deploy("deploy-20261217-020000", [(live["b"], "patched", "b = 2\n"), (live["c"], "new", None), (live["cfg"], "patched", "{}")])
    docs = tmp_path / "CONFIG-REFERENCE.md"
    docs.write_text("## 1. API\n\n| Name | Default | What | If off |\n| --- | --- | --- | --- |\n"
                    "| `RECALL_STABLE_ORDERING` | **on** | ties by id | order varies |\n"
                    "| `RECALL_VALUE_CHANNEL` | off | value arm | none |\n"
                    "| `RECALL_VALUE_CHANNEL_LIMIT` | 200 | cap | - |\n"
                    "| `delivery.mode` | `annotate` in shipped | mode | legacy |\n")
    return {"root": tmp_path / "backups", "live": live, "docs": docs, "config": cfg, "state": state, "tmp": tmp_path}


def plan(w, **kw):
    return rb.build_plan(w["root"], docs=w["docs"], config_dir=w["config"], **kw)


def test_plan_uses_the_state_before_the_earliest_deploy_in_range(world):
    p = plan(world, to="deploy-20261217-010000")
    by_live = {Path(i["live"]).name: i for i in p["files"]}
    assert by_live["b.py"]["action"] == "restore" and Path(by_live["b.py"]["backup"]).read_text() == "b = 1\n"   # 不是 v2
    assert by_live["a.py"]["action"] == "quarantine" and by_live["c.py"]["action"] == "quarantine"
    assert by_live["b.py"]["changed_by"] == ["deploy-20261217-010000", "deploy-20261217-020000"]
    assert p["counts"] == {"restore": 2, "quarantine": 2, "blocked": 0}
    assert p["deploys_undone"] == ["deploy-20261217-020000", "deploy-20261217-010000"]      # 新到旧
    assert p["dry_run"] is True


def test_last_n_only_undoes_the_latest(world):
    p = plan(world, last=1)
    names = {Path(i["live"]).name: i for i in p["files"]}
    assert set(names) == {"b.py", "c.py", "recall-policy.json"}
    assert Path(names["b.py"]["backup"]).read_text() == "b = 2\n"


def test_planning_changes_nothing_on_disk(world):
    before = {str(p): p.read_bytes() for p in world["tmp"].rglob("*") if p.is_file()}
    plan(world, all_=True)
    after = {str(p): p.read_bytes() for p in world["tmp"].rglob("*") if p.is_file()}
    assert before == after


def test_missing_backup_blocks_the_plan(world):
    (world["root"] / "deploy-20261217-020000" / "b.py").unlink()
    p = plan(world, last=1)
    assert p["counts"]["blocked"] == 1 and any("备份缺失" in x for x in p["problems"])


def test_services_map_to_launchd_labels(world):
    p = plan(world, all_=True)
    areas = {s["area"]: s for s in p["services"]}
    assert "com.evolving-profile.api-shadow" in areas["runtime/api"]["labels"]
    assert areas["runtime/host-adapter"]["labels"] == [] and "自动重载" in areas["runtime/host-adapter"]["note"]
    assert "com.evolving-profile.status-shadow" in areas["runtime/config"]["labels"]


def test_switches_come_from_docs_and_live_config(world):
    sw = plan(world, all_=True)["switches"]
    assert {r["name"] for r in sw["documented_default_on"]} == {"RECALL_STABLE_ORDERING", "delivery.mode"}
    assert {r["name"] for r in sw["documented"]} >= {"RECALL_VALUE_CHANNEL", "RECALL_VALUE_CHANNEL_LIMIT"}
    assert sw["live_flags_on"] == [{"file": "recall-policy.json", "key": "delivery.annotate.enabled"}]
    assert plan(world, all_=True)["switches"]["live_flags_on"]
    no_live = rb.build_plan(world["root"], docs=world["docs"], config_dir=world["config"], include_live=False, all_=True)
    assert no_live["switches"]["live_flags_on"] == []


def test_unknown_target_and_missing_selector(world):
    with pytest.raises(ValueError):
        plan(world, to="deploy-nope")
    with pytest.raises(ValueError):
        plan(world)
    with pytest.raises(ValueError):
        rb.build_plan(world["tmp"] / "empty", all_=True)


def test_emitted_script_is_valid_shell_never_deletes_and_guards_restarts(world, tmp_path):
    p = plan(world, to="deploy-20261217-010000")
    out = rb.emit(p, tmp_path / "out")
    script = Path(out["script"]).read_text()
    assert subprocess.run(["zsh", "-n", out["script"]], capture_output=True).returncode == 0   # 语法正确
    assert "rm " not in script and "rm -" not in script                                        # 从不删除
    assert "quarantine" in script and "cp -p" in script and ".rollbacktmp" in script
    assert 'ROLLBACK_RESTART:-0' in script and "launchctl kickstart" in script
    assert os.access(out["script"], os.X_OK)
    assert json.loads(Path(out["plan"]).read_text())["counts"]["restore"] == 2
    assert "只是计划" in Path(out["markdown"]).read_text()


def test_emitted_script_actually_rolls_back_a_sandbox_copy(world, tmp_path):
    """演练：在临时目录里真的跑一遍生成的脚本（恢复、隔离、另存现状），然后核对结果。"""
    p = plan(world, to="deploy-20261217-010000")
    out = rb.emit(p, tmp_path / "out")
    save = tmp_path / "save"
    done = subprocess.run(["zsh", out["script"]], capture_output=True, text=True, env={**os.environ, "ROLLBACK_SAVE_DIR": str(save)})
    assert done.returncode == 0, done.stderr
    live = world["live"]
    assert live["b"].read_text() == "b = 1\n"
    assert not live["a"].exists() and not live["c"].exists()
    assert any(save.joinpath("quarantine").rglob("a.py")) and any(save.joinpath("before").rglob("b.py"))   # 现状另存、新文件隔离而非删除


def test_main_list_and_exit_codes(world, capsys):
    assert rb.main(["--manifests", str(world["root"]), "--list"]) == 0
    assert "deploy-20261217-010000" in capsys.readouterr().out
    assert rb.main(["--manifests", str(world["root"]), "--to", "deploy-nope"]) == 2
    assert rb.main(["--manifests", str(world["root"])]) == 2
    code = rb.main(["--manifests", str(world["root"]), "--last", "1", "--docs", str(world["docs"]), "--config-dir", str(world["config"]), "--json"])
    assert code == 0 and json.loads(capsys.readouterr().out)["dry_run"] is True
    (world["root"] / "deploy-20261217-020000" / "b.py").unlink()
    assert rb.main(["--manifests", str(world["root"]), "--last", "1", "--no-live-flags"]) == 1


def test_main_without_emit_writes_nothing(world, tmp_path, capsys):
    before = sorted(p.name for p in tmp_path.rglob("*"))
    rb.main(["--manifests", str(world["root"]), "--all", "--docs", str(world["docs"]), "--config-dir", str(world["config"])])
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


def test_preflight_stops_before_touching_anything_when_a_target_directory_is_missing(world, tmp_path):
    p = plan(world, to="deploy-20261217-010000")
    out = rb.emit(p, tmp_path / "out")
    live_b = world["live"]["b"]
    before = live_b.read_text()
    import shutil
    moved = tmp_path / "moved-away"
    shutil.move(str(live_b.parent), str(moved))
    save = tmp_path / "save"
    done = subprocess.run(["zsh", out["script"]], capture_output=True, text=True, env={**os.environ, "ROLLBACK_SAVE_DIR": str(save)})
    assert done.returncode == 1 and "目标目录不存在" in done.stderr
    assert (moved / live_b.name).read_text() == before            # 一个文件都没改
    assert not list(save.joinpath("quarantine").rglob("*.py")) if save.exists() else True


def test_data_prep_prints_by_default_and_runs_only_when_asked(world, tmp_path):
    p = plan(world, to="deploy-20261217-010000")
    out = rb.emit(p, tmp_path / "out")
    script = Path(out["script"]).read_text()
    assert "process-journal.py" in script and "retracted" in script and "ROLLBACK_DATA_PREP" in script
    assert script.index("0b. 数据层预处理") < script.index("--- 1. 逐文件恢复")      # 在恢复旧代码之前
    assert "downgrade" in script and "回退口径" in script
    adapter = tmp_path / "adapter"
    adapter.mkdir()
    (adapter / "process-journal.py").write_text("import pathlib, sys\npathlib.Path(sys.argv[0]).with_name('ran-' + sys.argv[1]).write_text('x')\n")
    base_env = {**os.environ, "ROLLBACK_HOST_ADAPTER": str(adapter), "ROLLBACK_PYTHON": "python3"}
    done = subprocess.run(["zsh", out["script"]], capture_output=True, text=True, env={**base_env, "ROLLBACK_SAVE_DIR": str(tmp_path / "s1")})
    assert done.returncode == 0 and "[只打印，未执行]" in done.stdout and not (adapter / "ran-compact").exists()
    (world["live"]["b"].parent / "x").mkdir(exist_ok=True)
    done = subprocess.run(["zsh", out["script"]], capture_output=True, text=True,
                          env={**base_env, "ROLLBACK_SAVE_DIR": str(tmp_path / "s2"), "ROLLBACK_DATA_PREP": "1"})
    assert done.returncode == 0, done.stderr
    assert (adapter / "ran-compact").exists() and "[未导出]" in done.stdout   # 没给数据库连接串时不碰数据库


def test_manifest_root_has_no_default_path(world, monkeypatch, capsys):
    monkeypatch.delenv("EP_DEPLOY_MANIFESTS_ROOT", raising=False)
    assert rb.main(["--list"]) == 2 and "EP_DEPLOY_MANIFESTS_ROOT" in capsys.readouterr().err
    assert not hasattr(rb, "DEFAULT_MANIFESTS")
