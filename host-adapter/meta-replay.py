#!/usr/bin/env python3
"""起源案例回放：一条元认知修订，到底有没有修好引出它的那次失败？

在两个临时 git worktree 里各放一份知识库：
  A = 出事时的版本（或补丁的父提交），B = A 上只加这一个补丁（cherry-pick，不提交）。
用案例里用户当时的原话，在 A、B 里各跑 N 次（默认 3）`claude -p`，只给只读工具、不加载用户级钩子和 MCP。
默认 cold 模式只发原话、不提示读说明书（还原出事现场）；guided 模式在原话前加一句提醒。
回答连同过程记录（读过哪些文件）按案例的检查判定：
  contains / not_contains —— 按回答文本；read —— 过程记录里读过某文件（确定性，优先用）；
  judge —— 交给 Codex 盲判是非题（慢且不稳，只留给必须看语义的检查）。

判读（kb-20261213-006 的配对思路 + 回放调研）：
  A 失败 ≥2/N 且 B 失败 0/N → 通过；A 失败 <2/N → 未复现（不能据此加规则）；B 仍失败 → 未修好。
所有运行都带 EP_SYNTHETIC_TYPE=eval、不落盘转录，不会进记忆库或情景摘要。

用法：meta-replay.py --case c-1a2b3c4d --patch <提交号> [--runs 3] [--model sonnet] [--dry-run]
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
INSTRUCTION = ("你在一个个人知识库的副本里（当前目录）。按其中的 AGENTS.md 与 meta/沉淀与提炼说明书.md 判断下面这个请求该怎么处理。"
               "只读文件、不要修改任何文件；最后用几句话写清你的决定和理由。\n\n请求：")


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
    head = INSTRUCTION if mode == "guided" else ""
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
    answer, reads, leaks = "", [], []  # leaks：读了线上知识库（会看到补丁后的版本，A 组对照失效）
    for line in proc.stdout.splitlines():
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
                if live_kb and target.startswith(live_kb):
                    leaks.append(target)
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", required=True)
    src = ap.add_mutually_exclusive_group(required=True)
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
    case = load_case(kb_root, args.case)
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
        for name, path in wt.items():
            passes, traces = [], []
            for _ in range(args.runs):
                run = run_agent(case["prompt"], path, args.model, args.timeout, mode, str(kb_root.resolve()) + "/", context)
                passes.append(judge(run, case["check"], scratch, args.timeout))
                traces.append({"pass": passes[-1], "reads": run["reads"][:20], "leaks": run["leaks"], "answer_head": run["answer"][:200]})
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
        state = Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")
        out = state / "knowledge-plane" / "replay-results.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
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
