"""关掉对比：裁决门槛、退役节奏、恶化撤回、一晚的流程。全部用替身，不联网、不碰真实状态。"""
import datetime as dt
import json
import random

import pytest

from lib import mechanism_ablation as A
from lib import mechanism_retire as MR
from lib import utility_config as C

ACFG = dict(A.DEFAULTS)
TODAY = dt.date(2026, 12, 21)


def rows(deltas, clusters=40, tier="strong", start="2026-12-01"):
    base = dt.datetime.fromisoformat(start + "T00:00:00+00:00")
    return [{"task_id": f"t{i:04d}", "check_id": f"c{i}", "session_id": f"s{i % clusters}", "delta": d, "result": A.COMPARED,
             "exec_tier": tier, "at": (base + dt.timedelta(minutes=i)).isoformat()} for i, d in enumerate(deltas)]


def noise(n, mean, sd=0.93, seed=7):
    rng = random.Random(seed)
    return [rng.gauss(mean, sd) for _ in range(n)]


def mech(mid, **kw):
    return {"id": mid, "class": "crutch", "kind": "model_workaround", "name": mid,
            "ablation": {"on": {f"EP_T_{mid}": "1"}, "off": {f"EP_T_{mid}": "0"}, "auto_retire": True}, **kw}


# ---- 裁决

def test_too_few_pairs_or_sessions_is_insufficient():
    assert A.judge_evidence(rows([0.0] * 39), ACFG)["verdict"] == "insufficient"
    few = A.judge_evidence(rows(noise(200, -1), clusters=10), ACFG)
    assert few["verdict"] == "insufficient" and few["look"] == 0


def test_clear_cases():
    assert A.judge_evidence(rows(noise(200, 1.0)), ACFG, family=3)["verdict"] == "effective"
    out = A.judge_evidence(rows(noise(400, -0.4)), ACFG, family=3)
    assert out["verdict"] == "retire" and out["upper"] < ACFG["margin"]


def test_only_strong_tier_pairs_count():
    out = A.judge_evidence(rows(noise(400, -1), tier="medium"), ACFG)
    assert out["pairs"] == 0 and out["verdict"] == "insufficient"


def test_verdict_does_not_move_between_looks():
    data = rows(noise(79, 0.1))
    assert A.judge_evidence(data[:40], ACFG).get("upper") == A.judge_evidence(data, ACFG).get("upper")


def test_false_retire_rate_is_below_alpha_at_the_margin():
    # 真实差距正好等于容忍上限时误退概率应 ≤ α；同会话相关的数据也要守住
    wrong = 0
    for seed in range(300):
        rng = random.Random(seed)
        shift = [rng.gauss(0, 0.4) for _ in range(30)]
        data = [ACFG["margin"] + shift[i % 30] + rng.gauss(0, 0.85) for i in range(320)]
        wrong += A.judge_evidence(rows(data, clusters=30), ACFG, family=1)["verdict"] == "retire"
    assert wrong / 300 <= 0.05


# ---- 退役节奏

def verdict(upper=0.1):
    return {"verdict": "retire", "upper": upper, "at_pairs": 160, "mean_at_look": 0.0, "margin": 0.25}


def test_one_at_a_time_then_watch_period(tmp_path):
    mechs = {m: mech(m) for m in ("a", "b")}
    vs = {"a": verdict(0.2), "b": verdict(0.1)}
    assert A.decide(mechs, vs, ACFG, auto=True, root=tmp_path, today=TODAY)["retired"] == ["b"]
    out = A.decide(mechs, vs, ACFG, auto=True, root=tmp_path, today=TODAY + dt.timedelta(days=5))
    assert out["retired"] == [] and "观察期" in out["held"]["a"]
    assert A.decide(mechs, vs, ACFG, auto=True, root=tmp_path, today=TODAY + dt.timedelta(days=15))["retired"] == ["a"]


def test_auto_off_and_protected_classes_only_suggest(tmp_path):
    mechs = {"a": mech("a"), "w": mech("w", **{"class": "fuse"}), "r": mech("r", kind="resource_limit")}
    vs = {k: verdict() for k in mechs}
    out = A.decide(mechs, vs, ACFG, auto=False, root=tmp_path, today=TODAY)
    assert out["retired"] == [] and sorted(out["suggested"]) == ["a", "r", "w"]
    assert A.decide(mechs, vs, ACFG, auto=True, root=tmp_path, today=TODAY)["retired"] == ["a"]


