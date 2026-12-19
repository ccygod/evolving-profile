"""events/ entry scripts apply EP's own switch file through the single host-adapter implementation."""
import os
import subprocess
import sys
from pathlib import Path

EVENTS = Path(__file__).resolve().parents[1]
ENTRIES = ("summarize_pending.py", "summarize.py", "replay.py", "ledger.py", "entity_state.py", "proactive_replay.py")


def test_loader_uses_the_host_adapter_module(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "switches.env").write_text("EP_FORWARD_INTENTS=1\nEP_PROACTIVE_MODE=shadow\n", encoding="utf-8")
    code = ("import os, sys; sys.path.insert(0, sys.argv[1]); import ep_switch_loader as l;"
            "m = l.load_module(); print(m.__file__.replace(os.sep, '/').split('/host-adapter/')[-1]);"
            "l.apply(); print(os.environ.get('EP_FORWARD_INTENTS'), os.environ.get('EP_PROACTIVE_MODE'))")
    env = {k: v for k, v in os.environ.items() if k not in ("EP_FORWARD_INTENTS", "EVOLVING_PROFILE_SWITCH_FILE")}
    env.update(EVOLVING_PROFILE_STATE_ROOT=str(tmp_path), EP_PROACTIVE_MODE="off")
    out = subprocess.run([sys.executable, "-c", code, str(EVENTS)], env=env, capture_output=True, text=True, check=True)
    lines = out.stdout.splitlines()
    assert lines[0] == "lib/ep_switch_file.py"
    assert lines[1].split() == ["1", "off"]


def test_loader_never_raises_when_the_module_is_missing(tmp_path, monkeypatch):
    sys.path.insert(0, str(EVENTS))
    import ep_switch_loader

    monkeypatch.setattr(ep_switch_loader, "_CANDIDATES", ())
    monkeypatch.setenv("EVOLVING_PROFILE_STATE_ROOT", str(tmp_path))
    assert ep_switch_loader.apply() is None


def test_scheduled_entries_apply_it_only_as_main():
    for name in ENTRIES:
        text = (EVENTS / name).read_text(encoding="utf-8")
        at = text.find("ep_switch_loader.apply()")
        assert at > 0, name
        assert text.rfind('if __name__ == "__main__"', 0, at) > 0, name
