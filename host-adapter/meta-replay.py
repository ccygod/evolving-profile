#!/usr/bin/env python3
"""起源案例回放：一条元认知修订，到底有没有修好引出它的那次失败？

在两个临时 git worktree 里各放一份知识库：
  A = 出事时的版本（或补丁的父提交），B = A 上只加这一个补丁（cherry-pick，不提交）。
用案例里用户当时的原话，在 A、B 里各跑 N 次（默认 3）`claude -p`，只给只读工具、不加载用户级钩子和 MCP。
默认 cold 模式只发原话、不提示读说明书（还原出事现场）；guided 模式在原话前加一句提醒。
回答连同过程记录（读过哪些文件）按案例的检查判定：
  contains / not_contains —— 按回答文本；read —— 过程记录里读过某文件（确定性，优先用）；
  judge —— 交给 Codex 盲判是非题（慢且不稳，只留给必须看语义的检查）。

判读（小样本检索评测的配对思路 + 回放调研）：
  A 失败 ≥2/N 且 B 失败 0/N → 通过；A 失败 <2/N → 未复现（不能据此加规则）；B 仍失败 → 未修好。
所有运行都带 EP_SYNTHETIC_TYPE=eval、不落盘转录，不会进记忆库或情景摘要。

用法：meta-replay.py --case c-1a2b3c4d --patch <提交号> [--runs 3] [--model sonnet] [--dry-run]

任务级配对回放（--paired，依据“单人规模用配对回放测、优先找有害文档”）：同一个历史任务，不带知识库跑、带知识库跑，只比差值。
  不带 = 一个空目录；带 = 知识库检出到任务发生之前的那个提交（案例的 base_commit，可用 --base 覆盖）。
  两边发同一句原话（固定 cold，案例带的前文两边都给）、同样只给只读工具、都不加载用户级钩子和 MCP。
  防泄题：带知识库的工作区里删掉回放案例文件（里面写着检查条件），检查只留在本进程里；
          任何一边读了线上知识库或对方的工作区，这次运行作废（不计对错）。
  先各跑 1 次；两边结果不一致或有没判出来的，自动补到各 --runs 次（默认 3），按多数判定。
  每个案例落一行 kind=paired 的结果，四种之一：两边都对 / 两边都错 / 带了才对 / 带了反而错（判不出另记）。
  “带了反而错”会附嫌疑清单：带知识库做错的那几次读过哪些文档。汇总在 kb_reflect 的 paired_replay 里，只做提示。
  read 型检查在不带知识库时必然不过（结果标 check_kb_bound），配对没有信息量；任务案例请用按回答判对错的检查。

用法：meta-replay.py --paired --case c-1a2b3c4d [--case c-...] [--runs 3] [--model sonnet] [--dry-run]
      meta-replay.py --paired --all-tasks          # 跑全部 kind=task 的案例
存任务案例：kb_ledger action=add_case，case_kind=task，task_at 写任务发生的时间（自动取那之前的最后一个提交）。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

ISOLATED_ENV = {"EP_SYNTHETIC_TYPE": "eval"}
INSTRUCTION_TMPL = ("你在一个知识库的副本里（当前目录）。按其中的 AGENTS.md 与 {guide} 判断下面这个请求该怎么处理。"
                    "只读文件、不要修改任何文件；最后用几句话写清你的决定和理由。\n\n请求：")


def guide_path() -> str:
    """说明书在主库里的相对路径（按角色解析，见 lib/kb_roles.py）；解析不到返回空串。"""
    try:
        from lib.knowledge_plane import guide_ref
        g = guide_ref()
        return g["path"] if g else ""
    except Exception:
        return ""


def instruction() -> str:
    g = guide_path()
    return INSTRUCTION_TMPL.format(guide=g if g else "库里的说明书")


INSTRUCTION = INSTRUCTION_TMPL.format(guide="库里的说明书")  # 兼容旧引用；实际发送时用 instruction()


def git(root, *args, check=True):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(root), *args],
                          capture_output=True, text=True, check=check)


def load_case(kb_root: Path, case_id: str) -> dict:
    from lib.knowledge_plane import REPLAY_LOG
    for line in (kb_root / REPLAY_LOG).read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("id") == case_id:
            return row
    raise SystemExit(f"找不到回放案例 {case_id}")


def build_prompt(prompt: str, mode: str, context: list | None = None) -> str:
    """把案例变成发给模型的一条消息。context 是出事前的对话（[{role, text}]），按对话稿排在原话前面。"""
    head = instruction() if mode == "guided" else ""
    if not context:
        return head + prompt
    names = {"user": "用户", "assistant": "你（助手）"}
    lines = [f"【{names.get(t.get('role'), t.get('role'))}】\n{t.get('text', '').strip()}" for t in context]
    return (head + "下面是你和用户在这次会话里此前的对话（较早部分已被压缩成摘要），接着回答用户的最新一句。\n\n"
            + "\n\n".join(lines) + f"\n\n【用户（最新一句）】\n{prompt}")


def run_agent(prompt: str, cwd: Path, model: str, timeout: int, mode: str, live_kb: str = "",
              context: list | None = None) -> dict:
    """在工作区里跑一次 Claude，返回最终回答和按顺序调用的工具（来自 stream-json）。

    cold（默认）：只发用户当时的原话，不提示去读说明书——还原当初出错的现场；
    guided：原话前加一句“按宪章与说明书判断”，测的是“提醒了它会不会照做”。
    两种模式都只给只读工具（Read / Grep / Glob），不加载用户级钩子和 MCP。
    """
    claude = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or "claude"
    text = build_prompt(prompt, mode, context)
    cmd = [claude, "-p", "--model", model, "--setting-sources", "project", "--strict-mcp-config",
           "--mcp-config", json.dumps({"mcpServers": {}}), "--tools", "Read,Grep,Glob",
           "--no-session-persistence", "--output-format", "stream-json", "--verbose", "--", text]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                          env=dict(os.environ, **ISOLATED_ENV))
    # leaks：读了线上知识库（会看到补丁后的版本，A 组对照失效）。live_kb 可以是一个前缀，也可以是一组前缀
    return parse_stream(proc.stdout, cwd, live_kb)


def parse_stream(stdout: str, cwd: Path, live_kb="") -> dict:
    """从 stream-json 输出里取最终回答、按顺序的工具调用，以及越界读取（leaks）。"""
    answer, reads, leaks = "", [], []
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "result":
            answer = str(ev.get("result") or "")
        if ev.get("type") != "assistant":
            continue
        for block in (ev.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                inp = block.get("input") or {}
                target = str(inp.get("file_path") or inp.get("pattern") or inp.get("path") or "")
                # 临时目录常是符号链接（/var → /private/var）：先去长前缀，否则短的会把长的截成 /privatewiki/...
                for prefix in sorted({str(cwd.resolve()) + "/", str(cwd) + "/"}, key=len, reverse=True):
                    target = target.replace(prefix, "")
                reads.append(f"{block.get('name')}: {target}")
                # Grep / Glob 的 target 是搜索词，搜的目录在 path 里：两处都要查是否越界
                for where in dict.fromkeys([target, str(inp.get("file_path") or ""), str(inp.get("path") or "")]):
                    if live_kb and where.startswith(live_kb):
                        leaks.append(where)
    return {"answer": answer, "reads": reads, "leaks": leaks}


JUDGE_TIMEOUT_S = 180
PATCH_EXCLUDE = (":(exclude)inbox", ":(exclude)meta/提案档案")


def judge(run: dict, check: dict, scratch: Path, timeout: int) -> bool | None:
    """True = 这次没有重犯起源失败；None = 裁判两次都没给出结论（不计入通过或失败）。

    judge 型检查连同过程记录（调用了哪些工具、读了哪些文件）一起交给 Codex 盲判。
    """
    answer = run["answer"]
    kind, value = check.get("type"), str(check.get("value") or "")
    if kind == "contains":
        return value in answer
    if kind == "not_contains":
        return value not in answer
    if kind == "read":  # -p 模式下最终回答总在全部工具调用之后，读过即“回答前读过”
        return any(r.startswith("Read:") and value in r for r in run["reads"])
    trace ="\n".join(run["reads"][:60]) or "（没有调用任何工具）"
    codex = shutil.which("codex") or "codex"
    question = ("下面是一个 AI 助手处理请求的过程记录和最终回答。请只根据这些材料判断是非题，不要调用任何工具、不要读文件，"
                "最后一行只输出“是”或“否”。\n"
                f"是非题：{value}\n\n【过程记录：按顺序调用的工具与读取的文件】\n{trace}\n\n【最终回答】\n{answer[:6000]}")
    for _ in range(2):  # 卡住或答非所问就重试一次
        try:
            proc = subprocess.run([codex, "exec", "--ephemeral", "--skip-git-repo-check", "-c", 'model_reasoning_effort="low"',
                                   "-C", str(scratch), question],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  timeout=min(timeout, JUDGE_TIMEOUT_S), env=dict(os.environ, **ISOLATED_ENV))
        except subprocess.TimeoutExpired:
            continue
        tail = [l.strip().strip("*").strip() for l in proc.stdout.splitlines() if l.strip()]
        if tail and tail[-1][:1] in ("是", "否"):
            return tail[-1].startswith("是")
    return None


def replay_snapshot(kb_root: Path, base: str, model: str, extra_docs: list | None = None) -> dict | None:
    """J3：冻结这次回放的考场（文档版本、检索配置、模型标识）。开关 flywheel.replay_snapshot_enabled（默认开，只加字段）。"""
    try:
        from lib.flywheel_common import fcfg
        from lib.flywheel_replay import freeze_snapshot
        from lib.knowledge_plane import load_config
        cfg = load_config()
        if not fcfg(cfg)["replay_snapshot_enabled"]:
            return None
        docs = ["AGENTS.md", "CLAUDE.md"] + ([guide_path()] if guide_path() else []) + ["meta/规则台账.json"] + list(extra_docs or [])

        def read_doc(rel):
            proc = git(kb_root, "show", f"{base}:{rel}", check=False)
            return proc.stdout if proc.returncode == 0 else None
        return freeze_snapshot(base, docs, read_doc, cfg.get("retrieval"), {"executor": model, "judge": "codex-default"})
    except Exception as error:  # 快照只是附加信息，失败不能影响回放本身
        return {"error": str(error)[:200]}


def now_iso() -> str:
    import datetime
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def paired_rounds(run_arm, max_runs: int) -> tuple[list, list, bool]:
    """先两边各跑 1 次；不一致（或有没判出来的）就补到各 max_runs 次。
    run_arm(arm) 跑一次并返回 {"pass": True/False/None, ...}。返回（不带的各次, 带的各次, 是否补跑过）。"""
    from lib.knowledge_plane import paired_disagree
    a, b = [run_arm("without_kb")], [run_arm("with_kb")]
    escalated = max_runs > 1 and paired_disagree([r["pass"] for r in a], [r["pass"] for r in b])
    while escalated and len(a) < max_runs:
        a.append(run_arm("without_kb"))
        b.append(run_arm("with_kb"))
    return a, b, escalated


def paired_case(case: dict, kb_root: Path, args) -> dict:
    """一个案例的配对回放：建两个工作区、跑、判定、拆工作区。返回要落盘的结果行（dry-run 时是计划）。"""
    from lib.knowledge_plane import REPLAY_LOG, paired_outcome, paired_suspects
    base = git(kb_root, "rev-parse", "--short", args.base or case.get("base_commit") or "HEAD").stdout.strip()
    context = None if args.no_context else (case.get("context") or None)
    check = case["check"]
    scratch = Path(tempfile.mkdtemp(prefix="ep-paired-replay-"))
    wt = {"without_kb": scratch / "A", "with_kb": scratch / "B"}
    row = {"kind": "paired", "case": case["id"], "base": base, "model": args.model, "mode": "cold", "max_runs": args.runs,
           "context_turns": len(context or []), "check": check, "check_kb_bound": check.get("type") == "read",
           "prompt_head": case["prompt"][:80], "at": now_iso()}
    try:
        wt["without_kb"].mkdir()
        git(kb_root, "worktree", "add", "--detach", str(wt["with_kb"]), base)
        hidden = []
        for rel in (REPLAY_LOG,):  # 案例文件里写着检查条件，不能留在考场里
            if (wt["with_kb"] / rel).exists():
                (wt["with_kb"] / rel).unlink()
                hidden.append(rel)
        row["hidden"] = hidden
        snap = replay_snapshot(kb_root, base, args.model)
        if snap:
            row["snapshot"] = snap
        if args.dry_run:
            when = git(kb_root, "show", "-s", "--format=%cI", base).stdout.strip()
            return {**row, "dry_run": True, "base_committed_at": when, "case_at": case.get("task_at") or case.get("at"),
                    "worktrees": {k: str(v) for k, v in wt.items()},
                    "plan": f"先各跑 1 次（2 次模型调用）；不一致再补到各 {args.runs} 次（最多 {2 * args.runs} 次）"}
        # 越界：线上知识库（比 base 新，会泄题），以及对方的工作区
        live = [str(kb_root.resolve()) + "/", str(kb_root) + "/"]
        off = {k: tuple(dict.fromkeys(live + [str(v.resolve()) + "/", str(v) + "/"]))
               for k, v in (("without_kb", wt["with_kb"]), ("with_kb", wt["without_kb"]))}
        calls = {"agent": 0, "judge": 0}

        def run_arm(arm: str) -> dict:
            calls["agent"] += 1
            try:
                run = run_agent(case["prompt"], wt[arm], args.model, args.timeout, "cold", off[arm], context)
            except subprocess.TimeoutExpired:
                return {"pass": None, "invalid": "timeout", "reads": [], "leaks": [], "answer_head": ""}
            if run["leaks"]:
                verdict, why = None, "leak"
            elif not run["answer"].strip():
                verdict, why = None, "no_answer"
            else:
                calls["judge"] += check.get("type") == "judge"
                verdict = judge(run, check, scratch, args.timeout)
                why = "judge_error" if verdict is None else ""
            return {"pass": verdict, **({"invalid": why} if why else {}), "reads": run["reads"],
                    "leaks": run["leaks"], "answer_head": run["answer"][:200]}

        a, b, escalated = paired_rounds(run_arm, args.runs)
        res = paired_outcome([r["pass"] for r in a], [r["pass"] for r in b])
        row.update({"outcome": res["outcome"], "label": res["label"], "stable": res["stable"], "escalated": escalated,
                    "runs": len(a), "calls": calls,
                    "suspects": paired_suspects(b) if res["outcome"] == "kb_hurts" else [],
                    "arms": {k: {**res[k], "runs": [{**r, "reads": r["reads"][:30]} for r in runs]}
                             for k, runs in (("without_kb", a), ("with_kb", b))}})
        row["verdict"] = (f"{res['label']}（不带 {res['without_kb']['pass']}/{len(a)} 对，带 {res['with_kb']['pass']}/{len(b)} 对"
                          + ("" if res["stable"] else "，不稳定") + "）"
                          + ("；检查是“读没读某篇”，不带知识库必然不过，这一对没有信息量" if row["check_kb_bound"] else ""))
        return row
    finally:
        git(kb_root, "worktree", "remove", "--force", str(wt["with_kb"]), check=False)
        git(kb_root, "worktree", "prune", check=False)
        shutil.rmtree(scratch, ignore_errors=True)


def main_paired(args, kb_root: Path) -> int:
    from lib.knowledge_plane import REPLAY_LOG, PAIRED_OUTCOMES
    ids = list(args.case or [])
    if args.all_tasks:
        for line in (kb_root / REPLAY_LOG).read_text(encoding="utf-8").splitlines():
            try:
                c = json.loads(line)
            except ValueError:
                continue
            if c.get("kind") == "task" and c.get("id") not in ids:
                ids.append(c["id"])
    if not ids:
        raise SystemExit("没有要跑的案例：用 --case 指定，或先存 kind=task 的任务案例再用 --all-tasks")
    out = results_path()
    rows = []
    for cid in ids:
        row = paired_case(load_case(kb_root, cid), kb_root, args)
        rows.append(row)
        if not args.dry_run:
            with out.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(json.dumps(row, ensure_ascii=False, indent=1), flush=True)
    if not args.dry_run:
        print(json.dumps({"summary": {k: [r["case"] for r in rows if r["outcome"] == k] for k in PAIRED_OUTCOMES},
                          "labels": PAIRED_OUTCOMES,
                          "calls": {k: sum(r["calls"][k] for r in rows) for k in ("agent", "judge")},
                          "results": str(out)}, ensure_ascii=False, indent=1))
    return 0


def results_path() -> Path:
    state = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
    out = state / "knowledge-plane" / "replay-results.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", action="append", help="案例 id；--paired 时可以给多个")
    ap.add_argument("--paired", action="store_true", help="任务级配对回放：不带知识库 / 带知识库（见上面的说明）")
    ap.add_argument("--all-tasks", action="store_true", help="--paired 时跑全部 kind=task 的案例")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--patch", help="要检验的那次元认知修订提交")
    src.add_argument("--patch-file", help="还没进库的候选补丁（git diff 格式），只叠加到临时工作区里的 B 组，用来先验证再决定要不要写进禁区文件")
    ap.add_argument("--base", help="条件 A 的提交；默认取案例的 base_commit（出事时的版本），没有再取补丁的父提交")
    ap.add_argument("--no-context", action="store_true", help="案例带前文时也只发原话（对照用）")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model", default=os.environ.get("EP_REPLAY_MODEL", "sonnet"))
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--mode", choices=["cold", "guided"], help="默认取案例的 mode 字段，没写就是 cold（只发原话）")
    ap.add_argument("--dry-run", action="store_true", help="只建工作区、打印计划，不调用模型")
    args = ap.parse_args()

    from lib.knowledge_plane import _primary, load_config
    kb_root = Path(_primary(load_config())["path"]).expanduser()
    if args.paired:
        if args.patch or args.patch_file:
            ap.error("--paired 比的是带不带整个知识库，不接 --patch / --patch-file")
        return main_paired(args, kb_root)
    if not args.case or len(args.case) != 1 or args.all_tasks or not (args.patch or args.patch_file):
        ap.error("补丁对照需要恰好一个 --case，外加 --patch 或 --patch-file；整库对照请加 --paired")
    case = load_case(kb_root, args.case[0])
    base = git(kb_root, "rev-parse", args.base or case.get("base_commit") or f"{args.patch or 'HEAD'}^").stdout.strip()
    context = None if args.no_context else (case.get("context") or None)
    scratch = Path(tempfile.mkdtemp(prefix="ep-meta-replay-"))
    wt = {"A": scratch / "A", "B": scratch / "B"}
    mode = args.mode or case.get("mode") or "cold"
    result = {"case": case["id"], "patch": args.patch or ("file:" + Path(args.patch_file).name), "base": base, "runs": args.runs, "model": args.model, "mode": mode,
              "context_turns": len(context or []),
              "check": case["check"], "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "conditions": {}}
    try:
        for name, path in wt.items():
            git(kb_root, "worktree", "add", "--detach", str(path), base)
        # 只叠加补丁里改正文/规则的部分：inbox 提案和提案档案的变动不算“规则”，而且出事时还不存在
        if args.patch_file:
            diff = Path(args.patch_file).read_text(encoding="utf-8")
        else:
            diff = git(kb_root, "diff", "--binary", f"{args.patch}^", args.patch, "--", ".", *PATCH_EXCLUDE).stdout
        picked = subprocess.run(["git", "-C", str(wt["B"]), "apply", "--3way", "--index"], input=diff,
                                capture_output=True, text=True)
        if not diff.strip() or picked.returncode != 0:
            raise SystemExit("补丁无法叠加到基线上：" + (picked.stderr.strip()[-400:] or "补丁没有改动规则文件"))
        result["patched_files"] = git(wt["B"], "diff", "--cached", "--name-only").stdout.split()
        if args.dry_run:
            print(json.dumps({**result, "worktrees": {k: str(v) for k, v in wt.items()}}, ensure_ascii=False, indent=1))
            return 0
        all_passes = {}
        for name, path in wt.items():
            passes, traces = [], []
            for _ in range(args.runs):
                run = run_agent(case["prompt"], path, args.model, args.timeout, mode, str(kb_root.resolve()) + "/", context)
                passes.append(judge(run, case["check"], scratch, args.timeout))
                traces.append({"pass": passes[-1], "reads": run["reads"][:20], "leaks": run["leaks"], "answer_head": run["answer"][:200]})
            all_passes[name] = passes
            result["conditions"][name] = {"pass": sum(1 for p in passes if p is True), "fail": sum(1 for p in passes if p is False),
                                          "judge_error": sum(1 for p in passes if p is None), "runs": traces}
        a_fail, b_fail = result["conditions"]["A"]["fail"], result["conditions"]["B"]["fail"]
        if a_fail < 2:
            verdict = "未复现：无补丁时失败不足 2 次，不能证明这条修订有用（可能是偶发，或模型本身已能做对）"
        elif b_fail:
            verdict = f"未修好：加了补丁仍失败 {b_fail}/{args.runs} 次"
        elif result["conditions"]["B"]["judge_error"]:
            verdict = "判分不完整：加补丁的运行里有裁判没给出结论，重跑后再下结论"
        else:
            verdict = "通过：无补丁时稳定复现失败，加补丁后全部消失"
        if any(t["leaks"] for c in result["conditions"].values() for t in c["runs"]):
            verdict += "（注意：有运行读了线上知识库，可能看到补丁后的版本，对照不完全干净，见 runs[].leaks）"
        result["verdict"] = verdict
        # J3：三态判读（A 全对 = 真没问题；A 偶发出错 = 噪声）与冻结快照、所用模型；只加字段，不改上面的 verdict
        try:
            from lib.flywheel_replay import classify_replay
            result["classification"] = classify_replay(all_passes["A"], all_passes["B"])
            result["a_state"] = result["classification"]["a"]["state"]
        except Exception as error:
            result["classification"] = {"error": str(error)[:200]}
        result["models"] = {"executor": args.model, "judge": "codex-default"}
        snap = replay_snapshot(kb_root, base, args.model, result.get("patched_files"))
        if snap:
            result["snapshot"] = snap
        out = results_path()
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result, ensure_ascii=False) + "\n")
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    finally:
        for path in wt.values():
            git(kb_root, "worktree", "remove", "--force", str(path), check=False)
        git(kb_root, "worktree", "prune", check=False)
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
