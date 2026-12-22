"""C7 注入链路探针：逻辑全部用假对象（假子进程、假时钟、临时状态目录）证明，不碰真实状态目录和模型。"""
import datetime as dt
import hashlib
import importlib.util
import json
import subprocess
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ep_injection_probe", HERE / "ep-injection-probe.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

hw_spec = importlib.util.spec_from_file_location("ep_health_watch", HERE / "ep-health-watch.py")
hw = importlib.util.module_from_spec(hw_spec)
hw_spec.loader.exec_module(hw)

CHECK = "a" * 32


class FakeWorld:
    """一个可被"弄断"的钩子链路：每个开关对应一种真实会发生的静默失效。"""

    def __init__(self, root: Path):
        self.root = root
        self.calls = []
        self.break_ = set()
        self.now = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)

    # 钩子入口
    def hook(self, cmd, kw):
        event = json.loads(kw["input"])
        sid = event["session_id"]
        assert kw["env"]["EP_SYNTHETIC_TYPE"] == "hook_probe" and kw["env"]["HINDSIGHT_AUTO_RECALL"] == "0"
        assert event["prompt"] == probe.PROBE_PROMPT and "transcript_path" not in event
        if "hook_timeout" in self.break_:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        if "hook_rc" in self.break_:
            return subprocess.CompletedProcess(cmd, 1, "", "Traceback ...")
        if "hook_garbage" in self.break_:
            return subprocess.CompletedProcess(cmd, 0, "not json", "")
        if "hook_empty" in self.break_:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"hookSpecificOutput": {"additionalContext": ""}}), "")
        body = f'<evolving_profile_memory_use_instruction version="x"/>\n<evolving_profile_memory_route>{{"check_id": "{CHECK}"}}</evolving_profile_memory_route>'
        if "no_prefix" in self.break_:
            body = "plain text " + body
        if "no_check_id" in self.break_:
            body = body.replace(CHECK, "")
        out = json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": body}})
        self.write_artifacts(sid)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def write_artifacts(self, sid):
        p = probe.paths(probe.default_config(self.root))
        if "no_trace" not in self.break_:
            p["traces"].mkdir(parents=True, exist_ok=True)
            day = self.now.strftime("%Y-%m-%d")
            origin = "user_direct" if "trace_unmarked" in self.break_ else "test_probe"
            cid = "b" * 32 if "trace_other_check" in self.break_ else CHECK
            row = {"schema": "ep.turn_trace.v1", "kind": "injection", "session_id": sid, "check_id": cid, "prompt_origin": origin}
            with (p["traces"] / f"{day}.jsonl").open("a") as fh:
                fh.write(json.dumps({"kind": "injection", "session_id": "other"}) + "\n" + json.dumps(row) + "\n")
        if "no_registry" not in self.break_:
            p["registry"].parent.mkdir(parents=True, exist_ok=True)
            with p["registry"].open("a") as fh:
                fh.write(json.dumps({"session_id": sid, "synthetic_type": "hook_probe"}) + "\n")
        lane = "production" if "prod_lane" in self.break_ else "diagnostic"
        name = hashlib.sha256((sid + ":" + CHECK).encode()).hexdigest() + ".json"
        if "no_receipt" not in self.break_:
            (p["receipts"] / lane).mkdir(parents=True, exist_ok=True)
            (p["receipts"] / lane / name).write_text("{}")

    # MCP 适配器
    def mcp(self, cmd, kw):
        if "mcp_dead" in self.break_:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        if "mcp_badtools" in self.break_:
            tools = [{"name": "x"}]
        else:
            tools = [{"name": "user_recall", "inputSchema": {"type": "object"}}]
        lines = [{"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {}}},
                 {"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}}]
        if "mcp_call_error" in self.break_:
            lines.append({"jsonrpc": "2.0", "id": 3, "error": {"code": -32000, "message": "boom"}})
        else:
            lines.append({"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "{\"version\": 1}"}], "isError": False}})
        return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(x) for x in lines), "")

    def runner(self, cmd, **kw):
        self.calls.append(cmd)
        joined = " ".join(map(str, cmd))
        if "ep-health-watch" in joined:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "evolving_profile_controller_mcp" in joined:
            return self.mcp(cmd, kw)
        return self.hook(cmd, kw)


@pytest.fixture()
def world(tmp_path):
    root = tmp_path / "state"
    (root / "probe-workspace").mkdir(parents=True)
    return FakeWorld(root)


def cfg_for(world, **over):
    return probe.default_config(world.root, **{"retry": 0, "retrieval_interval_hours": 0, **over})


