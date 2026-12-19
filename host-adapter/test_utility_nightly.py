"""K1 夜间调度：上海时间窗（与洛杉矶本地时间错位）、一晚一次、异家族裁判、护栏暂停、探活失败、上限与状态投影。

全部用假模型、假护栏、临时状态目录；不发任何真实模型请求。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
for _p in (str(HERE), str(HERE / "lib")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import utility_config as C  # noqa: E402
from lib import utility_endpoints as E  # noqa: E402
from lib import utility_nightly as N  # noqa: E402
from lib.utility_model import BudgetPaused  # noqa: E402
from test_utility_select import mk_turn  # noqa: E402

UTC = dt.timezone.utc
# 2026-12-18 16:30Z = 上海 12-19 00:30（窗口内）= 洛杉矶 12-18 08:30（白天）
IN_WINDOW = dt.datetime(2026, 12, 18, 16, 30, tzinfo=UTC)
SECRET = "sk-test-not-a-real-key-0000"
EXEC_URL = "https://exec.invalid/v1"
JUDGE_URL = "https://judge.invalid/v1"


def settings(root: Path, providers: list[tuple[str, str, str]]):
    """providers: [(name, base_url, model)]，第一项为主供应商。"""
    rows = [{"name": n, "base_url": u, "model": m, "api_key": SECRET} for n, u, m in providers]
    path = root / "config" / "runtime-settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": {"primary": rows[0], "fallbacks": rows[1:]}}), encoding="utf-8")


def cfg_for(root: Path) -> dict:
    return C.load_config(overrides={"paths": {"credits_db": str(root / "eval/utility/credits.sqlite"),
                                              "replay_dir": str(root / "eval/utility/replay")}})


def inputs(n=40, lever=6):
    turns = {f"c{i:03d}": mk_turn(i) for i in range(n)}
    by = {f"c{i:03d}": [{"type": "correction", "confidence": 0.9, "category": "dialog"}] for i in range(lever)}
    return lambda cfg, root: (turns, by, set())


class FakeExec:
    def __init__(self, model, tokens=100):
        self.model, self.tokens, self.calls = model, tokens, 0

    def complete(self, prompt):
        self.calls += 1
        if "【回答 A】" in prompt:  # 裁判
            a = prompt.split("【回答 A】")[1].split("【回答 B】")[0]
            b = prompt.split("【回答 B】")[1].split("请只输出")[0]
            score = lambda t: 8 if "GOOD" in t else 4  # noqa: E731
            return {"text": json.dumps({"reason": "按有用程度", "score_a": score(a), "score_b": score(b)}), "tokens": self.tokens}
        return {"text": "GOOD" if "虚构记忆" in prompt.split("用户的提问")[0] else "PLAIN", "tokens": self.tokens}


class Harness:
    def __init__(self, root: Path, tokens: int = 100):
        self.root, self.tokens = root, tokens
        self.made: dict = {}
        self.probes: list = []
        self.budget_calls = 0

    def make(self, spec, caller):
        ex = FakeExec(spec["model"], tokens=self.tokens)
        self.made[caller] = ex
        return ex

    def probe(self, spec, caller):
        self.probes.append((caller, spec["model"]))
        return {"tokens": 5}

    def budget(self):
        self.budget_calls += 1

    def tick(self, now=IN_WINDOW, environ=None, **kw):
        args = dict(root=self.root, cfg=cfg_for(self.root), now_utc=now, environ=environ or {},
                    budget_check=self.budget, probe=self.probe, make_executor=self.make, load_inputs=inputs())
        args.update(kw)
        return N.tick(**args)


@pytest.fixture
def h(tmp_path):
    settings(tmp_path, [("main", EXEC_URL, "gpt-x-1"), ("alt", JUDGE_URL, "qwen-y-2")])
    return Harness(tmp_path)


# ---------------------------------------------------------------- 时间窗

@pytest.mark.parametrize("utc,inside,night", [
    (dt.datetime(2026, 12, 18, 16, 30, tzinfo=UTC), True, "2026-12-19"),   # 上海 00:30，洛杉矶 08:30
    (dt.datetime(2026, 12, 18, 8, 30, tzinfo=UTC), False, "2026-12-18"),   # 洛杉矶 00:30（本地深夜），上海 16:30
    (dt.datetime(2026, 12, 18, 16, 9, tzinfo=UTC), False, "2026-12-19"),   # 上海 00:09
    (dt.datetime(2026, 12, 18, 16, 10, tzinfo=UTC), True, "2026-12-19"),   # 上海 00:10 起
    (dt.datetime(2026, 12, 18, 20, 59, tzinfo=UTC), True, "2026-12-19"),   # 上海 04:59
    (dt.datetime(2026, 12, 18, 21, 0, tzinfo=UTC), False, "2026-12-19"),   # 上海 05:00 止（不含）
    (dt.datetime(2026, 7, 1, 17, 0, tzinfo=UTC), True, "2026-07-02"),      # 夏令时期间洛杉矶 10:00，上海 01:00
])
def test_window_uses_shanghai_not_local_time(utc, inside, night):
    ncfg = N.nightly_cfg(C.load_config())
    assert N.in_window(utc, ncfg) is inside
    assert N.night_key(utc, ncfg) == night


def test_naive_clock_is_rejected():
    with pytest.raises(ValueError):
        N.in_window(dt.datetime(2026, 12, 18, 16, 30), N.nightly_cfg(C.load_config()))


def test_outside_window_is_idle_and_writes_nothing(h):
    out = h.tick(now=dt.datetime(2026, 12, 18, 8, 30, tzinfo=UTC))
    assert out == {"status": "idle", "reason": "outside_window"}
    assert not N.state_dir(h.root).exists() and h.budget_calls == 0


def test_switch_off(h):
    out = h.tick(environ={"EP_UTILITY_NIGHTLY": "0"})
    assert out["status"] == "idle" and out["reason"] == "disabled"
    assert not N.state_dir(h.root).exists()


# ---------------------------------------------------------------- 一晚一次

def test_full_night_then_idle_until_next_night(h):
    out = h.tick()
    assert out["status"] == "ok", out
    assert out["night"] == "2026-12-19" and out["pairs_ingested"] > 0
    assert out["tokens"]["total"] == out["tokens"]["probe"] + out["tokens"]["run"] + out["tokens"]["judge"]
    assert len(h.probes) == 2 and h.made["utility_replay"].calls > 0 and h.made["utility_judge"].calls > 0
    # 同一晚再来（守护进程重启后也是读同一个状态文件）：不再跑
    h2 = Harness(h.root)
    again = h2.tick(now=IN_WINDOW + dt.timedelta(hours=2))
    assert again["status"] == "idle" and again["reason"] == "already_ran_tonight" and not h2.probes
    state = N.load_state(h.root)
    assert state["last_night"] == "2026-12-19" and state["last_run"]["status"] == "ok"
    assert state["last_run"]["executor"]["family"] == "openai" and state["last_run"]["judge"]["family"] == "qwen"
    assert len(N.read_runs(h.root)) == 1
    db = sqlite3.connect(h.root / "eval/utility/credits.sqlite")
    assert db.execute("select count(*) from pair_results where batch_id='nightly-2026-12-19'").fetchone()[0] == out["pairs_ingested"]
    # 第二晚照常跑
    nxt = Harness(h.root).tick(now=IN_WINDOW + dt.timedelta(days=1))
    assert nxt["status"] in ("ok", "skipped") and nxt["night"] == "2026-12-20"


def test_claimed_night_is_not_rerun_after_kill(h):
    # 模拟子进程在调模型途中被杀：状态停在 running
    N.save_state({"night": "2026-12-19", "status": "running", "started_at": IN_WINDOW.isoformat()}, h.root)
    out = h.tick(now=IN_WINDOW + dt.timedelta(minutes=30))
    assert out["status"] == "idle" and out["reason"] == "already_ran_tonight"
    assert not h.probes and h.budget_calls == 0


def test_no_secrets_in_state_files(h):
    h.tick()
    for name in ("state.json", "runs.jsonl"):
        text = (N.state_dir(h.root) / name).read_text(encoding="utf-8")
        assert SECRET not in text and "exec.invalid" not in text and "judge.invalid" not in text


# ---------------------------------------------------------------- 跳过

def test_no_cross_family_judge_skips(tmp_path):
    settings(tmp_path, [("a", EXEC_URL, "qwen-a"), ("b", JUDGE_URL, "qwen-b")])
    h = Harness(tmp_path)
    out = h.tick()
    assert out["status"] == "skipped" and out["skip_reason"] == "no_cross_family_judge"
    assert not h.probes and not h.made and h.budget_calls == 0
    last = N.load_state(tmp_path)["last_run"]
    assert last["judge"] is None and last["detail"]["families_seen"] == ["qwen"]
    # 当晚已记，不再重试
    assert h.tick(now=IN_WINDOW + dt.timedelta(minutes=10))["reason"] == "already_ran_tonight"


def test_no_models_at_all_skips(tmp_path):
    out = Harness(tmp_path).tick()
    assert out["status"] == "skipped" and out["skip_reason"] == "no_executor"


def test_budget_paused_skips_without_probing(h):
    def paused():
        raise BudgetPaused("downgrade", "utility_nightly")
    out = h.tick(budget_check=paused)
    assert out["status"] == "skipped" and out["skip_reason"] == "budget_paused"
    assert not h.probes and not h.made
    assert N.load_state(h.root)["last_run"]["detail"]["tier"] == "downgrade"


def test_budget_paused_during_probe_skips(h):
    def probe(spec, caller):
        raise BudgetPaused("hard_cap", caller)
    out = h.tick(probe=probe)
    assert out["skip_reason"] == "budget_paused" and not h.made


@pytest.mark.parametrize("bad_role", ["executor", "judge"])
def test_probe_failure_skips_whole_night(h, bad_role):
    def probe(spec, caller):
        h.probes.append(caller)
        if caller.endswith(bad_role):
            raise urllib.error.HTTPError("https://x.invalid", 401, "Unauthorized", None, None)
        return {"tokens": 3}
    out = h.tick(probe=probe)
    assert out["status"] == "skipped" and out["skip_reason"] == "probe_failed"
    assert out["detail"] == {"role": bad_role, "error": "HTTPError:401"}
    assert not h.made  # 没开始重放
    assert not (h.root / "eval/utility/credits.sqlite").exists()


def test_no_eligible_turns(h):
    out = h.tick(load_inputs=lambda cfg, root: ({}, {}, set()))
    assert out["status"] == "skipped" and out["skip_reason"] == "no_eligible_turns" and not h.probes


# ---------------------------------------------------------------- 上限与端点

def test_limits_can_only_shrink():
    cfg = C.load_config()
    assert N.limits(cfg, {}) == {"max_turns": 12, "max_tokens": 400000}
    assert N.limits(cfg, {"EP_UTILITY_NIGHTLY_MAX_TURNS": "50", "EP_UTILITY_NIGHTLY_MAX_TOKENS": "900000"}) == {"max_turns": 12, "max_tokens": 400000}
    assert N.limits(cfg, {"EP_UTILITY_NIGHTLY_MAX_TURNS": "3", "EP_UTILITY_NIGHTLY_MAX_TOKENS": "1000"}) == {"max_turns": 3, "max_tokens": 1000}
    assert N.limits(C.load_config(overrides={"replay": {"nightly_max_turns": 40}}), {})["max_turns"] == 12


def test_env_turn_limit_applies(h):
    out = h.tick(environ={"EP_UTILITY_NIGHTLY_MAX_TURNS": "2"})
    assert N.load_state(h.root)["last_run"]["planned"]["turns"] <= 2 and out["status"] == "ok"


def test_token_cap_stops_partway(h):
    h.tokens = 5000
    out = h.tick(environ={"EP_UTILITY_NIGHTLY_MAX_TOKENS": "20000"})
    assert out["status"] == "partial"
    last = N.load_state(h.root)["last_run"]
    assert last["stopped_by"] == "token_cap"
    assert last["tokens"]["run"] <= 14000 + 5000  # 生成只用七成额度，越线后最多多出最后一次调用
    assert last["tokens"]["judge"] > 0  # 余下额度留给了裁判
    assert last["tokens"]["total"] <= 20000 + 5000


def test_cap_too_small_for_any_turn_skips(h):
    out = h.tick(environ={"EP_UTILITY_NIGHTLY_MAX_TOKENS": "400"})
    assert out["status"] == "skipped" and out["skip_reason"] == "no_eligible_turns" and not h.probes


def test_deadline_stops(h):
    ticks = iter([0.0] + [10_000.0] * 1000)
    out = h.tick(clock=lambda: next(ticks))
    assert out["status"] == "partial" and N.load_state(h.root)["last_run"]["stopped_by"] == "deadline"


def test_env_override_wins_and_same_family_judge_is_rejected(tmp_path):
    settings(tmp_path, [("main", EXEC_URL, "gpt-x-1"), ("alt", JUDGE_URL, "qwen-y-2")])
    cfg = C.load_config()
    env = {"EP_UTILITY_JUDGE_BASE_URL": "https://j.invalid/v1", "EP_UTILITY_JUDGE_API_KEY": "k", "EP_UTILITY_JUDGE_MODEL": "gemini-z"}
    r = E.resolve(cfg, tmp_path, env)
    assert r["judge"]["model"] == "gemini-z" and r["executor"]["model"] == "gpt-x-1"
    env["EP_UTILITY_JUDGE_MODEL"] = "gpt-other"  # 与执行同家族：不用，退回配置里的异家族
    r = E.resolve(cfg, tmp_path, env)
    assert r["judge"]["model"] == "qwen-y-2" and any(n.startswith("judge_env_same") for n in r["notes"])
    partial = {"EP_UTILITY_REPLAY_MODEL": "deepseek-v"}
    r = E.resolve(cfg, tmp_path, partial)
    assert r["executor"]["model"] == "gpt-x-1" and "replay_env_incomplete_ignored" in r["notes"]


def test_api_env_file_is_a_source(tmp_path):
    env = tmp_path / "profiles" / "evolving-profile-api.env"
    env.parent.mkdir(parents=True)
    env.write_text("EVOLVING_PROFILE_API_LLM_BASE_URL=https://a.invalid/v1\nEVOLVING_PROFILE_API_LLM_API_KEY=k\n"
                   "EVOLVING_PROFILE_API_LLM_MODEL=gpt-a\nEVOLVING_PROFILE_API_LLM_1_MODEL=glm-b\n", encoding="utf-8")
    r = E.resolve(C.load_config(), tmp_path, {})
    assert (r["executor"]["slot"], r["judge"]["slot"]) == ("api_env.primary", "api_env.llm_1")
    assert E.public(r["judge"]) == {"slot": "api_env.llm_1", "name": "api-env-1", "model": "glm-b", "family": "glm"}


def test_demotion_apply_stays_off():
    assert C.load_config()["demotion"]["apply_enabled"] is False


# ---------------------------------------------------------------- 状态投影与命令行

def test_progress_view_after_a_night(h):
    out = h.tick()
    view = N.progress_view(h.root, cfg_for(h.root), now_utc=IN_WINDOW + dt.timedelta(hours=1))
    assert view["last_night"]["night"] == "2026-12-19" and view["last_night"]["status"] == "ok"
    assert view["last_night"]["tokens"]["total"] == out["tokens"]["total"]
    prog = view["progress"]
    assert prog["pairs_total"] == out["pairs_ingested"] and prog["target_pairs"] == 200
    assert prog["pairs_remaining"] == 200 - out["pairs_ingested"]
    assert prog["eta_date"] is not None and prog["eta_nights"] >= 1


def test_progress_view_marks_stale_running_as_interrupted(tmp_path):
    N.save_state({"night": "2026-12-19", "status": "running", "started_at": IN_WINDOW.isoformat()}, tmp_path)
    view = N.progress_view(tmp_path, C.load_config(), pairs_total=0, now_utc=IN_WINDOW + dt.timedelta(hours=5))
    assert view["last_night"]["status"] == "interrupted"


def test_progress_view_without_files(tmp_path):
    view = N.progress_view(tmp_path, cfg_for(tmp_path))
    assert view["last_night"] is None and view["progress"]["pairs_total"] == 0 and view["progress"]["eta_date"] is None


def test_cli_status_is_read_only(tmp_path):
    proc = subprocess.run([sys.executable, str(HERE / "utility-nightly.py"), "--status", "--state-root", str(tmp_path)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0 and json.loads(proc.stdout.strip().splitlines()[-1]) == {}
    assert not any(tmp_path.iterdir())
