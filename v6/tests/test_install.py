"""The installer and what it leaves behind. The whole thing on clean computers: .github/workflows/install.yml."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest

from v6 import host_connect, services

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))  # for the programs a test starts: the real settings are not to be touched
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return tmp_path


@pytest.fixture
def installer(home):
    spec = importlib.util.spec_from_file_location("ep_install", ROOT / "scripts" / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def setup(**over):
    return {"bank_id": "personal-memory", "database_password": "pw", "ports": dict(services.DEFAULT_PORTS), **over}


def test_a_taken_port_moves_and_every_address_follows(installer, monkeypatch):
    monkeypatch.setattr(installer, "port_free", lambda port: port not in (9999, 12088))
    ports = installer.choose_ports({})
    assert ports["console"] == 10009 and ports["api"] == 12108 and ports["status"] == 12098
    assert len(set(ports.values())) == len(ports)
    assert installer.choose_ports({"console": 9500})["console"] == 9500  # an update stays where it was
    environment = services.local_env(Path("/ep"), setup(ports=ports))
    assert environment["EVOLVING_PROFILE_SOURCE_API_URL"] == environment["EVOLVING_PROFILE_API_URL"] == "http://127.0.0.1:12108"


def test_settings_agree_on_one_bank_and_one_address_and_keep_what_was_set(installer):
    root = installer.ROOT
    installer.write_json(root / "codex.json", {"bankId": "old", "evolvingProfileApiUrl": "http://127.0.0.1:8888", "autoRetain": False})
    installer.write_settings(setup(), {"EVOLVING_PROFILE_API_LLM_PROVIDER": "none"})
    read = lambda *names: json.loads(root.joinpath(*names).read_text())  # noqa: E731
    hooks = read("codex.json")
    assert {hooks["bankId"], read("guidance-v1", "guidance-v1.json")["bank_id"], read("memory-access-policy-v3.json")["sharedBank"],
            read("state", "local-env.json")["EVOLVING_PROFILE_BANK_ID"]} == {"personal-memory"}
    assert hooks["evolvingProfileApiUrl"] == "http://127.0.0.1:12079" and hooks["autoRetain"] is False
    profile = services.read_env(root / "profiles" / "evolving-profile-api.env")
    assert profile["EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_QUERY_PREFIX"] == "query: "  # the space matters to the model
    # A second run keeps a model that was entered in the console meanwhile.
    installer.write(root / "profiles" / "evolving-profile-api.env", "EVOLVING_PROFILE_API_LLM_PROVIDER=openai\nEVOLVING_PROFILE_API_LLM_API_KEY=k\n")
    installer.write_settings(setup(), {})
    assert services.read_env(root / "profiles" / "evolving-profile-api.env")["EVOLVING_PROFILE_API_LLM_API_KEY"] == "k"


def test_the_maintainers_own_installation_is_never_touched(installer):
    installer.write_json(installer.ROOT / "state" / "runtime-deploy.json", {})
    for command in (installer.check_computer, installer.uninstall):
        with pytest.raises(installer.Stop):
            command()


def test_an_own_database_is_used_and_not_started(tmp_path):
    own = setup(database_url="postgresql://me:p%40ss@db.local:6543/memories")
    values = services.database_env(own)
    assert (values["PGHOST"], values["PGPORT"], values["PGPASSWORD"], values["PGDATABASE"]) == ("db.local", "6543", "p@ss", "memories")
    services.start_database(tmp_path, own)  # would need pg0 otherwise


def test_the_model_router_runs_only_with_a_model(tmp_path):
    names = lambda: [part.name for part in services.build_services(tmp_path, setup())]  # noqa: E731
    assert "model-router" not in names()
    (tmp_path / "profiles").mkdir()
    (tmp_path / "profiles" / "evolving-profile-api.env").write_text("EVOLVING_PROFILE_API_LLM_API_KEY=k\n")
    assert "model-router" in names()


def test_a_model_chosen_later_does_not_get_the_downloaded_files(tmp_path):
    (tmp_path / "profiles").mkdir()
    (tmp_path / "config").mkdir()
    prefix = "EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_"
    (tmp_path / "profiles" / "evolving-profile-api.env").write_text(
        f"{prefix}MODEL_ID={services.EMBEDDING_MODEL}\n{prefix}MODEL_PATH={services.embedding_folder(tmp_path)}/onnx/model.onnx\n")
    assert prefix + "MODEL_PATH" in services.shared_env(tmp_path, setup())
    (tmp_path / "config" / "retrieval-models.env").write_text(f"{prefix}MODEL_ID=other/model\n")
    assert prefix + "MODEL_PATH" not in services.shared_env(tmp_path, setup())


def test_connecting_and_disconnecting_leaves_other_settings_as_they_were(home):
    codex, claude = home / ".codex", home / ".claude"
    codex.mkdir()
    claude.mkdir()
    toml = '# mine\nmodel = "x"\n\n[mcp_servers.other]\ncommand = "o"\n\n[features]\na = true\n'
    (codex / "config.toml").write_text(toml)
    mine = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
    (codex / "hooks.json").write_text(json.dumps(mine))
    (home / ".claude.json").write_text(json.dumps({"projects": {"p": 1}, "mcpServers": {"other": {"command": "o"}}}))
    (claude / "settings.json").write_text('{"theme": "dark"}')
    root = home / ".evolving-profile"
    root.mkdir()
    (root / "claude-code").symlink_to(ROOT / "claude-code")
    for _ in range(2):  # twice changes nothing more
        assert all(row["ok"] for row in host_connect.apply(root, ["claude", "codex"]).values())
    config = tomllib.loads((codex / "config.toml").read_text())
    assert config["features"] == {"a": True} and config["mcp_servers"]["evolving_profile_controller"]["env"]["EVOLVING_PROFILE_HOST_ID"] == "codex"
    hooks = json.loads((codex / "hooks.json").read_text())["hooks"]
    assert set(hooks) == set(host_connect.CODEX_HOOKS) and len(hooks["Stop"]) == 2
    assert "recall" in (claude / "settings.json").read_text()
    assert all(row["ok"] for row in host_connect.apply(root, ["claude", "codex"], on=False).values())
    assert tomllib.loads((codex / "config.toml").read_text()) == tomllib.loads(toml) and "# mine" in (codex / "config.toml").read_text()
    assert json.loads((codex / "hooks.json").read_text()) == mine
    assert json.loads((home / ".claude.json").read_text())["mcpServers"] == {"other": {"command": "o"}}
    assert "hook_bridge" not in (claude / "settings.json").read_text()


def test_every_process_of_the_installed_python_learns_the_addresses(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "local-env.json").write_text(json.dumps({"EVOLVING_PROFILE_CONTROLLER_URL": "http://127.0.0.1:1", "PGPORT": "2"}))
    code = ("import sys, os; sys.prefix = sys.argv[1]; import runpy; runpy.run_path(sys.argv[2]);"
            "print(os.environ['EVOLVING_PROFILE_CONTROLLER_URL'], os.environ['PGPORT'])")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("EVOLVING_", "PG"))}
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path / "runtime" / "python-3.11"), str(ROOT / "v6" / "ep_local_settings.py")],
                          env={**env, "PGPORT": "3"}, capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["http://127.0.0.1:1", "3"]


def test_no_part_still_uses_the_retired_ports():
    """8888 / 8879 / 9998 were in the instructions while the code used others: nobody's setup matched."""
    wrong = []
    for folder in ("host-adapter", "controller", "guidance", "v6", "status", "console/src", "docs", "."):
        paths = (ROOT / folder).glob("*") if folder in (".", "docs") else (ROOT / folder).rglob("*")
        for path in paths:
            if path.suffix not in (".py", ".ts", ".tsx", ".md") or "test" in path.name or "CHANGELOG" in path.name:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"(127\.0\.0\.1|localhost):(8888|8879|9998)\b", line):
                    wrong.append(f"{path.relative_to(ROOT)}:{number}")
    assert not wrong