def run(world, **over):
    return probe.run_once(cfg_for(world, **over), runner=world.runner, now_fn=lambda: world.now, sleep=lambda s: None)


def test_healthy_chain_passes_every_step_and_writes_state(world):
    doc = run(world)
    assert doc["status"] == "ok" and doc["failed_steps"] == []
    assert set(doc["steps"]) == {"hook_run:claude", "contract:claude", "receipt:claude", "synthetic_mark:claude",
                                 "hook_run:codex", "contract:codex", "receipt:codex", "synthetic_mark:codex", "mcp_read"}
    saved = json.loads(probe.paths(cfg_for(world))["state"].read_text())
    assert saved["schema"] == "ep.injection-probe.v1" and saved["interval_seconds"] == 300
    assert probe.paths(cfg_for(world))["log"].read_text().count("\n") == 1


def test_hook_commands_point_at_each_hosts_real_entry(world):
    run(world)
    joined = [" ".join(map(str, c)) for c in world.calls]
    assert any("claude-code/hook_bridge_desktop.py recall" in j for j in joined)
    assert any("runtime/host-adapter/recall.py" in j for j in joined)
    assert any("evolving_profile_controller_mcp.py" in j for j in joined)


@pytest.mark.parametrize("flag,failed", [
    ("hook_timeout", "hook_run:claude"),
    ("hook_rc", "hook_run:claude"),
    ("hook_garbage", "hook_run:claude"),
    ("hook_empty", "hook_run:claude"),
    ("no_prefix", "contract:claude"),
    ("no_check_id", "contract:claude"),
    ("no_trace", "receipt:claude"),
    ("trace_unmarked", "receipt:claude"),
    ("trace_other_check", "receipt:claude"),
    ("no_registry", "synthetic_mark:claude"),
    ("no_receipt", "synthetic_mark:claude"),
    ("prod_lane", "synthetic_mark:claude"),
    ("mcp_dead", "mcp_read"),
    ("mcp_badtools", "mcp_read"),
    ("mcp_call_error", "mcp_read"),
])
def test_each_kind_of_silent_break_is_detected(world, flag, failed):
    world.break_.add(flag)
    doc = run(world)
    assert doc["status"] == "failed"
    assert failed in doc["failed_steps"]


def test_hook_failure_does_not_cascade_into_later_steps_of_that_host(world):
    world.break_.add("hook_rc")
    doc = run(world)
    assert "contract:claude" not in doc["steps"] and "receipt:claude" not in doc["steps"]
    assert "hook_run:claude" in doc["failed_steps"] and "hook_run:codex" in doc["failed_steps"]


def test_transient_failure_is_retried_before_it_counts(world):
    state = {"n": 0}
    real = world.runner

    def flaky(cmd, **kw):
        if "claude-code" in " ".join(map(str, cmd)) and state["n"] == 0:
            state["n"] += 1
            raise subprocess.TimeoutExpired(cmd, 1)
        return real(cmd, **kw)

    cfg = cfg_for(world, retry=1, retry_delay=0)
    doc = probe.run_once(cfg, runner=flaky, now_fn=lambda: world.now, sleep=lambda s: None)
    assert doc["status"] == "ok"


def test_health_watch_is_triggered_on_state_change_not_every_run(world):
    def health_calls():
        return [c for c in world.calls if "ep-health-watch" in " ".join(map(str, c))]

    assert run(world)["health_triggered"] is False          # 首次且正常：不必触发
    world.break_.add("hook_rc")
    assert run(world)["health_triggered"] is True            # 正常 -> 失败：立刻触发
    world.now += dt.timedelta(seconds=300)
    assert run(world)["health_triggered"] is False           # 失败持续、未到 retrigger：不重复触发
    world.now += dt.timedelta(seconds=1800)
    assert run(world)["health_triggered"] is True            # 持续失败满 retrigger_seconds：再收录一次
    world.break_.clear()
    world.now += dt.timedelta(seconds=300)
    doc = run(world)
    assert doc["status"] == "ok" and doc["health_triggered"] is True  # 失败 -> 恢复：触发，让告警解除
    assert len(health_calls()) == 3
    assert doc["consecutive_failures"] == 0


def test_consecutive_failures_and_first_failed_at_are_tracked(world):
    world.break_.add("mcp_dead")
    first = run(world)
    world.now += dt.timedelta(seconds=300)
    second = run(world)
    assert (first["consecutive_failures"], second["consecutive_failures"]) == (1, 2)
    assert second["first_failed_at"] == first["first_failed_at"]


def test_no_health_trigger_option(world):
    world.break_.add("hook_rc")
    doc = run(world, health_trigger=False)
    assert doc["health_triggered"] is False