def test_cooldown_after_restore(tmp_path):
    MR.retire(mech("a"), reason="r", auto=True, root=tmp_path)
    MR.restore("a", reason="变差", by="auto_regression", root=tmp_path)
    back = dt.date.fromisoformat(MR.last_change("a", "restore", tmp_path)["at"][:10])
    for days, expect in ((10, []), (61, ["a"])):
        got = A.decide({"a": mech("a")}, {"a": verdict()}, ACFG, auto=True, root=tmp_path, today=back + dt.timedelta(days=days))
        assert got["retired"] == expect


# ---- 恶化撤回

def store_with(tmp_path, data, mid="a"):
    store = A.PairStore(tmp_path / "credits.sqlite")
    for r in data:
        store.conn.execute("INSERT INTO mechanism_pairs(task_id,mechanism,check_id,session_id,exec_tier,result,delta,at) VALUES(?,?,?,?,?,?,?,?)",
                           (r["task_id"], mid, r["check_id"], r["session_id"], r["exec_tier"], r["result"], r["delta"], r["at"]))
    store.conn.commit()
    return store


QUIET = {"before": {"turns": 0, "bad": 0}, "after": {"turns": 0, "bad": 0}}


@pytest.mark.parametrize("cells,restored", [
    (QUIET, False),
    ({"before": {"turns": 200, "bad": 10}, "after": {"turns": 100, "bad": 20}}, True),
    ({"before": {"turns": 200, "bad": 10}, "after": {"turns": 29, "bad": 20}}, False),   # 轮数不够
    ({"before": {"turns": 200, "bad": 20}, "after": {"turns": 100, "bad": 12}}, False),  # 差距太小
])
def test_online_regression_restores(tmp_path, cells, restored):
    MR.retire(mech("a"), reason="r", auto=True, root=tmp_path)
    got = A.check_regressions(store_with(tmp_path, []), ACFG, root=tmp_path, rates=lambda _d: cells)
    assert bool(got) is restored and ("a" in MR.load(tmp_path)) is not restored


def test_new_pairs_after_retirement_restore(tmp_path):
    MR.retire(mech("a"), reason="r", auto=True, root=tmp_path)
    store = store_with(tmp_path, rows(noise(30, 1.0), start="2099-01-01"))
    assert A.check_regressions(store, ACFG, root=tmp_path, rates=lambda _d: QUIET)[0]["id"] == "a"


def test_evidence_restarts_after_restore(tmp_path):
    store = store_with(tmp_path, rows(noise(400, -0.4)))
    now = dt.datetime(2026, 12, 21, tzinfo=dt.timezone.utc)
    assert A.evidence(store, {"a": mech("a")}, ACFG, now=now, root=tmp_path)["a"]["verdict"] == "retire"
    MR.retire(mech("a"), reason="r", auto=True, root=tmp_path)
    MR.restore("a", reason="变差", root=tmp_path)
    assert A.evidence(store, {"a": mech("a")}, ACFG, now=now, root=tmp_path)["a"]["pairs"] == 0


# ---- 一晚


@pytest.fixture
def night(tmp_path, monkeypatch):
    cfg = C.load_config(overrides={"paths": {"credits_db": str(tmp_path / "credits.sqlite"), "replay_dir": str(tmp_path / "replay")}})
    monkeypatch.setattr(A, "load_cases", lambda *_a, **_k: [{"check_id": f"c{i}", "session_id": f"s{i}", "host": "codex", "model": "x",
                                                             "memory_ids": []} for i in range(5)])
    monkeypatch.setattr(A, "fill_case", lambda case, *_a: {**case, "prompt": "问", "entry": {}, "items": []})
    monkeypatch.setattr(A, "render", lambda case, env: "同" if case["check_id"] in ("c0", "c1") else json.dumps(env))
    registry = {"mechanisms": [mech("a")]}
    # 上海时间 01:00，落在窗口里
    return dict(root=tmp_path, cfg=cfg, registry=registry, now_utc=dt.datetime(2026, 12, 20, 17, 0, tzinfo=dt.timezone.utc),
                fetch=lambda _m: None, rates=lambda _d: QUIET, environ={})


