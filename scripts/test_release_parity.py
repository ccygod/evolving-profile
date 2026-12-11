"""release-parity: single-file pairs are compared like module files."""
import importlib.util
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