def test_break_is_alarmed_within_ten_minutes_for_any_break_moment(world):
    """人为断链：在两次探测之间任意时刻弄断，健康巡检最迟 10 分钟内拿到失败并被触发。"""
    cfg0 = probe.default_config(world.root)
    interval, hook_budget, mcp_budget = cfg0['interval_seconds'], cfg0['timeout'], cfg0['mcp_timeout']
    for offset in (0, 1, 150, 299):
        w = FakeWorld(world.root)
        w.now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        assert probe.run_once(cfg_for(w), runner=w.runner, now_fn=lambda: w.now, sleep=lambda s: None)["status"] == "ok"
        break_at = w.now + dt.timedelta(seconds=offset)
        next_probe = w.now + dt.timedelta(seconds=interval)
        w.break_.add("hook_rc")
        w.now = next_probe
        # 最坏耗时：两个宿主钩子各超时 + MCP 超时 + 一次复测（retry=1 时再翻倍，故这里按 retry 的上限估）
        worst_run = 2 * hook_budget + mcp_budget
        retry_extra = worst_run + 5  # 复测一遍
        doc = probe.run_once(cfg_for(w), runner=w.runner, now_fn=lambda: w.now, sleep=lambda s: None)
        assert doc["status"] == "failed" and doc["health_triggered"] is True
        alarm_at = next_probe + dt.timedelta(seconds=worst_run + retry_extra + 90)  # 探测最坏耗时 + 复测 + 一次巡检
        assert (alarm_at - break_at).total_seconds() < 600


def test_default_worst_case_fits_in_ten_minutes_with_retry():
    cfg = probe.default_config(Path("/nonexistent"))
    one_pass = len(cfg["hosts"]) * cfg["timeout"] + cfg["mcp_timeout"]
    health_run = 90  # 一次健康巡检的保守耗时
    worst = cfg["interval_seconds"] + one_pass * (1 + cfg["retry"]) + cfg["retry"] * cfg["retry_delay"] + health_run
    assert worst < 600  # 周期 + 含复测的最坏探测耗时（全部钩子都挂住到超时）+ 一次巡检；实测一遍探测约 2 秒


def test_plan_lists_commands_without_running(world, capsys):
    cfg = cfg_for(world)
    text = "\n".join(probe.plan(cfg))
    assert "hook_bridge_desktop.py recall" in text and "EP_SYNTHETIC_TYPE=hook_probe" in text
    assert world.calls == []


def test_main_dry_run_and_bad_hosts(capsys):
    assert probe.main(["--dry-run"]) == 0
    assert "mcp" in capsys.readouterr().out
    assert probe.main(["--hosts", "nope"]) == 2


# ---------------------------------------------------------------- 接入现有健康巡检

def write_state(path: Path, **fields):
    doc = {"schema": "ep.injection-probe.v1", "generated_at": "2026-01-01T00:00:00+00:00", "interval_seconds": 300,
           "status": "ok", "failed_steps": [], "steps": {}, **fields}
    path.write_text(json.dumps(doc))


NOW = dt.datetime(2026, 1, 1, 0, 2, tzinfo=dt.timezone.utc)


def test_health_check_ok_missing_and_fresh(tmp_path):
    assert hw.check_injection_probe(tmp_path / "none.json", NOW)["status"] == "ok"
    f = tmp_path / "s.json"
    write_state(f)
    out = hw.check_injection_probe(f, NOW)
    assert out["status"] == "ok" and out["alerts"] == []


def test_health_check_failed_steps_become_critical_alerts_with_stable_ids(tmp_path):
    f = tmp_path / "s.json"
    write_state(f, status="failed", failed_steps=["hook_run:claude", "mcp_read"], consecutive_failures=2,
                first_failed_at="2026-01-01T00:00:00+00:00",
                steps={"hook_run:claude": {"ok": False, "detail": "退出码 1"}, "mcp_read": {"ok": False, "detail": "x"}})
    out = hw.check_injection_probe(f, NOW)
    assert out["status"] == "critical"
    ids = sorted(a["id"] for a in out["alerts"])
    assert ids == ["injection_probe:failed:hook_run:claude", "injection_probe:failed:mcp_read"]
    # 再次读到同样的状态，告警 id 不变 -> 巡检按指纹去重，不会反复弹通知
    again = hw.check_injection_probe(f, NOW + dt.timedelta(minutes=1))
    assert sorted(a["id"] for a in again["alerts"]) == ids


def test_health_check_flags_a_dead_probe(tmp_path):
    f = tmp_path / "s.json"
    write_state(f)
    out = hw.check_injection_probe(f, NOW + dt.timedelta(minutes=20))
    assert any(a["id"] == "injection_probe:stale" and a["level"] == "critical" for a in out["alerts"])


