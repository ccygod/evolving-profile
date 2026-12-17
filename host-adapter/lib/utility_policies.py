"""K5 后验采样排序、K7 策略路由选择器、K8 本地仲裁器的数据导出与训练门。

三个都默认关（config/utility.json 里 enabled=false），关闭时对调用方是恒等变换/空操作。
接线方式见 log/M5-效用闭环报告.md；本文件不被任何现有读路径导入。
"""
from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path


# ---------------------------------------------------------------- K5 后验采样

def posterior_params(events: list[dict], cfg: dict) -> tuple[float, float]:
    """Beta(α, β)：有益事件加 α、有害加 β（明显档算 2），无效事件各加 0.5（几乎不提供信息）。"""
    t = cfg["thompson_ranking"]
    a, b = float(t["prior_alpha"]), float(t["prior_beta"])
    for e in events:
        s = e["score"]
        if s > 0:
            a += s
        elif s < 0:
            b += -s
        else:
            a += 0.5
            b += 0.5
    return a, b


class ThompsonRanker:
    """给候选重排。enabled=false 或净值门未开（requires_net_gate 且 gate_open=false）时：
    原样返回基线顺序，只在 shadow 里记录"如果开着会怎么排"。

    综合分 = 基线分 × (0.5 + θ)，θ 从该记忆的后验采样；没有数据的记忆 θ≈0.5，不改变其排位。
    探索位：每轮至多 exploration_slots（默认 1）个样本数 < explore_below_samples 的新记忆被放到前 k 名之外的第一个空位；
    探索位条目带 exploration=True，reward_eligible=False——回合奖励不记到它头上。
    """

    def __init__(self, cfg: dict, events_by_memory: dict | None = None, *, rng: random.Random | None = None):
        self.cfg, self.t = cfg, cfg["thompson_ranking"]
        self.events = events_by_memory or {}
        self.rng = rng or random.Random()

    @property
    def active(self) -> bool:
        return bool(self.t["enabled"]) and (not self.t["requires_net_gate"] or bool(self.t["gate_open"]))

    def _theta(self, mid: str) -> float:
        a, b = posterior_params(self.events.get(mid, []), self.cfg)
        return self.rng.betavariate(a, b)

    def rank(self, candidates: list[dict], *, top_k: int, id_key: str = "id", score_key: str = "score") -> dict:
        base = [dict(c) for c in candidates]
        if not self.t["enabled"]:
            return {"ranked": base, "active": False, "shadow": None}
        scored = []
        for c in base:
            mid = str(c.get(id_key))
            n = len(self.events.get(mid, []))
            c["_n"] = n
            c["_sampled"] = (float(c.get(score_key) or 0.0)) * (0.5 + self._theta(mid))
            scored.append(c)
        order = sorted(scored, key=lambda c: -c["_sampled"])
        slots = int(self.t["exploration_slots"])
        explore = [c for c in sorted(base, key=lambda c: -(c.get(score_key) or 0.0))
                   if c["_n"] < int(self.t["explore_below_samples"]) and c not in order[:top_k]][:slots]
        ranked = [c for c in order if c not in explore]
        for c in explore:
            c["exploration"], c["reward_eligible"] = True, False
            ranked.insert(min(max(0, top_k - 1), len(ranked)), c)
        for c in ranked:
            c.setdefault("reward_eligible", True)
        clean = [{k: v for k, v in c.items() if k not in ("_n", "_sampled")} for c in ranked]
        if not self.active:
            return {"ranked": base, "active": False, "shadow": [c.get(id_key) for c in clean]}
        return {"ranked": clean, "active": True, "shadow": None}


# ---------------------------------------------------------------- K7 策略路由（影子）

STRATEGY_SHAPES = {"zero_inject": {"limit": 0}, "preference_only": {"limit": 5, "types": ["preference"]},
                   "minimal_top3": {"limit": 3}, "standard": {"limit": 8}, "wide_top20": {"limit": 20}}


def task_features(*, kind: str, prompt_len: int, host_family: str) -> dict:
    return {"kind": kind, "len_bucket": "short" if prompt_len < 40 else "mid" if prompt_len < 400 else "long",
            "family": host_family}


