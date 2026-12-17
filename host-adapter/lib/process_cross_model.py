"""H7 跨模型对比蒸馏的统计部分（不需要模型）。

同一类任务（任务指纹 = 任务族 + 过程维度 + 失败签名首条）下，不同宿主/模型家族各自的做法
（修复动作）与结果（结局计数，及可选的事后信号计数）并排成一张对比表。只有当一个指纹下至少出现
两个不同的（宿主，模型家族）组合时才成为候选；候选里"结局不同"的标为 divergent，值得提炼。

需要模型的部分——"从各家做法里提炼共性"——只留接口 `CommonalityExtractor` 与 `distill_candidates`，
默认关（EVOLVING_PROFILE_PROCESS_CROSS_MODEL），模型调用须经 lib/llm_entry 转发；测试用假对象。
提炼结果只作为 shadow 候选交回调用方，本模块不写库。
"""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from typing import Any, Iterable, Protocol

SYNTHETIC_HOSTS = {"", "unknown", "historical_unknown"}


def enabled() -> bool:
    return str(os.environ.get("EVOLVING_PROFILE_PROCESS_CROSS_MODEL", "0")).strip().casefold() in {"1", "true", "on", "yes"}


class CommonalityExtractor(Protocol):
    def __call__(self, fingerprint: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None: ...


def task_fingerprint(record: dict[str, Any]) -> tuple[str, str, str]:
    families = ",".join(sorted(str(x) for x in (record.get("task_archetype") or ["other"])))
    dims = ",".join(sorted(str(x) for x in (record.get("process_dimensions") or [])))
    sig = record.get("failure_signature") or []
    return families, dims, str(sig[0])[:80] if sig else ""


def _actor(record: dict[str, Any]) -> tuple[str, str]:
    env = record.get("environment_fingerprint") or {}
    agent = record.get("agent") or {}
    model = record.get("model_profile") or {}
    host = str(env.get("host_id") or agent.get("host_id") or agent.get("host") or "unknown")
    family = str(model.get("family") or agent.get("model_family") or "unknown")
    return host, family


def comparison_table(records: Iterable[dict[str, Any]], *, signals_by_session: dict[str, list[dict[str, Any]]] | None = None,
                     kinds: tuple[str, ...] = ("trace", "episode", "process_draft"), min_actors: int = 2) -> dict[str, Any]:
    groups: dict[tuple[str, str, str], dict[tuple[str, str], list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    scanned = 0
    for record in records:
        if not isinstance(record, dict) or record.get("kind") not in kinds:
            continue
        if not (record.get("failure_signature") or record.get("repair_actions")):
            continue  # 没有"做法"的回执不进对比
        scanned += 1
        groups[task_fingerprint(record)][_actor(record)].append(record)
    rows, candidates = [], []
    known_actor_groups = 0
    for fingerprint, actors in groups.items():
        known = {a: rs for a, rs in actors.items() if a[0] not in SYNTHETIC_HOSTS and a[1] not in SYNTHETIC_HOSTS}
        if len(known) >= min_actors:
            known_actor_groups += 1
        per_actor = []
        for (host, family), rs in sorted(actors.items()):
            outcomes = Counter(str(r.get("outcome") or "ambiguous") for r in rs)
            actions = Counter(str(a) for r in rs for a in (r.get("repair_actions") or []))
            sig_counts: Counter[str] = Counter()
            if signals_by_session:
                for r in rs:
                    sid = (r.get("primary_context") or {}).get("session_id")
                    for s in signals_by_session.get(str(sid), []):
                        sig_counts[s["type"]] += 1
            per_actor.append({"host": host, "model_family": family, "n": len(rs), "outcomes": dict(outcomes),
                              "top_actions": [a for a, _ in actions.most_common(3)], "signals": dict(sig_counts)})
        verdicts = {max(a["outcomes"], key=a["outcomes"].get) for a in per_actor}
        row = {"fingerprint": {"task_archetype": fingerprint[0], "process_dimensions": fingerprint[1], "failure_signature": fingerprint[2]},
               "actors": per_actor, "distinct_actors": len(actors), "known_actors": len(known), "divergent": len(verdicts) > 1}
        rows.append(row)
        if len(known) >= min_actors:
            candidates.append(row)
    rows.sort(key=lambda r: (-r["known_actors"], -r["distinct_actors"]))
    return {"records_scanned": scanned, "fingerprints": len(rows), "fingerprints_with_multiple_known_actors": known_actor_groups,
            "candidates": candidates, "rows": rows[:50]}


def distill_candidates(table: dict[str, Any], extractor: CommonalityExtractor | None) -> list[dict[str, Any]]:
    """可选的模型步骤：默认关或没给提炼器就什么都不做。返回 shadow 候选（不写库）。"""
    if not enabled() or extractor is None:
        return []
    out = []
    for row in table.get("candidates") or []:
        if not row.get("divergent"):
            continue
        try:
            result = extractor(row["fingerprint"], row["actors"])
        except Exception:  # noqa: BLE001 - 提炼失败只跳过该指纹
            continue
        if isinstance(result, dict) and str(result.get("text") or "").strip():
            out.append({**result, "fingerprint": row["fingerprint"], "rollout_state": "shadow", "origin": "cross_model_distill"})
    return out