def test_health_check_period_parameter_controls_staleness(tmp_path):
    f = tmp_path / "s.json"
    write_state(f, interval_seconds=1800)        # 周期做成参数：半小时一次的探针 40 分钟内不算停摆
    assert hw.check_injection_probe(f, NOW + dt.timedelta(minutes=40))["status"] == "ok"
    assert hw.check_injection_probe(f, NOW + dt.timedelta(minutes=100))["status"] == "critical"


def test_probe_check_is_registered_in_the_health_run():
    text = (HERE / "ep-health-watch.py").read_text(encoding="utf-8")
    assert 'checks["injection_probe"] = run_check("injection_probe", check_injection_probe)' in text


# ---------------------------------------------------------------- 探针不进记忆库：各层识别合成标记的静态证据

def test_every_layer_reads_the_synthetic_mark():
    repo = HERE.parent
    needles = {
        "host-adapter/recall.py": ("declared_type", "memory_prompt_origin='test_probe'"),
        "host-adapter/lib/retention_policy.py": ("synthetic_session_exclusion",),
        "host-adapter/lib/context_incremental.py": ("synthetic_env_marked",),
        "host-adapter/lib/retention_queue.py": ("recorded_diagnostic_origin",),
        "host-adapter/lib/memory_recovery_processors.py": ("test_probe",),
        "controller/controller.py": ("test_probe",),
        "status/evolving_profile_status_server.py": ("test_probe",),
    }
    for rel, words in needles.items():
        text = (repo / rel).read_text(encoding="utf-8")
        for word in words:
            assert word in text, (rel, word)
    assert "hook_probe" in (repo / "host-adapter/lib/synthetic_traffic.py").read_text(encoding="utf-8")


def test_launchd_sample_is_sanitised_and_not_installed():
    text = (HERE / "com.evolving-profile.injection-probe.plist.example").read_text(encoding="utf-8")
    assert "EP_SYNTHETIC_TYPE" in text and "hook_probe" in text and "<integer>300</integer>" in text
    assert "/Users/" not in text


class RetrievalWorld(FakeWorld):
    """历史问题那一轮：可以检索成功、报告超时，或者悄悄走了有界路径。"""
    outcome = "ok"
    retrievals = 0

    def hook(self, cmd, kw):
        event = json.loads(kw["input"])
        if event["prompt"] != probe.RETRIEVAL_PROMPT:
            return super().hook(cmd, kw)
        self.retrievals += 1
        assert "HINDSIGHT_AUTO_RECALL" not in kw["env"] and kw["env"]["EP_SYNTHETIC_TYPE"] == "hook_probe"
        assert event["memory_full_prompt"]  # 不需要模型补全语境
        self.write_artifacts(event["session_id"])
        name = hashlib.sha256((event["session_id"] + ":" + CHECK).encode()).hexdigest() + ".json"
        action = "system_probe" if self.outcome == "bounded" else "focused_recall"
        (probe.paths(probe.default_config(self.root))["receipts"] / "diagnostic" / name).write_text(
            json.dumps({"memory_action": action, "candidate_count": 3}))
        body = f'<evolving_profile_memory_route check_id="{CHECK}">x</evolving_profile_memory_route>'
        if self.outcome == "timeout":
            body = '<ep_recall_status state="timeout">x</ep_recall_status>' + body
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"hookSpecificOutput": {"additionalContext": body}}), "")


def test_real_retrieval_runs_once_a_day_and_keeps_its_verdict_in_between(tmp_path):
    (tmp_path / "probe-workspace").mkdir()
    world = RetrievalWorld(tmp_path)
    daily = {"retrieval_interval_hours": 24}
    assert run(world, **daily)["steps"]["retrieval"]["ok"] is True
    world.now += dt.timedelta(minutes=5)
    assert run(world, **daily)["steps"]["retrieval"]["ok"] is True and world.retrievals == 1
    world.now += dt.timedelta(hours=24)
    world.outcome = "timeout"
    doc = run(world, **daily)
    assert doc["status"] == "failed" and doc["failed_steps"] == ["retrieval"] and world.retrievals == 2
    world.now += dt.timedelta(minutes=5)
    assert run(world, **daily)["failed_steps"] == ["retrieval"] and world.retrievals == 2
    world.now += dt.timedelta(hours=1)
    world.outcome = "bounded"
    assert "有界路径" in run(world, **daily)["steps"]["retrieval"]["detail"]
    world.now += dt.timedelta(hours=1)
    world.outcome = "ok"
    assert run(world, **daily)["status"] == "ok" and world.retrievals == 4
