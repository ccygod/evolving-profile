"""The gate that keeps recurring kinds of defect from growing back, and its place in the deployment."""
import importlib.util
import json
import subprocess
from pathlib import Path

HERE = Path(__file__).parent


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ratchet = load("arch_ratchet", "arch-ratchet.py")
F = "host-adapter/lib/x.py"


def places(code, kind, registry=None):
    return ratchet.scan({F: code, ratchet.REGISTRY: json.dumps(registry or {"mechanisms": []})})[kind]


def test_only_failures_that_leave_no_trace_count():
    silent = "try:\n    f()\nexcept Exception:\n    x = None\n"
    assert places(silent, "silent_except") == [f"{F}:3"]
    assert places(silent.replace("Exception", "(ValueError, Exception)"), "silent_except")
    for handled in ("log(1)", "raise", "x = e"):
        assert places(f"try:\n    f()\nexcept Exception as e:\n    {handled}\n", "silent_except") == []
    assert places(silent.replace("Exception", "FileNotFoundError"), "silent_except") == []
    assert places(silent.replace("except Exception:", "except Exception:  # ratchet: probing, absence is the answer"), "silent_except") == []


def test_switches_model_calls_and_state_files():
    registry = {"mechanisms": [{"id": "a", "switch": {"type": "env", "key": "EP_KNOWN"}}, {"id": "b", "switch": {"type": "env", "key": "EP_GONE"}},
                               {"id": "c", "switch": {"type": "config", "key": "lane.enabled"}}]}
    code = 'import os\nos.environ.get("EP_KNOWN")\nos.environ.get("EP_NEW")\n'
    assert places(code, "unregistered_env", registry) == ["EP_NEW"]
    assert places(code, "dead_switch", registry) == ["b (EP_GONE)", "c (lane.enabled)"]
    assert places('URL = base + "/chat/completions"\n', "unguarded_model") == [f"{F}:1"]
    assert places('URL = base + "/chat/completions"\nguarded_urlopen(URL)\n', "unguarded_model") == []
    assert places("path.write_text(json.dumps(x))\n", "state_overwrite") == [f"{F}:1"]
    assert places("tmp.write_text(json.dumps(x))\n", "state_overwrite") == []


def test_a_second_reading_of_time_phrases_is_refused():
    assert places('X = re.compile(r"昨天|上周|本月")\n', "time_phrases") == [f"{F}:1"]
    assert places('X = re.compile(r"(\\d{1,2})月(\\d{1,2})日")\n', "time_phrases") == [f"{F}:1"]
    table = 'def day(w, now):\n    return now + timedelta(days={"昨天": -1, "今天": 0, "明天": 1}[w])\n'
    assert places(table, "time_phrases") == [f"{F}:1"]
    for harmless in ('HELP = "按时间区间（如昨天、上周、本月）先查这里"\n', 'X = re.compile(r"最近|近期|回顾")\n',
                     'def label():\n    return "昨天"\n', 'X = r"昨天|上周|本月"  # ratchet: only chooses a layout\n'):
        assert places(harmless, "time_phrases") == [], harmless
    owner = {ratchet.TIME_OWNERS[0]: 'X = r"昨天|上周|本月"\n', ratchet.REGISTRY: '{"mechanisms": []}'}
    assert ratchet.scan(owner)["time_phrases"] == []


def test_counts_are_per_file_and_may_only_fall():
    found = {kind: [] for kind in ratchet.KINDS}
    found["silent_except"] = ["a.py:1", "a.py:9", "b.py:3"]
    assert ratchet.compare(found, {"silent_except": {"a.py": 2, "b.py": 4}}) == []
    grew = ratchet.compare(found, {"silent_except": {"a.py": 1, "b.py": 9}})
    assert len(grew) == 1 and "a.py has 2, allowed 1" in grew[0]


def test_deploy_refuses_a_commit_that_adds_one(tmp_path, monkeypatch, capsys):
    deploy = load("deploy_runtime_gate", "deploy-runtime.py")
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                    check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    for d in ("scripts", "config", "guidance"):
        (tmp_path / d).mkdir()
    (tmp_path / "scripts/arch-ratchet.py").write_text((HERE / "arch-ratchet.py").read_text())
    (tmp_path / ratchet.BASELINE).write_text(json.dumps({"counts": {}}))
    (tmp_path / "guidance/a.py").write_text("x = 1\n")
    git("add", "."); git("commit", "-qm", "one")
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    assert deploy.ratchet(git("rev-parse", "HEAD")) == []
    (tmp_path / "guidance/a.py").write_text("try:\n    x = 1\nexcept Exception:\n    pass\n")
    git("add", "."); git("commit", "-qm", "two")
    assert "guidance/a.py has 1, allowed 0" in deploy.ratchet(git("rev-parse", "HEAD"))[0]


def test_this_repository_passes():
    grew, _ = ratchet.check(None)
    assert grew == [], "\n".join(grew)
