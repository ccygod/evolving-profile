"""离线回放：用新评审规则里不需要模型的部分（证据可定位性、来源角色）重放一轮旧发布评审。

只读：读运行目录里的 ``observation-publication/state.json`` 与 ``observation-rebuild/observation-dispositions.json``，
来源记忆经本机 API 的读接口取（``GET /memories/<id>``、``GET /chunks/<id>``）。不写任何状态，不调模型。

    python replay_review_precheck.py <运行目录> --bank-id <bank> [--json 输出文件]

输出：旧规则的原因分类（网关失败 / 模型判 partial / unsupported / supported 等，及失败的分项）、
新规则下“证据硬条件不过”“没有用户原话来源”“可进入模型评审”的条数，以及 30 条抽样 id。
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import urllib.parse
import urllib.request

import preference_review as scored

API = os.environ.get("EVOLVING_PROFILE_SOURCE_API_URL", "http://127.0.0.1:12088").rstrip("/")


def http_get(path: str, timeout: int = 10) -> dict | None:
    try:
        with urllib.request.urlopen(API + path, timeout=timeout) as response:  # 只读接口
            return json.loads(response.read())
    except Exception:
        return None


def make_fetcher(bank_id: str, getter=http_get):
    cache: dict = {}

    def fetch(memory_id: str) -> tuple[dict | None, str | None]:
        if memory_id in cache:
            return cache[memory_id]
        memory = getter("/v1/default/banks/" + urllib.parse.quote(bank_id, safe="") + "/memories/" + urllib.parse.quote(memory_id, safe=""))
        chunk_text = None
        if memory and memory.get("chunk_id"):
            chunk = getter("/v1/default/chunks/" + urllib.parse.quote(memory["chunk_id"], safe=""))
            chunk_text = (chunk or {}).get("chunk_text")
        cache[memory_id] = (memory, chunk_text)
        return cache[memory_id]

    return fetch


def replay(reviews: dict, candidates: dict, fetch) -> dict:
    legacy, flags, outcome = Counter(), Counter(), Counter()
    rows = []
    for cid, review in sorted(reviews.items()):
        bucket = scored.classify_legacy_review(review)
        legacy[bucket["bucket"]] += 1
        for flag in bucket["failed_flags"]:
            flags[flag] += 1
        candidate = candidates.get(cid) or {"id": cid, "evidence_ids": []}
        locators = []
        for memory_id in [str(v) for v in candidate.get("evidence_ids") or []]:
            memory, chunk_text = fetch(memory_id)
            locators.append(scored.source_locator(memory_id, memory, chunk_text))
        check = scored.precheck(candidate, locators)
        if check["hard_fail"]:
            decision = "hard_fail_evidence"
        elif check["assistant_only"]:
            decision = "assistant_only"
        elif check["user_located"] == 0:
            decision = "model_review_role_unknown"
        elif check["independent_user_groups"] < 2:
            decision = "model_review_single_user_group"
        else:
            decision = "model_review_user_confirmed"
        outcome[decision] += 1
        rows.append({"id": cid, "legacy": bucket["bucket"], "decision": decision, "located": check["located"],
                     "user_located": check["user_located"], "groups": check["independent_user_groups"],
                     "host_days": check["independent_host_days"],
                     "problems": sorted({str(l.get("problem")) for l in locators if not l.get("locatable")})})
    model_judged = {cid for cid, review in reviews.items() if not scored.is_provider_error(review)}
    return {"reviewed": len(reviews), "legacy_buckets": dict(legacy), "legacy_failed_flags": dict(flags),
            "model_judged": len(model_judged),
            "new_rule": dict(outcome),
            "new_rule_model_judged_only": dict(Counter(row["decision"] for row in rows if row["id"] in model_judged)),
            "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir")
    parser.add_argument("--bank-id", required=True)
    parser.add_argument("--json", help="把完整结果写到这个文件（请写到状态目录之外）")
    args = parser.parse_args()
    run = Path(args.run_dir)
    state = json.loads((run / "observation-publication" / "state.json").read_text(encoding="utf-8"))
    dispositions = json.loads((run / "observation-rebuild" / "observation-dispositions.json").read_text(encoding="utf-8"))
    candidates = {row["id"]: row for row in dispositions.get("results", []) if row.get("disposition") == "guidance_candidate"}
    result = replay(state.get("reviews") or {}, candidates, make_fetcher(args.bank_id))
    summary = {key: value for key, value in result.items() if key != "rows"}
    summary["sample"] = [{key: row[key] for key in ("id", "legacy", "decision")} for row in result["rows"][:30]]
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
