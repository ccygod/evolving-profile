#!/usr/bin/env python3
"""EP 7.0 公开基准的可复现跑法：把"独立 bank、EP_SYNTHETIC_TYPE=eval、不污染主库、先估再跑"固化进命令。

默认只做 dry-run：打印将要执行的命令、需要的 API 开关组合、预估 token 消耗、输出文件和与 6.2 历史结果对比的命令，不跑任何东西。
真正执行要同时给 --execute、--budget-tokens（不低于预估）和 --api-started-with（确认被测 API 是按该开关组合启动的）。
本脚本从不启动或重启 API，也不修改任何配置；被测 API 要由你按 --print-api-launch 给出的方式另起一个独立实例。

  run_7_0.py --bench both --profile all --limit 30 --dataset D.json --questions-csv Q.csv --contexts-jsonl C.jsonl
  run_7_0.py --print-api-launch --profile p70-read           只打印独立 API 实例的启动方式
  run_7_0.py ... --execute --profile p70-read --api-url http://127.0.0.1:12110 --api-started-with p70-read --budget-tokens 3000000

约束（执行时逐条检查，任何一条不满足就拒绝）：
  1. 子进程环境带 EP_SYNTHETIC_TYPE=eval，评测流量不会被当作真实提问进入记忆库、情景纪要或保留队列；
  2. 两个跑分脚本各自建临时 bank（bench-lme-*、bench-pmem-*），结束即删（不传 --keep-bank）；本脚本再核对主 bank id 不以 bench- 开头；
  3. 目标 API 默认不得是生产 API（127.0.0.1:12088）：生产 API 的临时 bank 仍在生产库里，只有显式加 --allow-shared-api 才放行；
     推荐做法是另起独立实例（独立端口、独立测试库），见 --print-api-launch；
  4. 输出写进 benchmarks/results/7.0/<开关组合>/，已存在的文件不覆盖；
  5. 每个输出旁写 <名>.meta.json：开关组合、API 环境、数据集哈希、提交号、证据边界声明。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PROD_API = "http://127.0.0.1:12088"
ENV_PREFIX = "EVOLVING_PROFILE_API_"

# 开关组合：只含 API 进程侧开关（跑分脚本直接调 API 的 /memories/recall 与文档读回，钩子侧的投递与注入不在被测路径上）。
PROFILES = {
    "p62": {
        "title": "6.2 等价（7.0 的读路径开关全关）",
        "env": {"MEMORY_SUPERSESSION_ENABLED": "false", "RECALL_CJK_BM25": "false", "RECALL_VALUE_CHANNEL": "false",
                "RECALL_SEMANTIC_EXACT": "false", "RECALL_STABLE_ORDERING": "false", "RECALL_COVERAGE_REPORT": "false"},
    },
    "p70-default": {
        "title": "7.0 出厂默认（不设置任何 7.0 开关，只有默认开着的稳定排序）",
        "env": {},
    },
    "p70-read": {
        "title": "7.0 读路径开关全开（取代链、中文关键词臂、数值臂、精确语义扫描、稳定排序、覆盖报告）",
        "env": {"MEMORY_SUPERSESSION_ENABLED": "true", "RECALL_CJK_BM25": "true", "RECALL_VALUE_CHANNEL": "true",
                "RECALL_SEMANTIC_EXACT": "true", "RECALL_STABLE_ORDERING": "true", "RECALL_COVERAGE_REPORT": "true"},
    },
}

# token 估算：来源是 2026-11-28 历史结果里的 mean_context_tokens（读取侧，实测）；摄取侧（EP 写入时的事实抽取）历史结果没有记录，
# 按"每个会话约 3.5K 词元、抽取输出约 30%"估，是估算不是实测。
EST = {
    "longmemeval": {"per_question": {"ingest_sessions": 8, "tokens_per_session": 3500, "extract_output_ratio": 0.3,
                                     "reader_context": 23851, "reader_output": 400, "judge": 1500},
                    "source": "读取侧 23,851 为 12 题实测均值；摄取侧为估算"},
    "personamem": {"per_context": {"context_tokens": 32000, "extract_output_ratio": 0.3},
                   "per_question": {"reader_context": 31820, "reader_output": 300},
                   "source": "读取侧 21,244（30 题）至 31,820（37 题）为实测均值，取上限；摄取侧为估算；多选题无判分模型调用"},
}

EVIDENCE_BOUNDARY = (
    "证据边界：单次运行、样本 {n} 题、单人本机环境；摄取/读取/判分用的模型见 meta 里的 config；跑分的是 EP 的 API 读写路径，"
    "钩子侧投递与注入、知识库、过程记忆不在被测范围；与 6.2 历史结果的对比只在同一抽样规则（按题型轮转取前 N 题）、同一数据集、"
    "同一模型与判分器时成立，且按逐题修好:改坏口径下结论，不以平均分差异下结论；这不是公开榜单的正式提交，也不能外推到其他环境。"
)


def estimate(bench: str, limit: int, max_contexts: int) -> dict:
    if bench == "longmemeval":
        e = EST["longmemeval"]["per_question"]
        ingest = e["ingest_sessions"] * e["tokens_per_session"] * (1 + e["extract_output_ratio"])
        per_q = ingest + e["reader_context"] + e["reader_output"] + e["judge"]
        return {"questions": limit, "per_question_tokens": round(per_q), "total_tokens": round(per_q * limit),
                "split": {"ingest_est": round(ingest * limit), "read_measured": round(e["reader_context"] * limit),
                          "other": round((e["reader_output"] + e["judge"]) * limit)}, "source": EST["longmemeval"]["source"]}
    c, q = EST["personamem"]["per_context"], EST["personamem"]["per_question"]
    ingest = max_contexts * c["context_tokens"] * (1 + c["extract_output_ratio"])
    read = (q["reader_context"] + q["reader_output"]) * limit
    return {"questions": limit, "contexts": max_contexts, "per_question_tokens": round(read / max(limit, 1)),
            "total_tokens": round(ingest + read), "split": {"ingest_est": round(ingest), "read_measured": round(read)},
            "source": EST["personamem"]["source"]}


def api_env(profile: str) -> dict:
    return {ENV_PREFIX + k: v for k, v in PROFILES[profile]["env"].items()}


def api_launch_text(profile: str) -> str:
    env = " ".join(f"{k}={v}" for k, v in api_env(profile).items()) or "（不设置任何 7.0 开关）"
    return "\n".join([
        f"# 独立评测 API 实例（{profile}：{PROFILES[profile]['title']}）",
        "# 要求：独立端口 + 独立测试库（不是生产库 15432）；不要复用生产 API 进程；本脚本不会替你启动它。",
        f"# 开关：{env}",
        "env EVOLVING_PROFILE_API_DATABASE_URL=<独立测试库的 DSN> \\",
        *[f"    {k}={v} \\" for k, v in api_env(profile).items()],
        "    EVOLVING_PROFILE_API_PORT=12110 \\",
        "    python -m evolving_profile_api.main --host 127.0.0.1 --port 12110 --idle-timeout 0",
        "# 起来后：curl -s http://127.0.0.1:12110/health，再用 --api-url http://127.0.0.1:12110 --api-started-with " + profile + " 跑。",
    ])


def sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


def normalise_url(url: str) -> str:
    return url.rstrip("/").replace("localhost", "127.0.0.1")


def main_bank_id(state_root: Path) -> str | None:
    try:
        return json.loads((state_root / "guidance-v1" / "guidance-v1.json").read_text(encoding="utf-8")).get("bank_id")
    except (OSError, ValueError):
        return None


def build_plan(args) -> dict:
    benches = ["longmemeval", "personamem"] if args.bench == "both" else [args.bench]
    profiles = list(PROFILES) if args.profile == "all" else [args.profile]
    out_root = Path(args.out_dir)
    runs, problems = [], []
    for profile in profiles:
        for bench in benches:
            name = f"{bench}-{args.limit}q.json"
            out = out_root / profile / name
            if bench == "longmemeval":
                cmd = [sys.executable, str(HERE / "run_longmemeval.py"), "--dataset", str(args.dataset or "<--dataset 未给>"),
                       "--api-url", args.api_url, "--llm-url", args.llm_url, "--model", args.model, "--judge-model", args.judge_model,
                       "--limit", str(args.limit), "--output", str(out)]
                if not args.dataset:
                    problems.append("longmemeval 需要 --dataset")
            else:
                cmd = [sys.executable, str(HERE / "run_personamem.py"), "--questions-csv", str(args.questions_csv or "<--questions-csv 未给>"),
                       "--contexts-jsonl", str(args.contexts_jsonl or "<--contexts-jsonl 未给>"), "--api-url", args.api_url,
                       "--llm-url", args.llm_url, "--model", args.model, "--max-contexts", str(args.max_contexts),
                       "--limit", str(args.limit), "--output", str(out)]
                if not (args.questions_csv and args.contexts_jsonl):
                    problems.append("personamem 需要 --questions-csv 与 --contexts-jsonl")
            runs.append({"profile": profile, "bench": bench, "command": cmd, "output": str(out), "meta": str(out.with_suffix(".meta.json")),
                         "estimate": estimate(bench, args.limit, args.max_contexts)})
    total = sum(r["estimate"]["total_tokens"] for r in runs)
    compares = []
    for r in runs:
        hist = {"longmemeval": "longmemeval_s_ep_sota_12q.json", "personamem": "personamem_32k_ep_sota_30q.json"}[r["bench"]]
        compares.append(f"python3 benchmarks/compare_results.py benchmarks/results/{hist} {r['output']}")
        if r["profile"] != "p62":
            compares.append(f"python3 benchmarks/compare_results.py {out_root / 'p62' / Path(r['output']).name} {r['output']}   # 同一天、同一数据集的 6.2 等价组为对照")
    return {"schema": "ep.benchmark-plan.v1", "dry_run": not args.execute, "runs": runs, "total_estimated_tokens": total,
            "compare": compares, "problems": problems, "evidence_boundary": EVIDENCE_BOUNDARY.format(n=args.limit)}


def http_ok(url: str, timeout=5) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError):
        return False


def guard(args, plan: dict, *, state_root: Path, health=http_ok) -> list[str]:
    """执行前的硬检查；返回拒绝理由列表（空 = 放行）。"""
    why = list(plan["problems"])
    if args.profile == "all":
        why.append("--execute 一次只跑一个开关组合：被测 API 必须按该组合启动（--profile 不能是 all）")
    elif args.api_started_with != args.profile:
        why.append(f"--api-started-with 必须等于 --profile（{args.profile}）：确认被测 API 是按该组合启动的；启动方式见 --print-api-launch")
    if not args.budget_tokens or args.budget_tokens < plan["total_estimated_tokens"]:
        why.append(f"--budget-tokens 不足：预估 {plan['total_estimated_tokens']:,}，给的是 {args.budget_tokens or 0:,}")
    prod = normalise_url(os.environ.get("EP_PROD_API_URL", PROD_API))
    if normalise_url(args.api_url) == prod and not args.allow_shared_api:
        why.append(f"目标 API 是生产 API（{prod}）：临时 bank 仍会写进生产库。另起独立实例，或显式加 --allow-shared-api（评测 bank 结束即删，但生产库仍会有写入与后台模型调用）")
    bank = main_bank_id(state_root)
    if bank and bank.startswith("bench-"):
        why.append("主 bank id 以 bench- 开头，无法区分评测 bank：停止")
    for r in plan["runs"]:
        if Path(r["output"]).exists():
            why.append(f"输出已存在，不覆盖：{r['output']}")
    if not why and not health(args.api_url):
        why.append(f"目标 API 没有响应 {args.api_url}/health")
    return why


def child_env(profile: str) -> dict:
    env = dict(os.environ)
    env.update(EP_SYNTHETIC_TYPE="eval", EP_BENCH_PROFILE=profile, PYTHONDONTWRITEBYTECODE="1")
    return env


def git_commit() -> str | None:
    try:
        return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def execute(args, plan: dict, runner=subprocess.run) -> list[dict]:
    done = []
    for r in plan["runs"]:
        out = Path(r["output"])
        out.parent.mkdir(parents=True, exist_ok=True)
        started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        code = runner(r["command"], env=child_env(r["profile"])).returncode
        meta = {"schema": "ep.benchmark-meta.v1", "profile": r["profile"], "profile_title": PROFILES[r["profile"]]["title"],
                "api_env": api_env(r["profile"]), "api_url_is_production": normalise_url(args.api_url) == normalise_url(PROD_API),
                "synthetic_type": "eval", "bank_prefixes": ["bench-lme-", "bench-pmem-"], "kept_bank": False,
                "dataset_sha256": {"dataset": sha256_file(args.dataset) if args.dataset else None,
                                   "questions_csv": sha256_file(args.questions_csv) if args.questions_csv else None,
                                   "contexts_jsonl": sha256_file(args.contexts_jsonl) if args.contexts_jsonl else None},
                "repo_commit": git_commit(), "started_at": started, "exit_code": code, "estimate": r["estimate"],
                "evidence_boundary": EVIDENCE_BOUNDARY.format(n=args.limit)}
        Path(r["meta"]).write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        done.append({"output": r["output"], "exit_code": code})
    return done


def render(plan: dict) -> str:
    lines = [("[dry-run] 以下命令不会执行" if plan["dry_run"] else "[execute]") + f"；预估总消耗 {plan['total_estimated_tokens']:,} 词元（估算，见各行来源）", ""]
    for r in plan["runs"]:
        e = r["estimate"]
        lines.append(f"## {r['profile']} · {r['bench']}  ({PROFILES[r['profile']]['title']})")
        lines.append("   被测 API 环境：" + (" ".join(f"{k}={v}" for k, v in api_env(r["profile"]).items()) or "（不设 7.0 开关）"))
        lines.append("   命令：EP_SYNTHETIC_TYPE=eval " + " ".join(f"'{c}'" if " " in c else c for c in r["command"]))
        lines.append(f"   输出：{r['output']}")
        lines.append(f"   预估：{e['total_tokens']:,} 词元（摄取估算 {e['split']['ingest_est']:,} + 读取 {e['split']['read_measured']:,}"
                     + (f" + 其他 {e['split']['other']:,}" if 'other' in e['split'] else "") + f"）；{e['source']}")
    lines += ["", "与历史结果对比（跑完后）："] + [f"   {c}" for c in plan["compare"]]
    if plan["problems"]:
        lines += ["", "缺少参数："] + [f"   {p}" for p in plan["problems"]]
    lines += ["", plan["evidence_boundary"]]
    return "\n".join(lines)


def main(argv=None, runner=subprocess.run, health=http_ok, state_root: Path | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bench", choices=["longmemeval", "personamem", "both"], default="both")
    ap.add_argument("--profile", choices=[*PROFILES, "all"], default="all")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--max-contexts", type=int, default=3)
    ap.add_argument("--dataset", type=Path)
    ap.add_argument("--questions-csv", type=Path)
    ap.add_argument("--contexts-jsonl", type=Path)
    ap.add_argument("--api-url", default="http://127.0.0.1:12110")
    ap.add_argument("--llm-url", default="http://127.0.0.1:12095/v1")
    ap.add_argument("--model", default="gpt-6-luna")
    ap.add_argument("--judge-model", default="qwen3.6-plus")
    ap.add_argument("--out-dir", default=str(HERE / "results" / "7.0"))
    ap.add_argument("--print-api-launch", action="store_true")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--budget-tokens", type=int)
    ap.add_argument("--api-started-with", choices=list(PROFILES))
    ap.add_argument("--allow-shared-api", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.print_api_launch:
        for p in (list(PROFILES) if args.profile == "all" else [args.profile]):
            print(api_launch_text(p) + "\n")
        return 0
    plan = build_plan(args)
    if not args.execute:
        print(json.dumps(plan, ensure_ascii=False, indent=1) if args.json else render(plan))
        return 0 if not plan["problems"] else 2
    state = state_root or Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    why = guard(args, plan, state_root=state, health=health)
    if why:
        print("拒绝执行：\n  " + "\n  ".join(why), file=sys.stderr)
        return 2
    print(render(plan))
    done = execute(args, plan, runner=runner)
    print(json.dumps(done, ensure_ascii=False))
    return 0 if all(d["exit_code"] == 0 for d in done) else 1


if __name__ == "__main__":
    sys.exit(main())