def test_nothing_that_runs_needs_a_module_windows_does_not_have():
    """``import fcntl`` at the top of one file kept the API from ever starting on Windows."""
    import ast

    repo = Path(__file__).resolve().parents[2]
    # Jobs of the maintainer's launchd setup and tools run by hand; an installation starts none of them.
    macos_only = {f"scripts/{n}.py" for n in ("ep-restore-drill", "ep-retention", "ep-trace-lifecycle", "backup-second-disk", "verify-hierarchical-review")}
    found = []
    for top in ("api/evolving_profile_api", "v6", "host-adapter", "controller", "status", "guidance", "events", "claude-code", "scripts"):
        for path in (repo / top).rglob("*.py"):
            name = path.relative_to(repo).as_posix()
            if path.name.startswith("test_") or "/tests/" in name or name in macos_only or "site-packages" in name:
                continue
            for node in ast.parse(path.read_text(encoding="utf-8")).body:  # only what runs on import, outside try
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module] if isinstance(node, ast.ImportFrom) else []
                found += [f"{name}:{node.lineno} {n}" for n in names if n in {"fcntl", "resource", "pwd", "grp", "termios", "uvloop"}]
    assert not found, found


def test_the_guide_for_agents_quotes_messages_that_exist():
    """An agent looks a message up in the table: a reworded message would never be found."""
    import ast

    said = []
    for name in ("scripts/install.py", "v6/ep.py", "v6/services.py", "v6/host_connect.py", "scripts/ep-injection-probe.py"):
        for node in ast.walk(ast.parse((ROOT / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                said.append(node.value)
    said = "\n".join(said) + (ROOT / "scripts/install.sh").read_text(encoding="utf-8") + (ROOT / "scripts/install.ps1").read_text(encoding="utf-8")
    foreign = {"Operation not permitted", "Permission denied", "address already in use", "WinError 10048", "No space left on device",
               "ModuleNotFoundError", "ImportError", "password authentication failed", "connection refused"}  # system, Python, PostgreSQL
    for guide in ("AGENT-SETUP-中文.md", "AGENT-SETUP.md"):
        text = (ROOT / "docs" / guide).read_text(encoding="utf-8")
        table = text[text.index("### 安装时" if "中文" in guide else "### While installing"):text.index("### 都通过了" if "中文" in guide else "### Everything passes")]
        quoted = [q for line in table.splitlines() if line.startswith("|") for q in re.findall(r"`([^`]+)`", line.split("|")[1])]
        assert len(quoted) > 25
        for quote in quoted:
            quote = quote.replace("ended with -9", " ended with ")
            assert quote in said or quote in foreign or quote in ("services.log",), f"{guide}: {quote}"


def test_untrusted_codex_hooks_are_named(home):
    from v6.host_capture_check import untrusted_hooks

    assert untrusted_hooks() == []
    codex = home / ".codex"
    codex.mkdir()
    (codex / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "py /x/host-adapter/retain.py"}]}]}}))
    (codex / "config.toml").write_text("")
    assert len(untrusted_hooks()) == 1
    (codex / "config.toml").write_text(f"[hooks.state.{json.dumps(str(codex / 'hooks.json') + ':stop:0:0')}]\ntrusted_hash = 'x'\n")
    assert untrusted_hooks() == []


