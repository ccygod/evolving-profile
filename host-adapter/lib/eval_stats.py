"""评测统计准入库（EP 7.0 B8）：配对比较、可随时查看的序贯检验、小样本收缩估计、三态裁决。

纯 Python、无第三方依赖。记忆侧评测（lib/memory_eval.py）与知识库侧（lib/knowledge_plane.py 的
Wilson 区间）共用这里的函数，口径只有一套。

术语（两次评测按题配对，只看结果不同的题）：
  b = 修好：A 错、B 对；c = 改坏：A 对、B 错。两次都对或都错的题不提供方向信息。

三态裁决（verdict）：
  pass         有改进且没有稳定回归。默认口径沿用知识库调研：至少 6 修好 0 改坏，或 8 修好 1 改坏；
               改坏的那一题若是稳定回归（或稳定性未知，默认从严按稳定算）则不放行。
  fail         有稳定回归，或改坏显著多于修好（镜像的同一张表，或精确 McNemar 单侧 p≤α，或序贯 e 值越线）。
  inconclusive 证据不足，默认不动。

误放行率：零效应（修好与改坏各半）下，表规则在固定样本和"每来一题看一次"的反复查看下都低于 0.05
（改坏一旦超过表里的上限就再也不能放行，可能放行的路径是有限的；精确值见 table_rule_null_pass_probability）。
e 值规则（rule="evalue"）由 Ville 不等式保证任意时刻查看的误放行率 ≤ α。
"""
from __future__ import annotations

import math
import random
from typing import Iterable, Sequence

DEFAULT_ALPHA = 0.05
# (允许的改坏数上限, 需要的修好数下限)：c ≤ 0 时要 b ≥ 6；c ≤ 1 时要 b ≥ 8。超过最后一档的 c 永不放行。
DEFAULT_PASS_TABLE: tuple[tuple[int, int], ...] = ((0, 6), (1, 8))


# ---------------------------------------------------------------- 区间与收缩

def wilson(k: int, n: int, z: float = 1.96, digits: int | None = 3) -> list[float] | None:
    """二值比例的 Wilson 区间。小样本下比正态近似可靠；n=0 返回 None。digits=None 不取整。"""
    if not n:
        return None
    ph = k / n
    den = 1 + z * z / n
    mid = (ph + z * z / (2 * n)) / den
    half = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    lo, hi = max(0.0, mid - half), min(1.0, mid + half)
    return [round(lo, digits), round(hi, digits)] if digits is not None else [lo, hi]


def _betacf(a: float, b: float, x: float) -> float:
    """正则化不完全 Beta 函数的连分式（Lentz 法）。"""
    tiny, eps = 1e-300, 3e-14
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _log_beta(a: float, b: float) -> float:
    return math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)


def beta_cdf(x: float, a: float, b: float) -> float:
    """Beta(a, b) 的分布函数 I_x(a, b)。"""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    front = math.exp(a * math.log(x) + b * math.log1p(-x) - _log_beta(a, b))
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1 - x) / b


