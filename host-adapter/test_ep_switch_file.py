"""EP's own switch file (<state root>/config/switches.env) and `ep switch`."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lib import ep_switch_file as sf

HERE = Path(__file__).resolve().parent


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_setdefault_semantics_environment_wins(tmp_path):
    path = _write(tmp_path / "config" / "switches.env", "EP_FORWARD_INTENTS=1\nEP_PROACTIVE_MODE=shadow\n")
    env = {"EP_PROACTIVE_MODE": "off"}
    report = sf.apply(str(path), environ=env)
    assert env == {"EP_PROACTIVE_MODE": "off", "EP_FORWARD_INTENTS": "1"}
    assert report["loaded"] == ["EP_FORWARD_INTENTS"]
    assert report["overridden"] == ["EP_PROACTIVE_MODE"]
    assert report["status"] == "read"


def test_default_path_follows_state_root_and_override(tmp_path):
    assert sf.switch_file_path(environ={"EVOLVING_PROFILE_STATE_ROOT": str(tmp_path)}) == str(tmp_path / "config" / "switches.env")
    assert sf.switch_file_path(environ={sf.OVERRIDE_ENV: "off"}) is None
    assert sf.switch_file_path(environ={sf.OVERRIDE_ENV: str(tmp_path / "x.env")}) == str(tmp_path / "x.env")
    env = {sf.OVERRIDE_ENV: "0"}
    assert sf.apply(environ=env)["status"] == "disabled"


@pytest.mark.parametrize("name,reason", [
    ("OPENAI_MODE", "not_ep_prefix"),
    ("PATH", "not_ep_prefix"),
    ("EP_API_KEY", "secret_like"),
    ("EVOLVING_PROFILE_LLM_APIKEY", "secret_like"),
    ("EP_GITHUB_TOKEN", "secret_like"),
    ("EP_CLIENT_SECRET", "secret_like"),
    ("EVOLVING_PROFILE_DB_PASSWORD", "secret_like"),
    ("EVOLVING_PROFILE_API_DATABASE_URL", "secret_like"),
    ("EVOLVING_PROFILE_LLM_BASE_URL", "secret_like"),
    ("EP_PG_DSN", "secret_like"),
    ("EVOLVING_PROFILE_SOURCE_API_URL", "address_or_path_like"),
    ("EVOLVING_PROFILE_CONTROLLER_PORT", "address_or_path_like"),
    ("EVOLVING_PROFILE_STATE_ROOT", "address_or_path_like"),
    ("EP_FORWARD_INTENTS_FILE", "address_or_path_like"),
    ("EP_SYNTHETIC_TYPE", "reserved"),
    ("EVOLVING_PROFILE_BANK_ID", "reserved"),
    ("ep_lower", "bad_name"),
])
def test_key_policy_refuses_secrets_addresses_and_foreign_keys(name, reason):
    assert sf.key_problem(name) == reason


@pytest.mark.parametrize("name", ["EP_FORWARD_INTENTS", "EP_PROACTIVE_MODE", "EVOLVING_PROFILE_MODEL_TIER_DELIVERY",
                                  "EVOLVING_PROFILE_HANDOFF_RECEIPT_BODY", "EP_STRIP_REMINDER_REQUIRES_DELIVERY",
                                  "EVOLVING_PROFILE_PROCESS_TERMS_CACHE", "EVOLVING_PROFILE_MCP_CONTEXT_INDEX_CACHE",
                                  "EVOLVING_PROFILE_HOST_FIT_DEGRADE", "EVOLVING_PROFILE_MCP_CLIENTINFO_HOST"])
def test_known_feature_switches_are_accepted(name):
    assert sf.key_problem(name) is None


def test_bad_lines_are_skipped_and_counted(tmp_path):
    text = "\n".join([
        "# comment", "", "   ",
        "export EP_A=1",
        "EP_B = 'two words'",
        'EP_C="x" # trailing',
        "EP_D=on # trailing comment",
        "no equals here",
        "EP_E=\"unclosed",
        "HOME_DIR=1",
        "EP_API_KEY=sk-abc",
        "EP_URLISH=https://example.invalid/x",
        "EP_PATHISH=/tmp/x",
        "EP_A=2",
    ])
    report = sf.read_switch_file(_write(tmp_path / "s.env", text))
    assert report["values"] == {"EP_A": "2", "EP_B": "two words", "EP_C": "x", "EP_D": "on"}
    reasons = {(s["key"], s["reason"]) for s in report["skipped"]}
    assert (None, "no_equals") in reasons
    assert (None, "unclosed_quote") in reasons
    assert ("HOME_DIR", "not_ep_prefix") in reasons
    assert ("EP_API_KEY", "secret_like") in reasons
    assert ("EP_URLISH", "url_like") in reasons
    assert ("EP_PATHISH", "path_like") in reasons
    assert report["ignored_non_ep"] == 1
    assert "sk-abc" not in json.dumps(report["skipped"])


def test_missing_unreadable_and_binary_files_never_raise(tmp_path):
    env = {}
    assert sf.apply(str(tmp_path / "absent.env"), environ=env)["status"] == "missing"
    assert env == {}
    folder = tmp_path / "a-directory.env"
    folder.mkdir()
    assert sf.apply(str(folder), environ=env)["status"] == "unreadable"
    binary = tmp_path / "bin.env"
    binary.write_bytes(b"\xff\xfe\x00EP_X=1\n")
    assert sf.apply(str(binary), environ=env)["status"] == "read"


def test_overlay_returns_a_copy_and_describe_marks_overrides(tmp_path):
    path = _write(tmp_path / "s.env", "EP_A=1\nEP_B=2\n")
    base = {"EP_B": "9"}
    merged = sf.overlay(base, str(path))
    assert base == {"EP_B": "9"} and merged == {"EP_B": "9", "EP_A": "1"}
    keys = {k["key"]: k for k in sf.describe(str(path), environ={"EP_B": "9"})["keys"]}
    assert keys["EP_B"]["overridden_by_env"] and not keys["EP_A"]["in_env"]


def test_set_unset_roundtrip_keeps_comments_and_rotates_backups(tmp_path):
    path = str(tmp_path / "config" / "switches.env")
    first = sf.set_value(path, "EP_FORWARD_INTENTS", "1")
    assert first["backup"] is None and first["previous"] is None
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("# keep me\n")
    second = sf.set_value(path, "EP_FORWARD_INTENTS", "0")
    assert second["previous"] == "1" and os.path.exists(second["backup"])
    sf.set_value(path, "EP_PROACTIVE_MODE", "shadow")
    text = Path(path).read_text(encoding="utf-8")
    assert "# keep me" in text and text.count("EP_FORWARD_INTENTS=") == 1
    assert sf.read_switch_file(path)["values"] == {"EP_FORWARD_INTENTS": "0", "EP_PROACTIVE_MODE": "shadow"}
    gone = sf.unset_value(path, "EP_FORWARD_INTENTS")
    assert gone["removed"] and gone["previous"] == "0"
    assert sf.read_switch_file(path)["values"] == {"EP_PROACTIVE_MODE": "shadow"}
    assert sf.unset_value(path, "EP_NOT_THERE")["removed"] is False
    for i in range(15):
        sf.set_value(path, "EP_COUNTER", str(i))
    backups = [n for n in os.listdir(tmp_path / "config") if n.startswith("switches.env.bak-")]
    assert len(backups) == sf.BACKUP_KEEP
    assert not [n for n in os.listdir(tmp_path / "config") if ".tmp-" in n]
    with pytest.raises(ValueError):
        sf.set_value(path, "EP_API_KEY", "x")
    with pytest.raises(ValueError):
        sf.set_value(path, "EP_PROACTIVE_MODE", "https://example.invalid")


def _cli():
    spec = importlib.util.spec_from_file_location("ep_cli_switch", HERE / "ep-cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(cli, argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv)
    return code, out.getvalue()


def test_ep_switch_cli_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / "config" / "switches.env"
    monkeypatch.setenv(sf.OVERRIDE_ENV, str(path))
    monkeypatch.delenv("EP_PROACTIVE_MODE", raising=False)
    cli = _cli()
    assert _run(cli, ["switch", "set", "EP_PROACTIVE_MODE", "shadow"])[0] == 0
    code, text = _run(cli, ["switch", "get", "EP_PROACTIVE_MODE"])
    assert code == 0 and text.strip() == "shadow"
    code, text = _run(cli, ["switch", "set", "EP_GITHUB_TOKEN", "abc"])
    assert code == 2 and "拒绝" in text
    monkeypatch.setenv("EP_PROACTIVE_MODE", "off")
    code, text = _run(cli, ["switch", "list"])
    assert code == 0 and "EP_PROACTIVE_MODE=shadow" in text and "被进程环境覆盖" in text
    code, text = _run(cli, ["switch", "list", "--json"])
    keys = json.loads(text)["keys"]
    assert keys[0]["key"] == "EP_PROACTIVE_MODE" and keys[0]["overridden_by_env"] is True
    assert _run(cli, ["switch", "unset", "EP_PROACTIVE_MODE"])[0] == 0
    assert _run(cli, ["switch", "get", "EP_PROACTIVE_MODE"])[0] == 1
    assert len(list(path.parent.glob("switches.env.bak-*"))) == 1  # set on a new file needs none; unset backs up


def test_hook_entry_picks_up_file_in_a_fresh_process(tmp_path):
    """A hook-style entry (fresh interpreter) sees file values only where the environment has none."""
    path = _write(tmp_path / "config" / "switches.env", "EP_FORWARD_INTENTS=1\nEP_PROACTIVE_MODE=shadow\n")
    code = ("import os,sys; sys.path.insert(0, sys.argv[1]); from lib.ep_switch_file import apply_once; apply_once();"
            "print(os.environ.get('EP_FORWARD_INTENTS'), os.environ.get('EP_PROACTIVE_MODE'))")
    env = {k: v for k, v in os.environ.items() if k not in ("EP_FORWARD_INTENTS", sf.OVERRIDE_ENV)}
    env.update(EVOLVING_PROFILE_STATE_ROOT=str(tmp_path), EP_PROACTIVE_MODE="off")
    out = subprocess.run([sys.executable, "-c", code, str(HERE)], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["1", "off"]


def test_every_hook_and_mcp_entry_loads_the_switch_file_first():
    for name in ("recall.py", "retain.py", "session_start.py", "pre_compact.py", "pre_tool_use.py", "post_tool_use.py",
                 "evolving_profile_controller_mcp.py"):
        text = (HERE / name).read_text(encoding="utf-8")
        at = text.find("from lib.ep_switch_file import apply_once")
        assert at > 0, name
        # before any other lib import, so switches read at import time see the file values
        assert text.find("from lib") == at, name
        assert text.rfind('if __name__ == "__main__"', 0, at) > 0, name


def test_load_is_fast(tmp_path):
    path = _write(tmp_path / "s.env", "\n".join(f"EP_FLAG_{i}=1" for i in range(40)) + "\n")
    started = time.perf_counter()
    for _ in range(200):
        sf.apply(str(path), environ={})
    per_call_ms = (time.perf_counter() - started) * 1000 / 200
    assert per_call_ms < 5


def test_shipped_example_is_all_commented_and_every_switch_is_accepted():
    text = (HERE.parent / "config" / "switches.env.example").read_text(encoding="utf-8")
    assert sf.parse_text(text)["values"] == {}  # nothing on by default
    active = "\n".join(line[2:] for line in text.splitlines() if line.startswith("# ") and "=" in line and line[2:3].isupper()
                       and line[2:].split("=", 1)[0].isidentifier())
    report = sf.parse_text(active)
    assert report["skipped"] == [] and len(report["values"]) >= 15
