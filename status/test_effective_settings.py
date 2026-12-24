"""What the pages say is in effect must be what the launchers load. All values are invented."""
import os

import ep7_projection as ep7
import process_freshness as pf

KEY = "EVOLVING_PROFILE_API_RECALL_DENSE_V3"


def _values(root, monkeypatch, tmp_path):
    monkeypatch.setenv("EP_STATUS_LAUNCHAGENTS_DIR", str(tmp_path / "agents"))
    (tmp_path / "agents").mkdir(exist_ok=True)
    return {layer["id"]: layer for layer in ep7._env_layers(root, {KEY})}


def test_the_model_settings_of_the_console_win_over_the_api_file(tmp_path, monkeypatch):
    root = tmp_path / "root"
    for name in ("bin", "config", "profiles"):
        (root / name).mkdir(parents=True)
    (root / "profiles/evolving-profile-api.env").write_text(f"{KEY}=true\n")
    (root / "config/local-models.env").write_text(f"{KEY}=false\n")
    layers = _values(root, monkeypatch, tmp_path)
    assert layers["local_models_env_file"]["values"][KEY] == "false" and layers["api_env_file"]["values"][KEY] == "true"
    order = ep7.LAYER_ORDER
    assert order.index("local_models_env_file") < order.index("retrieval_env_file") < order.index("api_env_file")


def test_an_optional_file_that_is_absent_is_an_empty_layer_not_an_unknown_one(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "bin").mkdir(parents=True)
    layers = _values(root, monkeypatch, tmp_path)
    assert layers["local_models_env_file"]["status"] == layers["retrieval_env_file"]["status"] == "read"
    assert layers["api_env_file"]["status"] == "unknown"


def test_a_file_sourced_behind_a_condition_is_seen(tmp_path):
    script = tmp_path / "api.zsh"
    script.write_text('A="/x/a.env"\nsource /x/main.env\n[[ -r "$A" ]] && source "$A"\n[ -r /x/b.env ] && . /x/b.env\nexec python -m m\n')
    assert pf.parse_launcher(script)["sources"] == ["/x/main.env", "/x/a.env", "/x/b.env"]


def test_the_controller_reads_the_owners_switch_file():
    source = open(os.path.join(os.path.dirname(__file__), "..", "controller", "controller.py"), encoding="utf-8").read()
    body = source.split("def main() -> int:", 1)[1]
    assert body.index("apply_once()") < body.index("MemoryQueryController(")
