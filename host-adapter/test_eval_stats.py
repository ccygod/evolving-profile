"""统计准入库（lib/eval_stats.py）：检验、区间、三态裁决，以及零效应下的误放行率。"""
import math

import pytest

from lib import eval_stats as s
from lib import knowledge_plane as kp


def test_wilson_matches_knowledge_side_and_edge_cases():
    assert s.wilson(0, 0) is None
    assert s.wilson(3, 3)[1] == 1.0 and s.wilson(0, 5)[0] == 0.0
    assert s.wilson(7, 10) == [0.397, 0.892]
    # 知识库侧改为调用同一实现，口径一致
    assert kp._wilson(7, 10) == s.wilson(7, 10)
    assert kp._wilson(0, 0) is None


def test_beta_cdf_and_quantile_are_consistent():
    assert math.isclose(s.beta_cdf(0.3, 2, 5), 0.579825, abs_tol=1e-5)
    assert math.isclose(s.beta_cdf(0.5, 3, 3), 0.5, abs_tol=1e-9)
    q = s.beta_quantile(0.9, 4, 7)
    assert math.isclose(s.beta_cdf(q, 4, 7), 0.9, abs_tol=1e-6)


def test_beta_shrink_pulls_small_samples_toward_prior():
    small = s.beta_shrink(3, 3)
    assert small["raw"] == 1.0 and small["posterior_mean"] == 0.8
    big = s.beta_shrink(300, 300)
    assert big["posterior_mean"] > small["posterior_mean"]
    lo, hi = small["interval"]
    assert 0 < lo < small["posterior_mean"] < hi <= 1
    with pytest.raises(ValueError):
        s.beta_shrink(1, 2, prior_mean=1.0)


def test_mcnemar_exact_values():
    t = s.mcnemar_exact(6, 0)
    assert t["p_improve"] == 1 / 64 and t["p_two_sided"] == 2 / 64
    t = s.mcnemar_exact(8, 1)
    assert math.isclose(t["p_improve"], 10 / 512)
    assert s.mcnemar_exact(0, 0)["p_two_sided"] == 1.0
    assert s.mcnemar_exact(2, 7)["p_worse"] < 0.1


def test_sequential_evalue_direction_and_growth():
    assert s.sequential_evalue(0, 0) == 1.0
    assert math.isclose(s.sequential_evalue(6, 0), 2 * (1 - 0.5 ** 7) / 7 * 64, rel_tol=1e-9)
    assert s.sequential_evalue(10, 0) > s.sequential_evalue(6, 0)
    assert s.sequential_evalue(0, 10, "worse") == pytest.approx(s.sequential_evalue(10, 0))
    assert s.sequential_evalue(3, 3) < 1


def test_verdict_three_states_default_table():
    assert s.verdict(6, 0)["decision"] == "pass"
    assert s.verdict(5, 0)["decision"] == "inconclusive"
    # c>0 默认从严：稳定性未知按稳定回归 → fail；确认不稳定才能放行
    assert s.verdict(8, 1)["decision"] == "fail"
    assert s.verdict(8, 1, stable_regressions=0)["decision"] == "pass"
    assert s.verdict(8, 1, stable_regressions=0, unknown_stability_is_stable=False)["decision"] == "pass"
    assert s.verdict(7, 1, stable_regressions=0)["decision"] == "inconclusive"
    assert s.verdict(12, 2, stable_regressions=0)["decision"] == "inconclusive"
    assert s.verdict(0, 6, stable_regressions=0)["decision"] == "fail"
    assert s.verdict(3, 3, stable_regressions=0)["decision"] == "inconclusive"
    v = s.verdict(1, 0, stable_regressions=0, pass_table=((0, 1),))
    assert v["decision"] == "pass"
    with pytest.raises(ValueError):
        s.verdict(1, 1, rule="bogus")


def test_verdict_evalue_rule():
    assert s.verdict(6, 0, rule="evalue")["decision"] == "inconclusive"  # e≈18 < 20
    assert s.verdict(8, 0, rule="evalue")["decision"] == "pass"
    assert s.verdict(30, 10, rule="evalue", stable_regressions=0)["decision"] == "pass"


def test_pair_outcomes_and_flip_rate():
    a = {"q1": True, "q2": False, "q3": True, "q4": None, "q5": False}
    b = {"q1": False, "q2": True, "q3": True, "q4": True, "q5": False, "q6": True}
    p = s.pair_outcomes(a, b)
    assert p["fixed"] == ["q2"] and p["broken"] == ["q1"] and p["paired"] == 4
    fr = s.flip_rate(a, b)
    assert fr["flips"] == 2 and fr["n"] == 4 and fr["rate"] == 0.5


def test_quantiles():
    assert s.quantiles([]) == {"p50": None, "p95": None}
    q = s.quantiles(range(1, 101))
    assert q == {"p50": 50, "p95": 95}


# ---------------------------------------------------------------- 误放行率（B8 验收）

def test_table_rule_exact_null_false_pass_below_alpha():
    exact = s.table_rule_null_pass_probability()
    assert exact["fixed_sample_max"] <= 0.05
    assert exact["repeated_looks"] <= 0.05  # 每来一题看一次也不超过 α


@pytest.mark.parametrize("rule", ["table", "evalue"])
@pytest.mark.parametrize("looks", ["every", "end"])
@pytest.mark.parametrize("discordant", [12, 80])
def test_simulated_null_false_pass_rate_within_alpha(rule, looks, discordant):
    # 最宽情形：改坏都当作不稳定，不靠稳定回归否决，只看检验本身
    r = s.simulate_null_pass_rate(trials=3000, discordant=discordant, looks=looks, rule=rule, seed=11)
    assert r["rate"] <= 0.05, r
    # 区间上沿也不应明显越过 α（防止只是运气好）
    assert r["ci95"][1] <= 0.06, r


def test_simulated_power_detects_real_improvement():
    import random
    rng = random.Random(3)
    passes = 0
    for _ in range(300):
        b = sum(1 for _ in range(10) if rng.random() < 0.95)
        passes += s.verdict(b, 10 - b, stable_regressions=0)["decision"] == "pass"
    assert passes / 300 > 0.8