def test_the_check_for_test_machines_refuses_to_run_elsewhere(home):
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify-install.py")], capture_output=True, env={**os.environ})
    assert done.returncode == 2 and not (home / ".codex").exists()


def test_another_programs_port_does_not_look_like_a_running_installation(tmp_path):
    """It did: the installer then said EP could not be stopped, in just the case it was asked to repair."""
    import socket

    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        (tmp_path / "state").mkdir()
        (tmp_path / "state" / "setup.json").write_text(json.dumps(setup(ports={**services.DEFAULT_PORTS, "api": other.getsockname()[1]})))
        assert services.request_stop(tmp_path, seconds=1)


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX process")
def test_what_a_killed_supervisor_left_is_ended_even_when_it_does_not_answer(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "setup.json").write_text(json.dumps(setup()))
    left = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", str(tmp_path)])
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (tmp_path / "state" / "services.pids.json").write_text(json.dumps({"controller": left.pid, "api": stranger.pid}))
        threading.Thread(target=left.wait, daemon=True).start()  # a real leftover has no parent that must collect it
        assert services.request_stop(tmp_path)
        assert left.poll() is not None and stranger.poll() is None
    finally:
        left.kill()
        stranger.kill()


def test_one_part_that_moves_does_not_push_another_off_its_port(installer, monkeypatch):
    before = {**services.DEFAULT_PORTS, "status": services.DEFAULT_PORTS["api"] + 10}
    monkeypatch.setattr(installer, "port_free", lambda port: port != before["api"])
    ports = installer.choose_ports(before)
    assert ports["status"] == before["status"] and ports["api"] not in before.values()
