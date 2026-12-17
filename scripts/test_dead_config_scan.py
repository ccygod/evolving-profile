import importlib.util
import json
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("dead_config_scan", Path(__file__).resolve().parent / "dead-config-scan.py")
scan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scan)


def test_unread_keys_are_listed_and_read_keys_are_not(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text('cfg.get("liveSwitch")\n')
    (src / "test_ignored.py").write_text('cfg.get("onlyInTests")\n')
    config = {"liveSwitch": {"enabled": True}, "deadSwitch": {"enabled": False}, "inner": {"onlyInTests": 1}}
    rows = scan.dead_keys(config, scan.read_sources([src]))
    assert [r["key_path"] for r in rows] == ["/deadSwitch", "/deadSwitch/enabled", "/inner", "/inner/onlyInTests"] or \
        {"/deadSwitch", "/inner/onlyInTests"} <= {r["key_path"] for r in rows}
    assert "/liveSwitch" not in {r["key_path"] for r in rows}


def test_cli_does_not_modify_the_config(tmp_path, capsys):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"k": 1}))
    before = cfg.read_bytes()
    (tmp_path / "s").mkdir()
    assert scan.main(["--config", str(cfg), "--src", str(tmp_path / "s"), "--json"]) == 0
    assert cfg.read_bytes() == before and "k" in capsys.readouterr().out