class PolicyRouter:
    """4-6 个粗策略（含零注入）的选择器。影子模式（默认）只记录"如果用它会选哪个"，永远返回固定策略 standard。

    选择：按特征分桶，用各策略在该桶里的历史净值（pair_results 里 mem_helps−mem_hurts）做 Thompson 采样；
    没数据的桶选 standard。启用真实路由还要满足影子决策数门槛（enable_gate）。"""

    def __init__(self, cfg: dict, stats: dict | None = None, *, shadow_log: Path | None = None, rng: random.Random | None = None):
        self.cfg, self.r = cfg, cfg["policy_router"]
        self.stats = stats or {}  # {bucket: {strategy: (wins, losses)}}
        self.shadow_log, self.rng = shadow_log, rng or random.Random()

    def _bucket(self, f: dict) -> str:
        return f"{f['kind']}|{f['len_bucket']}|{f['family']}"

    def would_choose(self, features: dict) -> str:
        arms = self.stats.get(self._bucket(features))
        if not arms:
            return "standard"
        best, best_v = "standard", -1.0
        for name in self.r["strategies"]:
            w, l = arms.get(name, (0, 0))
            v = self.rng.betavariate(1 + w, 1 + l)
            if v > best_v:
                best, best_v = name, v
        return best

    def choose(self, features: dict, *, check_id: str | None = None) -> dict:
        if not self.r["enabled"]:
            return {"strategy": "standard", "shadow": None, "routed": False}
        pick = self.would_choose(features)
        if self.shadow_log:
            self.shadow_log.parent.mkdir(parents=True, exist_ok=True)
            with self.shadow_log.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"check_id": check_id, "features": features, "would_choose": pick}, ensure_ascii=False) + "\n")
        routed = not self.r["shadow_only"]
        return {"strategy": pick if routed else "standard", "shadow": pick, "routed": routed,
                "shape": STRATEGY_SHAPES.get(pick if routed else "standard")}

    def enable_gate(self) -> dict:
        n = 0
        if self.shadow_log and self.shadow_log.exists():
            n = sum(1 for _ in self.shadow_log.open(encoding="utf-8"))
        need = int(self.r["min_shadow_decisions_to_enable"])
        return {"shadow_decisions": n, "required": need, "may_enable": n >= need,
                "note": "还需影子期结果优于固定策略（净值对照）才可启用；此处只检查样本量"}


# ---------------------------------------------------------------- K8 仲裁器：只导出与门

class NotEnoughLabels(RuntimeError):
    pass


def export_arbiter_labels(events: list[dict], out_path: Path) -> dict:
    """导出训练数据：特征只含非内容字段（记忆 id 的哈希、类型、送达分数、宿主家族、提问长度桶），标签是五档分。
    不含记忆原文或提问原文。幂等覆盖写。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with out_path.open("w", encoding="utf-8") as fh:
        for e in events:
            row = {"memory_hash": hashlib.sha256(str(e["memory_id"]).encode()).hexdigest()[:12], "family": e.get("family"),
                   "scope": e.get("scope"), "basis": e.get("basis"), "stable": bool(e.get("stable")), "label": e["score"]}
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return {"path": str(out_path), "labels": n}


def training_gate(n_labels: int, cfg: dict) -> dict:
    need = int(cfg["arbiter"]["min_labels_to_train"])
    return {"labels": n_labels, "required": need, "may_train": bool(cfg["arbiter"]["enabled"]) and n_labels >= need}


def train_arbiter(n_labels: int, cfg: dict):
    """训练入口：标签不足或开关关闭一律拒绝。达到门槛后的训练实现需要新依赖，本包不提供（原则：不引入新依赖）。"""
    gate = training_gate(n_labels, cfg)
    if not gate["may_train"]:
        raise NotEnoughLabels(f"标签 {n_labels} < {gate['required']} 或仲裁器开关未开")
    raise NotImplementedError("达到门槛后由调度者决定训练实现（树模型、纯 CPU）；本包只提供导出与门")
