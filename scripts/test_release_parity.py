"""release-parity: single-file pairs are compared like module files."""
import importlib.util
import json
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("release_parity", Path(__file__).with_name("release-parity.py"))
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)


def test_file_pairs_report_identical_sanitised_and_code_differences(tmp_path, monkeypatch):
    repo = tmp_path / "repo"; (repo / "scripts").mkdir(parents=True)
    live = tmp_path / "live"; live.mkdir()
    (repo / "scripts" / "a.py").write_text("x = 1\n"); (live / "a.py").write_text("x = 1\n")
    (repo / "scripts" / "b.zsh").write_text('ROOT="$HOME/x"\n'); (live / "b.zsh").write_text('ROOT="/Users/someone/x"\n')
    (repo / "scripts" / "c.py").write_text("y = 2\n"); (live / "c.py").write_text("y = 3\n")
    monkeypatch.setattr(rp, "ROOT", repo)
    report = rp.compare({"personal_patterns": ["/Users/someone"],
                         "file_pairs": {f"scripts/{n}": str(live / n) for n in ("a.py", "b.zsh", "c.py")}})
    files = report["modules"]["(files)"]
    assert (files["identical"], files["sanitised"], files["code"]) == (1, 1, ["scripts/c.py"])
    assert report["unaccepted"] == [{"file": "scripts/c.py", "kind": "code"}]


def test_report_names_services_that_run_straight_from_a_source_checkout(monkeypatch, capsys, tmp_path):
    """复审 B8：对齐检查要把"v6 守护进程与模型路由直接从源码仓运行"这件事连同分支与提交报出来（信息项，不改退出码）。"""
    cfg = tmp_path / "cfg.json"
    cfg.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("EP_RELEASE_PARITY_CONFIG", str(cfg))
    fake = [{"name": "v6-daemon", "pid": 1, "root": "~/src", "branch": "feat-x", "commit": "abc1234", "dirty": False}]
    monkeypatch.setattr(rp, "source_checkout_services", lambda: fake)
    monkeypatch.setattr(sys, "argv", ["release-parity.py"])
    assert rp.main() == 0
    out = capsys.readouterr().out
    assert "v6-daemon" in out and "feat-x" in out and "abc1234" in out
    monkeypatch.setattr(sys, "argv", ["release-parity.py", "--json"])
    rp.main()
    assert json.loads(capsys.readouterr().out)["source_checkout_services"] == fake


def test_installed_only_scripts_are_listed_but_do_not_fail(tmp_path, monkeypatch):
    repo = tmp_path / "repo"; (repo / "scripts").mkdir(parents=True)
    live = tmp_path / "bin"; live.mkdir()
    (repo / "scripts" / "shared.py").write_text("x = 1\n"); (live / "shared.py").write_text("x = 1\n")
    (live / "only-here.py").write_text("y = 1\n"); (live / "kept-local.zsh").write_text("echo 1\n"); (live / "notes.txt").write_text("n\n")
    monkeypatch.setattr(rp, "ROOT", repo)
    cfg = {"installed_script_dirs": {"scripts": str(live)}, "installed_only_accepted": ["scripts/kept-local.zsh"]}
    report = rp.compare(cfg)
    assert report["installed_only_scripts"] == ["scripts/only-here.py"]
    assert report["unaccepted"] == []
