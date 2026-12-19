#!/usr/bin/env python3
"""记忆侧变更硬门禁（EP 7.0.0 M1 B9）。

会影响记忆行为的变更（检索配置、注入模板与契约、记忆使用说明等，清单见 config/eval-gate.json）
合入前必须过记忆评测；机械检查（题库校验、锚点题全过、指定测试通过）一票否决。

  eval-gate.py compare 变更前.json 变更后.json     给两个评测结果文件，直接裁决
  eval-gate.py run [--baseline 文件]                对当前工作区跑 anchor 组 + 固定小抽样，再与基线比较
  eval-gate.py run --full [--baseline 文件] [--repeats N]   发版模式：题库里每一组、每一题都跑（不抽样），再与指定基线比较
  eval-gate.py gate --staged | --files a b ...       先看是否触及受保护路径：没触及直接放行，触及就 run
  eval-gate.py paths --staged | --files a b ...      只列出触及的受保护路径

结论三态：ALLOW（放行）/ REJECT（拒绝）/ INSUFFICIENT（证据不足）。
证据不足默认"不阻断但打印警告"，配置 insufficient_evidence 改成 "block" 则拒绝；锚点题失败永远拒绝。
退出码：0 放行（含证据不足但策略为 warn），1 拒绝（含证据不足且策略为 block），2 用法或环境错误。
门禁默认只跑 anchor 组加固定小抽样（约 1 分钟量级）；全量评测留给手动与夜间（memory-eval.py run）。
不调用任何模型接口；评测本身的读路径与 memory-eval.py 相同。
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ALLOW, REJECT, INSUFFICIENT = "ALLOW", "REJECT", "INSUFFICIENT"
DEFAULT_CONFIG = {
    "protected_paths": [],
    "ignore_paths": [],
    "evaluation": {"groups": ["anchor"], "sample": {"groups": ["dev"], "size": 8, "seed": "ep-eval-gate-v1"},
                   "repeats": 3, "baseline_label_prefer": "baseline", "allow_read_errors": 0},
    "mechanical": {"require_valid_bank": True, "require_anchor_questions": True, "tests": []},
    "insufficient_evidence": "warn",
    # 已知长期未过的锚点题：[{"id": "题号", "registered": "YYYY-MM-DD", "reason": "原因"}]。
    # 仅当"上一次基线里它就是失败"时才不拦；名单外的锚点题未过照拦（新回归）。
    "known_failing_anchors": [],
    "known_failing_anchors_max": 5,
}


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


# ---------------------------------------------------------------- 配置与路径

def find_config(explicit: str | None, repo: Path | None) -> Path | None:
    candidates = [Path(explicit)] if explicit else []
    if repo:
        candidates.append(repo / "config" / "eval-gate.json")
    candidates += [HERE.parent / "config" / "eval-gate.json", state_root() / "runtime" / "config" / "eval-gate.json"]
    return next((c for c in candidates if c.is_file()), None)


def load_config(path: Path | None) -> dict:
    data = json.loads(path.read_text(encoding="utf-8")) if path else {}
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key].update(value)
        else:
            config[key] = value
    if config["insufficient_evidence"] not in ("warn", "block"):
        raise ValueError("insufficient_evidence 只能是 warn 或 block")
    validate_known_failing(config)
    return config


def validate_known_failing(config: dict) -> None:
    """名单必须带登记日期与原因，且不得超过上限，防止它变成垃圾桶。"""
    entries = config.get("known_failing_anchors") or []
    limit = config.get("known_failing_anchors_max", 5)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError("known_failing_anchors_max 必须是非负整数")
    if not isinstance(entries, list):
        raise ValueError("known_failing_anchors 必须是列表")
    if len(entries) > limit:
        raise ValueError(f"known_failing_anchors 有 {len(entries)} 项，超过上限 {limit}：先修题或移除已通过的，不要把名单当垃圾桶")
    seen = set()
    for item in entries:
        if not isinstance(item, dict) or not str(item.get("id") or "").strip():
            raise ValueError("known_failing_anchors 每项必须是带 id 的对象")
        qid = str(item["id"]).strip()
        if qid in seen:
            raise ValueError(f"known_failing_anchors 里 {qid} 重复")
        seen.add(qid)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(item.get("registered") or "")):
            raise ValueError(f"known_failing_anchors[{qid}] 缺登记日期 registered（YYYY-MM-DD）")
        if not str(item.get("reason") or "").strip():
            raise ValueError(f"known_failing_anchors[{qid}] 缺原因 reason")


def _failed_anchor_ids(result: dict | None) -> set:
    """一份评测结果里未过的锚点题：summary.anchors_failed，加上 group=anchor 且 outcome 为 False 的题。"""
    if not result:
        return set()
    failed = set((result.get("summary") or {}).get("anchors_failed") or [])
    failed |= {q["id"] for q in result.get("questions") or [] if q.get("group") == "anchor" and q.get("outcome") is False}
    return failed


def protected_hits(files, config: dict) -> list[str]:
    hits = []
    for name in files:
        rel = str(name).replace("\\", "/").removeprefix("./")
        if any(fnmatch.fnmatch(rel, pat) for pat in config.get("ignore_paths") or []):
            continue
        if any(fnmatch.fnmatch(rel, pat) for pat in config.get("protected_paths") or []):
            hits.append(rel)
    return hits


def staged_files(repo: Path) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--name-only", "--diff-filter=ACMRD"],
                         capture_output=True, text=True, check=True)
    return [line for line in out.stdout.splitlines() if line.strip()]


def repo_root(start: Path | None = None) -> Path | None:
    try:
        out = subprocess.run(["git", "-C", str(start or Path.cwd()), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


def host_adapter_dir(repo: Path | None) -> Path:
    """评测要跑"当前工作区"的读路径代码：优先仓库里的 host-adapter，其次运行目录。"""
    for candidate in (os.environ.get("EVOLVING_PROFILE_HOST_ADAPTER"), repo / "host-adapter" if repo else None,
                      HERE.parent / "host-adapter", state_root() / "runtime" / "host-adapter"):
        if candidate and (Path(candidate) / "lib" / "memory_eval.py").is_file():
            return Path(candidate)
    raise RuntimeError("找不到 host-adapter/lib/memory_eval.py")


def memory_eval_module(repo: Path | None):
    adapter = host_adapter_dir(repo)
    if str(adapter) not in sys.path:
        sys.path.insert(0, str(adapter))
    from lib import memory_eval  # noqa: E402
    return memory_eval


# ---------------------------------------------------------------- 选题

def fixed_sample(questions: list[dict], *, groups, size: int, seed: str) -> list[dict]:
    """按 (seed, 题号) 的哈希排序取前 size 题：题库增删不会让已选的题大面积漂移。"""
    pool = [q for q in questions if q.get("group") in set(groups or [])]
    pool.sort(key=lambda q: hashlib.sha256(f"{seed}:{q['id']}".encode()).hexdigest())
    return pool[:max(0, int(size))]


def full_evaluation(evaluation: dict, questions: list[dict], repeats: int | None = None) -> dict:
    """发版模式：题库里出现过的每一组、每一题都跑，不抽样；重复次数沿用配置，可用 repeats 覆盖。"""
    out = {**evaluation, "groups": sorted({q.get("group") for q in questions if q.get("group")}),
           "sample": {"groups": [], "size": 0, "seed": ""}}
    if repeats:
        out["repeats"] = int(repeats)
    return out


def select_gate_questions(questions: list[dict], evaluation: dict) -> list[dict]:
    chosen = [q for q in questions if q.get("group") in set(evaluation.get("groups") or [])]
    sample = evaluation.get("sample") or {}
    seen = {q["id"] for q in chosen}
    for q in fixed_sample(questions, groups=sample.get("groups"), size=sample.get("size", 0), seed=sample.get("seed", "")):
        if q["id"] not in seen:
            chosen.append(q)
            seen.add(q["id"])
    return chosen


# ---------------------------------------------------------------- 裁决

def _outcomes(result: dict) -> dict:
    return {q["id"]: q.get("outcome") for q in result.get("questions") or []}


def decide(before: dict | None, after: dict, *, config: dict, mechanical: list[dict] | None = None,
           compare=None) -> dict:
    """三态裁决。机械检查任一失败或变更后锚点题失败 → REJECT；回归显著 → REJECT；
    没有改坏 → ALLOW；基线缺失、读路径报错、改坏但不显著、锚点判不出 → INSUFFICIENT。"""
    reasons, warnings = [], []
    mechanical = list(mechanical or [])
    summary = after.get("summary") or {}
    failed_checks = [m for m in mechanical if m.get("status") == "fail"]
    if failed_checks:
        reasons += [f"机械检查失败：{m['name']}" for m in failed_checks]
    known = {str(k["id"]).strip(): k for k in (config.get("known_failing_anchors") or [])}
    baseline_failed = _failed_anchor_ids(before)
    new_failures, tolerated = [], []
    for qid in summary.get("anchors_failed") or []:
        # 只有上一次基线里它就是失败才算"已知失败"；基线缺失或基线里它是通过的，都按新回归拦
        (tolerated if qid in known and qid in baseline_failed else new_failures).append(qid)
    if new_failures:
        reasons.append("锚点题未过：" + "、".join(new_failures))
    for qid in tolerated:
        k = known[qid]
        warnings.append(f"已知失败锚点 {qid} 仍未过，不拦（登记于 {k['registered']}：{k['reason']}）")
    outcomes_after = _outcomes(after)
    for qid, k in known.items():
        if outcomes_after.get(qid) is True:
            warnings.append(f"已知失败锚点 {qid} 本次已通过，可从 known_failing_anchors 名单移除；移除前它再失败不拦，移除后再失败按回归拦")
    if reasons:
        return _verdict(REJECT, reasons, warnings, config, mechanical=mechanical)

    insufficient = []
    if summary.get("anchors_unverified"):
        insufficient.append("锚点题判不出：" + "、".join(summary["anchors_unverified"]))
    errors = ((summary.get("matrix") or {}).get("errors")) or 0
    if errors > int((config.get("evaluation") or {}).get("allow_read_errors", 0)):
        insufficient.append(f"读路径出错 {errors} 题")
    via_eq = [qid for qid in ((summary.get("points") or {}).get("via_equivalent") or [])
              if any(q.get("id") == qid and q.get("group") == "anchor" for q in after.get("questions") or [])]
    if via_eq:
        warnings.append("锚点题靠等价出处判对（见旁挂文件登记的理由）：" + "、".join(via_eq))
    if summary.get("trap_alarms"):
        warnings.append("陷阱题被答对（可能泄题）：" + "、".join(summary["trap_alarms"]))
    comparison = None
    if before is None:
        insufficient.append("没有可比的基线结果")
    else:
        comparison = compare(before, after) if compare else None
        if comparison is None:
            insufficient.append("比较函数不可用")
        else:
            if not comparison.get("same_version", True):
                warnings.append("基线与本次的题库或配置版本不同，比较只按共同题目配对")
            if comparison.get("paired", 0) == 0:
                insufficient.append("与基线没有可配对的题")
            elif comparison["decision"] == "fail":
                return _verdict(REJECT, [f"相对基线回归：改坏 {len(comparison['broken'])} 题（{'、'.join(comparison['broken'][:10])}）"],
                                warnings, config, mechanical=mechanical, comparison=comparison)
            elif comparison.get("broken"):
                insufficient.append(f"改坏 {len(comparison['broken'])} 题但不显著")
    if insufficient:
        return _verdict(INSUFFICIENT, insufficient, warnings, config, mechanical=mechanical, comparison=comparison)
    return _verdict(ALLOW, ["没有改坏的题，机械检查全过"], warnings, config, mechanical=mechanical, comparison=comparison)


def _verdict(decision, reasons, warnings, config, *, mechanical=None, comparison=None) -> dict:
    block = decision == REJECT or (decision == INSUFFICIENT and config.get("insufficient_evidence") == "block")
    if decision == INSUFFICIENT and not block:
        warnings = list(warnings) + ["证据不足，按配置不阻断（insufficient_evidence=warn）"]
    slim = None
    if comparison:
        slim = {k: comparison.get(k) for k in ("paired", "fixed", "broken", "decision", "same_version", "by_group")}
    return {"decision": decision, "blocked": block, "exit_code": 1 if block else 0, "reasons": reasons,
            "warnings": warnings, "mechanical": mechanical or [], "comparison": slim}


# ---------------------------------------------------------------- 机械检查

def run_tests(tests: list[dict], repo: Path | None, *, python: str | None = None, runner=None) -> list[dict]:
    out = []
    for spec in tests or []:
        rel = spec.get("path")
        target = (repo / rel) if repo and rel else None
        if not target or not target.exists():
            out.append({"name": f"测试 {rel}", "status": "skipped", "detail": "当前布局里没有这个测试文件"})
            continue
        cmd = spec.get("cmd") or [python or sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(target)]
        if runner:
            code = runner(cmd, repo)
        else:
            code = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=spec.get("timeout", 600)).returncode
        out.append({"name": f"测试 {rel}", "status": "pass" if code == 0 else "fail", "exit_code": code})
    return out


def bank_checks(problems: list, questions: list[dict], chosen: list[dict], mech_cfg: dict) -> list[dict]:
    out = []
    if mech_cfg.get("require_valid_bank", True):
        out.append({"name": "题库校验", "status": "fail" if problems else "pass", "detail": f"不合格 {len(problems)} 题"})
    if mech_cfg.get("require_anchor_questions", True):
        anchors = [q for q in chosen if q.get("group") == "anchor"]
        out.append({"name": "锚点题存在", "status": "pass" if anchors else "fail", "detail": f"锚点题 {len(anchors)} 道"})
    return out


def equivalents_check(me, bank: Path) -> list[dict]:
    """题库同目录有等价出处旁挂文件（WP-804）时校验它；没有文件时不加任何检查项，门禁与之前一致。"""
    try:
        path = me.resolve_equivalents(None, bank)
    except FileNotFoundError as error:
        return [{"name": "等价出处旁挂文件", "status": "fail", "detail": str(error)}]
    if not path:
        return []
    entries, problems = me.load_equivalents(path)
    return [{"name": "等价出处旁挂文件", "status": "fail" if problems else "pass",
             "detail": f"{path.name}：合格 {len(entries)} 条，不合格 {len(problems)} 条"}]


# ---------------------------------------------------------------- 基线

def find_baseline(results_dir: Path, ids, prefer_label: str | None = None, exclude: str | None = None) -> tuple[dict | None, str | None]:
    """最近一次覆盖到这些题的 run 结果；有 label 含 prefer_label 的优先。"""
    wanted = set(ids)
    files = sorted((p for p in results_dir.glob("*.json") if p.is_file() and p.name != exclude), reverse=True)
    fallback = None
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("kind") != "run" or not wanted & set(_outcomes(data)):
            continue
        if prefer_label and prefer_label in str(data.get("label") or ""):
            return data, path.name
        fallback = fallback or (data, path.name)
    return fallback if fallback else (None, None)


# ---------------------------------------------------------------- 命令

def cmd_run(args, config, repo) -> dict:
    me = memory_eval_module(repo)
    bank = Path(args.bank) if args.bank else me.default_bank_path()
    results_dir = Path(args.results_dir) if args.results_dir else me.default_results_dir()
    gate_dir = Path(args.gate_dir) if args.gate_dir else results_dir.parent / "gate-results"
    if not bank.is_file():  # 没有题库是环境问题，不是这次变更的错：按"证据不足"处理（策略决定是否阻断）
        return _verdict(INSUFFICIENT, [f"题库不存在：{bank.name}"], [], config)
    questions, problems = me.load_bank(bank)
    evaluation = config["evaluation"]
    if getattr(args, "full", False):
        evaluation = full_evaluation(evaluation, questions, getattr(args, "repeats", None))
    chosen = select_gate_questions(questions, evaluation)
    mechanical = bank_checks(problems, questions, chosen, config["mechanical"])
    mechanical += equivalents_check(me, bank)
    mechanical += run_tests(config["mechanical"].get("tests"), repo)
    if any(m["status"] == "fail" for m in mechanical):  # 一票否决，不必再跑评测
        return decide(None, {"summary": {}}, config=config, mechanical=mechanical)
    if args.baseline:
        before = me.load_result(args.baseline, results_dir)
    else:
        before, _ = find_baseline(results_dir, [q["id"] for q in chosen], evaluation.get("baseline_label_prefer"))
    env = me.LiveEnvironment(k=me.DEFAULT_BASELINE_K)
    try:
        after = me.evaluate(chosen, env.readers(), bank_path=bank, results_dir=gate_dir, baseline=None,
                            repeats=int(evaluation.get("repeats", 3)), label="eval-gate", source_aliases=env.source_aliases,
                            use_previous=False, progress=None if args.quiet else (lambda line: print(line, file=sys.stderr)))
    finally:
        env.close()
    verdict = decide(before, after, config=config, mechanical=mechanical, compare=me.compare_results)
    verdict["after_file"] = after.get("file")
    verdict["questions"] = len(chosen)
    return verdict


def _files(args, repo) -> list[str]:
    if getattr(args, "files", None):
        return list(args.files)
    if getattr(args, "staged", False):
        if not repo:
            raise SystemExit("不在 git 仓库里，无法读取暂存区")
        return staged_files(repo)
    return []


def _print(verdict: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(verdict, ensure_ascii=False, indent=1))
        return
    label = {"ALLOW": "放行", "REJECT": "拒绝", "INSUFFICIENT": "证据不足"}[verdict["decision"]]
    print(f"[记忆评测门禁] {label}（{verdict['decision']}）")
    for r in verdict["reasons"]:
        print("  - " + r)
    for w in verdict["warnings"]:
        print("  警告：" + w, file=sys.stderr)
    if verdict.get("protected_hits"):
        print("  触及的受保护路径：" + "、".join(verdict["protected_hits"]))


def main(argv=None, *, run_impl=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--repo", help="仓库根，默认按当前目录推断")
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compare")
    c.add_argument("before")
    c.add_argument("after")
    for name in ("run", "gate", "paths"):
        p = sub.add_parser(name)
        if name in ("gate", "paths"):
            p.add_argument("--staged", action="store_true")
            p.add_argument("--files", nargs="*")
        if name in ("run", "gate"):
            p.add_argument("--bank")
            p.add_argument("--results-dir")
            p.add_argument("--gate-dir")
            p.add_argument("--baseline")
            p.add_argument("--quiet", action="store_true")
            p.add_argument("--full", action="store_true", help="发版模式：跑全部题组与全部题目，不抽样")
            p.add_argument("--repeats", type=int, help="覆盖每题重复次数（默认取配置）")
    args = ap.parse_args(argv)
    repo = Path(args.repo) if args.repo else repo_root()
    try:
        config = load_config(find_config(args.config, repo))
    except (OSError, ValueError) as error:
        print(f"门禁配置不可用：{error}", file=sys.stderr)
        return 2

    if args.cmd == "compare":
        before = json.loads(Path(args.before).read_text(encoding="utf-8"))
        after = json.loads(Path(args.after).read_text(encoding="utf-8"))
        try:
            compare = memory_eval_module(repo).compare_results
        except Exception:
            compare = None
        verdict = decide(before, after, config=config, compare=compare)
        _print(verdict, args.json)
        return verdict["exit_code"]

    if args.cmd == "paths":
        hits = protected_hits(_files(args, repo), config)
        print("\n".join(hits) if hits else "（未触及受保护路径）")
        return 0

    if args.cmd == "gate":
        hits = protected_hits(_files(args, repo), config)
        if not hits:
            print("[记忆评测门禁] 未触及受保护路径，放行（未跑评测）")
            return 0
        verdict = (run_impl or cmd_run)(args, config, repo)
        verdict["protected_hits"] = hits
        _print(verdict, args.json)
        return verdict["exit_code"]

    verdict = (run_impl or cmd_run)(args, config, repo)
    _print(verdict, args.json)
    return verdict["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