def beta_quantile(q: float, a: float, b: float) -> float:
    lo, hi = 0.0, 1.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if beta_cdf(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def beta_shrink(k: int, n: int, prior_mean: float = 0.5, prior_strength: float = 2.0, level: float = 0.95) -> dict:
    """小样本收缩估计：Beta(prior_mean·s, (1-prior_mean)·s) 先验下的后验均值与等尾可信区间。

    题少时点估计跳得很厉害；用一个弱先验（默认相当于 2 道"一半对"的虚拟题）把估计往先验拉，
    题越多先验影响越小。prior_mean 可用上一版本或全体的命中率（经验贝叶斯）。"""
    if not 0 < prior_mean < 1 or prior_strength <= 0:
        raise ValueError("prior_mean must be in (0,1) and prior_strength > 0")
    a = prior_mean * prior_strength + k
    b = (1 - prior_mean) * prior_strength + (n - k)
    tail = (1 - level) / 2
    return {"k": k, "n": n, "raw": round(k / n, 4) if n else None, "posterior_mean": round(a / (a + b), 4),
            "interval": [round(beta_quantile(tail, a, b), 4), round(beta_quantile(1 - tail, a, b), 4)],
            "prior": {"mean": prior_mean, "strength": prior_strength}, "level": level}


# ---------------------------------------------------------------- 配对检验

def _binom_pmf(k: int, n: int, p: float = 0.5) -> float:
    if k < 0 or k > n:
        return 0.0
    return math.comb(n, k) * p ** k * (1 - p) ** (n - k)


def mcnemar_exact(b: int, c: int) -> dict:
    """精确 McNemar（条件二项）检验。b=修好、c=改坏；零假设下 b ~ Bin(b+c, 1/2)。

    返回双侧 p 与两个单侧 p：p_improve = P(X ≥ b)，p_worse = P(X ≤ b)。"""
    if b < 0 or c < 0:
        raise ValueError("counts must be non-negative")
    n = b + c
    if n == 0:
        return {"b": 0, "c": 0, "n": 0, "p_two_sided": 1.0, "p_improve": 1.0, "p_worse": 1.0}
    p_improve = sum(_binom_pmf(i, n) for i in range(b, n + 1))
    p_worse = sum(_binom_pmf(i, n) for i in range(0, b + 1))
    return {"b": b, "c": c, "n": n, "p_two_sided": min(1.0, 2 * min(p_improve, p_worse)),
            "p_improve": min(1.0, p_improve), "p_worse": min(1.0, p_worse)}


def sequential_evalue(b: int, c: int, direction: str = "improve") -> float:
    """配对二项的混合似然比 e 值（anytime-valid）。

    只看不一致的题：每题"修好"的概率 p，零假设 p ≤ 1/2（improve 方向；worse 方向镜像）。
    备择取 p 在 [1/2, 1] 上的均匀混合：E = 2·∫_{1/2}^{1} p^b (1-p)^c dp / (1/2)^{b+c}。
    零假设下它是非负上鞅，由 Ville 不等式，任意时刻（包括每来一题看一次）E ≥ 1/α 的概率 ≤ α。"""
    if direction == "worse":
        b, c = c, b
    elif direction != "improve":
        raise ValueError("direction must be improve or worse")
    n = b + c
    if n == 0:
        return 1.0
    # ∫_{1/2}^{1} p^b (1-p)^c dp = B(b+1, c+1) · (1 - I_{1/2}(b+1, c+1))
    log_mass = _log_beta(b + 1, c + 1) + math.log(max(1e-300, 1.0 - beta_cdf(0.5, b + 1, c + 1)))
    return math.exp(math.log(2.0) + log_mass + n * math.log(2.0))


# ---------------------------------------------------------------- 三态裁决

def _table_pass(b: int, c: int, table: Sequence[Sequence[int]]) -> bool:
    return any(c <= max_c and b >= min_b for max_c, min_b in table)


def verdict(b: int, c: int, *, stable_regressions: int | None = None, alpha: float = DEFAULT_ALPHA,
            rule: str = "table", pass_table: Sequence[Sequence[int]] = DEFAULT_PASS_TABLE,
            unknown_stability_is_stable: bool = True) -> dict:
    """配对比较的三态裁决。

    b, c：修好与改坏的题数。stable_regressions：改坏的题里经补跑确认稳定的题数；None 表示没补跑、不知道。
    unknown_stability_is_stable：稳定性未知时按稳定回归处理（c>0 默认从严）。
    rule："table"（默认，知识库口径的修好/改坏表）或 "evalue"（序贯 e 值 ≥ 1/α，反复查看也有保证）。"""
    if rule not in ("table", "evalue"):
        raise ValueError("rule must be table or evalue")
    test = mcnemar_exact(b, c)
    e_improve = sequential_evalue(b, c, "improve")
    e_worse = sequential_evalue(b, c, "worse")
    stable_c = c if stable_regressions is None and unknown_stability_is_stable else int(stable_regressions or 0)
    reasons = []
    if stable_c > 0:
        reasons.append(f"stable_regressions={stable_c}")
    worse_table = _table_pass(c, b, pass_table)
    worse_significant = (test["p_worse"] <= alpha and c > b) or e_worse >= 1 / alpha or worse_table
    if worse_significant:
        reasons.append("significantly_worse")
    if rule == "table":
        improved = _table_pass(b, c, pass_table)
    else:
        improved = e_improve >= 1 / alpha
    if reasons:
        decision = "fail"
    elif improved:
        decision = "pass"
        reasons.append("improved_" + rule)
    else:
        decision = "inconclusive"
        reasons.append("insufficient_evidence")
    return {"decision": decision, "b_fixed": b, "c_broken": c, "stable_regressions": stable_c,
            "stability_known": stable_regressions is not None, "rule": rule, "alpha": alpha,
            "pass_table": [list(x) for x in pass_table], "mcnemar": test,
            "evalue_improve": round(e_improve, 4), "evalue_worse": round(e_worse, 4), "reasons": reasons}


def pair_outcomes(a: dict, b: dict) -> dict:
    """两次评测按题配对。a、b：{题号: True/False/None}，None（判不出、需模型裁判）不参与。"""
    fixed, broken, both_pass, both_fail = [], [], [], []
    for qid in sorted(set(a) & set(b)):
        x, y = a[qid], b[qid]
        if x is None or y is None:
            continue
        (both_pass if x and y else fixed if y else broken if x else both_fail).append(qid)
    return {"fixed": fixed, "broken": broken, "both_pass": both_pass, "both_fail": both_fail,
            "paired": len(fixed) + len(broken) + len(both_pass) + len(both_fail)}


def flip_rate(a: dict, b: dict) -> dict:
    """同一版本两次运行的翻转率（噪声底）：结果不同的题数 / 两边都有确定结果的题数，附 Wilson 区间。"""
    pairs = pair_outcomes(a, b)
    flips = len(pairs["fixed"]) + len(pairs["broken"])
    n = pairs["paired"]
    return {"flips": flips, "n": n, "rate": round(flips / n, 4) if n else None, "ci95": wilson(flips, n),
            "flipped_ids": pairs["fixed"] + pairs["broken"]}


# ---------------------------------------------------------------- 误放行率模拟

def table_rule_null_pass_probability(pass_table: Sequence[Sequence[int]] = DEFAULT_PASS_TABLE,
                                     max_discordant: int = 200) -> dict:
    """零效应下表规则的精确误放行率：固定样本（每个 n 一次看）的最大值，以及每来一题看一次的反复查看。"""
    worst_fixed = 0.0
    for n in range(1, max_discordant + 1):
        p = sum(_binom_pmf(b, n) for b in range(n + 1) if _table_pass(b, n - b, pass_table))
        worst_fixed = max(worst_fixed, p)
    # 反复查看：沿路径动态规划，首次越线即吸收；c 超过表上限后永不放行。
    max_c = max(mc for mc, _ in pass_table)
    alive = {(0, 0): 1.0}
    passed = 0.0
    for _ in range(max_discordant):
        nxt: dict = {}
        for (b, c), prob in alive.items():
            for nb, nc in ((b + 1, c), (b, c + 1)):
                if nc > max_c:
                    continue
                if _table_pass(nb, nc, pass_table):
                    passed += prob / 2
                else:
                    nxt[(nb, nc)] = nxt.get((nb, nc), 0.0) + prob / 2
        alive = nxt
        if not alive:
            break
    return {"fixed_sample_max": worst_fixed, "repeated_looks": passed}


def simulate_null_pass_rate(*, trials: int = 4000, discordant: int = 40, looks: str = "every",
                            rule: str = "table", alpha: float = DEFAULT_ALPHA, seed: int = 7,
                            pass_table: Sequence[Sequence[int]] = DEFAULT_PASS_TABLE,
                            regressions_stable: bool = False) -> dict:
    """构造零效应数据（每道不一致题修好/改坏各 1/2）估计误放行率。

    looks="every" 每来一题看一次、只要某次裁决为 pass 就算误放行；looks="end" 只在最后看一次。
    regressions_stable=False 是最宽的情形：改坏的题都被当成不稳定（不触发稳定回归否决），只靠表或 e 值把关。"""
    rng = random.Random(seed)
    false_pass = 0
    for _ in range(trials):
        b = c = 0
        hit = False
        for i in range(discordant):
            if rng.random() < 0.5:
                b += 1
            else:
                c += 1
            if looks == "every" or i == discordant - 1:
                if verdict(b, c, alpha=alpha, rule=rule, pass_table=pass_table,
                           stable_regressions=c if regressions_stable else 0)["decision"] == "pass":
                    hit = True
                    break
        false_pass += hit
    return {"trials": trials, "discordant": discordant, "looks": looks, "rule": rule, "alpha": alpha,
            "regressions_stable": regressions_stable, "false_pass": false_pass, "rate": false_pass / trials, "ci95": wilson(false_pass, trials, digits=4)}


def quantiles(values: Iterable[float], qs: Sequence[float] = (0.5, 0.95)) -> dict:
    """最近秩分位数（p50/p95 等），空输入返回 None。"""
    vals = sorted(v for v in values if v is not None)
    out = {}
    for q in qs:
        key = "p" + str(int(round(q * 100)))
        if not vals:
            out[key] = None
            continue
        idx = min(len(vals) - 1, max(0, math.ceil(q * len(vals)) - 1))
        out[key] = vals[idx]
    return out


# ---------------------------------------------------------------- 聚类（按会话）与连续指标（WP-804）
#
# 题目常常扎堆出自少数会话：同一会话出的几道题结果高度相关，按"每题独立"算的区间会偏窄。
# 下面的函数都接受 clusters={题号: 聚类键}；缺省或某题没有键时，该题自成一类（退回按题）。

def _cluster_groups(ids: Sequence[str], clusters: dict | None) -> list[list[str]]:
    groups: dict = {}
    for qid in ids:
        key = (clusters or {}).get(qid)
        groups.setdefault(("c", key) if key not in (None, "") else ("q", qid), []).append(qid)
    return list(groups.values())


def design_effect(values: dict, clusters: dict | None = None) -> dict:
    """聚类设计效应：聚类稳健方差 / 独立方差（下限 1）。只有 1 个聚类时无从估计组间方差，按 deff=n 处理
    （有效样本量退化为 1），宁宽勿窄。values：{题号: 0–1 的数}。"""
    ids = [k for k, v in values.items() if v is not None]
    n = len(ids)
    if n == 0:
        return {"n": 0, "clusters": 0, "deff": None, "n_eff": 0.0}
    groups = _cluster_groups(ids, clusters)
    m = len(groups)
    mean = sum(float(values[i]) for i in ids) / n
    var_iid = sum((float(values[i]) - mean) ** 2 for i in ids) / n / n
    if m == n:  # 每题自成一类（没有聚类信息）：就是独立样本
        deff = 1.0
    elif m < 2:
        deff = float(n)
    else:
        resid = [sum(float(values[i]) - mean for i in g) for g in groups]
        var_cl = m / (m - 1) * sum(r * r for r in resid) / (n * n)
        deff = max(1.0, var_cl / var_iid) if var_iid > 0 else 1.0
    return {"n": n, "clusters": m, "deff": round(deff, 4), "n_eff": round(n / deff, 4)}


def wilson_clustered(values: dict, clusters: dict | None = None, z: float = 1.96) -> dict:
    """按会话聚类修正的 Wilson 区间：用设计效应把 n 折成有效样本量，再套 Wilson（不用正态近似）。
    没有聚类信息时与 wilson(k, n) 相同。values：{题号: True/False/None}，None 不计。"""
    vals = {k: (1.0 if v else 0.0) for k, v in values.items() if v is not None}
    de = design_effect(vals, clusters)
    n = de["n"]
    if not n:
        return {**de, "k": 0, "rate": None, "ci95": None, "ci95_iid": None}
    k = sum(vals.values())
    p = k / n
    n_eff = de["n_eff"]
    return {**de, "k": int(k), "rate": round(p, 4), "ci95": wilson(p * n_eff, n_eff, z=z), "ci95_iid": wilson(int(k), n, z=z)}


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("empty")
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def cluster_bootstrap_ci(values: dict, clusters: dict | None = None, *, n_boot: int = 2000, level: float = 0.95,
                         seed: int = 7) -> dict:
    """按会话聚类的自助法（整类有放回重抽）求均值的百分位区间。values：{题号: 数值}（二值用 0/1）。

    聚类不足 2 个时没法估计抽样误差：interval 给 None、reason=single_cluster，不给一个假的窄区间。
    没有聚类信息时每题自成一类，等于普通自助法。"""
    ids = [k for k, v in values.items() if v is not None]
    if not ids:
        return {"n": 0, "clusters": 0, "estimate": None, "interval": None, "level": level, "reason": "empty"}
    groups = _cluster_groups(ids, clusters)
    sums = [(sum(float(values[i]) for i in g), len(g)) for g in groups]
    estimate = sum(s for s, _ in sums) / len(ids)
    out = {"n": len(ids), "clusters": len(groups), "estimate": round(estimate, 4), "level": level, "n_boot": n_boot,
           "method": "cluster_bootstrap_percentile"}
    if len(groups) < 2:
        return {**out, "interval": None, "reason": "single_cluster"}
    rng = random.Random(seed)
    m = len(sums)
    boots = []
    for _ in range(n_boot):
        tot = cnt = 0.0
        for _ in range(m):
            s, c = sums[rng.randrange(m)]
            tot += s
            cnt += c
        boots.append(tot / cnt)
    boots.sort()
    tail = (1 - level) / 2
    return {**out, "interval": [round(_percentile(boots, tail), 4), round(_percentile(boots, 1 - tail), 4)]}


def paired_difference_ci(a: dict, b: dict, clusters: dict | None = None, **kwargs) -> dict:
    """配对差值（B − A）的均值与聚类自助法区间。a、b：{题号: 数值}（连续指标如要点召回，或 0/1）。
    只用两边都有值的题。区间不含 0 才说明差值方向稳定。"""
    common = sorted(k for k in set(a) & set(b) if a[k] is not None and b[k] is not None)
    diffs = {k: float(b[k]) - float(a[k]) for k in common}
    out = cluster_bootstrap_ci(diffs, clusters, **kwargs)
    interval = out.get("interval")
    out["excludes_zero"] = bool(interval and (interval[0] > 0 or interval[1] < 0))
    out["mean_a"] = round(sum(float(a[k]) for k in common) / len(common), 4) if common else None
    out["mean_b"] = round(sum(float(b[k]) for k in common) / len(common), 4) if common else None
    return out


def paired_binary_report(a: dict, b: dict, clusters: dict | None = None, *, alpha: float = DEFAULT_ALPHA, **kwargs) -> dict:
    """两个版本二值结果的配对报告：精确 McNemar（只看结果不同的题）、各自的（聚类修正）Wilson 区间、
    配对差值的聚类自助法区间。a、b：{题号: True/False/None}。"""
    pairs = pair_outcomes(a, b)
    test = mcnemar_exact(len(pairs["fixed"]), len(pairs["broken"]))
    paired_ids = set(pairs["fixed"] + pairs["broken"] + pairs["both_pass"] + pairs["both_fail"])
    av = {k: a[k] for k in paired_ids}
    bv = {k: b[k] for k in paired_ids}
    return {"paired": pairs["paired"], "fixed": len(pairs["fixed"]), "broken": len(pairs["broken"]),
            "mcnemar": test, "significant_two_sided": test["p_two_sided"] <= alpha, "alpha": alpha,
            "a": wilson_clustered(av, clusters), "b": wilson_clustered(bv, clusters),
            "difference": paired_difference_ci({k: 1.0 if v else 0.0 for k, v in av.items()},
                                               {k: 1.0 if v else 0.0 for k, v in bv.items()}, clusters, **kwargs)}