def test_tick_disabled_and_outside_window_write_nothing(night, tmp_path):
    assert A.tick(**{**night, "environ": {"EP_MECHANISM_ABLATION": "0"}})["reason"] == "disabled"
    late = {**night, "now_utc": dt.datetime(2026, 12, 21, 4, 0, tzinfo=dt.timezone.utc)}
    assert A.tick(**late)["reason"] == "outside_window"
    assert not A.state_dir(tmp_path).exists()


def test_tick_records_identical_free_and_runs_once_per_night(night, tmp_path):
    out = A.tick(**night, resolve_endpoints=lambda *_a: {"reason": "no_cross_family_judge"})
    assert out["measure"]["reason"] == "no_cross_family_judge" and out["measure"]["planned"] == 3
    store = A.PairStore(tmp_path / "credits.sqlite", readonly=True)
    assert sorted(r["check_id"] for r in store.rows("a")) == ["c0", "c1"]
    assert A.tick(**night)["reason"] == "already_ran_tonight"


def test_tick_failure_is_recorded_not_raised(night, monkeypatch, tmp_path):
    def boom(*_a, **_k):
        raise RuntimeError("坏了")
    monkeypatch.setattr(A, "_measure", boom)
    assert A.tick(**night)["status"] == "failed"
    assert A.load_state(tmp_path)["last_run"]["status"] == "failed"


def test_collect_prefers_new_sessions_and_auto_retirable(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "fill_case", lambda case, *_a: {**case, "prompt": "问", "entry": {}, "items": []})
    monkeypatch.setattr(A, "render", lambda case, env: json.dumps(env))
    advisory = mech("b"); advisory["ablation"]["auto_retire"] = False
    cases = [{"check_id": f"c{i}", "session_id": "s0" if i < 4 else f"s{i}"} for i in range(8)]
    out = A.collect({"a": mech("a"), "b": advisory}, cases, A.PairStore(tmp_path / "x.sqlite"), root=tmp_path, fetch=None,
                    max_pairs=6, max_scan=50)
    mine = [t for t in out["tasks"] if t["mechanism"] == "a"]
    assert len(mine) == 4 and len({t["session_id"] for t in mine}) >= 3


def test_switch_not_deployed_is_not_measured():
    m = mech("a"); m["ablation"]["requires"] = {"module": "lib.mechanism_retire", "attr": "没有这个函数"}
    assert A.measurable({"a": m}) == {}
    m["ablation"]["requires"]["attr"] = "apply"
    assert "a" in A.measurable({"a": m})


def test_report_statuses(tmp_path):
    fires = tmp_path / "fires"; fires.mkdir()

    def log(day, cells):
        (fires / f"{day}.jsonl").write_text(json.dumps({"schema": "ep.mechanism_fire.v2", "at": f"{day}T00:00:00+08:00", "host": "codex",
                                                        "tier": "strong", "fires": cells}) + "\n", encoding="utf-8")
    log(TODAY, {"a": [0, 40, 0], "b": [1, 2, 0]})
    cfg = C.load_config(overrides={"paths": {"credits_db": str(tmp_path / "none.sqlite")}})
    reg = {"mechanisms": [mech("a", fire_point={"wired": True}), mech("b", fire_point={"wired": True}), mech("c", fire_point={"wired": True}),
                          mech("d", fire_point={"wired": False, "why": "代码不在"}), mech("e", **{"class": "wall"})]}

    def look():
        return {r["id"]: r for r in A.report(root=tmp_path, registry=reg, cfg=cfg, fire_root=fires, today=TODAY)["rows"]}
    assert look()["c"]["status"] == "insufficient"  # 日志才一天，不能说从未触发
    for i in range(1, 7):
        log(TODAY - dt.timedelta(days=i), {"b": [0, 1, 0]})
    out = look()
    assert {k: v["status"] for k, v in out.items()} == {"a": "no_effect", "b": "insufficient", "c": "never_fired", "d": "not_wired"}
    assert out["b"]["changed_rate"] == round(1 / 9, 4) and out["a"]["tiers"] == {"strong": 40}
