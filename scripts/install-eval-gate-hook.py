#!/usr/bin/env python3
"""安装 / 卸载记忆评测门禁的 git pre-push 钩子（EP 7.0.0 B9）。

  install-eval-gate-hook.py              只显示会做什么（默认 --dry-run），不写任何文件
  install-eval-gate-hook.py --apply      写入 pre-push 钩子
  install-eval-gate-hook.py --uninstall [--apply]    移除本脚本装的钩子（没有 --apply 只显示）

只装 pre-push，不装 pre-commit。钩子目录取 ``git rev-parse --git-common-dir`` 下的 hooks（若设了
core.hooksPath 则用它）：用 git worktree 建出的所有工作树共享同一份钩子，装一次全部生效；钩子运行时
按"正在推送的那个工作树"去找 scripts/eval-gate.py 和 config/eval-gate.json。

钩子做什么（快速档）：
  * 对这次推送带出的提交，列出改动文件，交给 ``eval-gate.py gate --files …``；
  * 临时配置把 evaluation.sample.size 设 0、repeats 设 1、机械测试清空：只跑锚点题，并按
    known_failing_anchors 名单比对（名单内且基线里也失败的不拦，名单外的锚点题未过才拦）；
  * 只有门禁明确给出 REJECT 才拦住推送；超时、评测服务连不上、门禁脚本或配置缺失、输出读不懂，一律
    放行并打印提示。

环境变量：EP_EVAL_GATE_PYTHON（运行门禁的 Python，默认 python3）、EP_EVAL_GATE_TIMEOUT（秒，默认 180）、
EP_EVAL_GATE_SKIP=1（跳过）。已有不是本脚本装的同名钩子时不覆盖，只提示手工合并。
本脚本只改 git 钩子目录里的 pre-push 一个文件，不调用任何模型。
"""
from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
from pathlib import Path

MARKER = "# ep-eval-gate-hook v1"
HOOK_NAME = "pre-push"

HOOK_SOURCE = r'''#!/usr/bin/env python3
# ep-eval-gate-hook v1 (installed by scripts/install-eval-gate-hook.py; remove with --uninstall)
"""EP 记忆评测门禁 pre-push 快速档：只在门禁明确 REJECT 时拦住推送，其余情况放行并提示。"""
import json
import os
import subprocess
import sys
import tempfile

ZERO = "0" * 40


def note(text):
    print("[记忆评测门禁·pre-push] " + text, file=sys.stderr)


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def changed_files(repo, local_sha, remote_sha):
    names = set()
    if remote_sha != ZERO:
        out = git("diff", "--name-only", "--diff-filter=ACMRD", f"{remote_sha}..{local_sha}", cwd=repo)
        if out.returncode == 0:
            return [n for n in out.stdout.splitlines() if n.strip()]
    out = git("log", "--name-only", "--pretty=format:", local_sha, "--not", "--remotes", cwd=repo)
    if out.returncode == 0:
        names = {n for n in out.stdout.splitlines() if n.strip()}
    return sorted(names)


def main():
    if os.environ.get("EP_EVAL_GATE_SKIP") == "1":
        note("EP_EVAL_GATE_SKIP=1，跳过")
        return 0
    top = git("rev-parse", "--show-toplevel")
    repo = top.stdout.strip() if top.returncode == 0 else ""
    gate = os.path.join(repo, "scripts", "eval-gate.py") if repo else ""
    config_path = os.path.join(repo, "config", "eval-gate.json") if repo else ""
    if not (gate and os.path.isfile(gate) and os.path.isfile(config_path)):
        note("这个工作树里没有 scripts/eval-gate.py 或 config/eval-gate.json，放行")
        return 0
    files = set()
    for line in sys.stdin.read().splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[1] == ZERO:  # 删除分支不检查
            continue
        files.update(changed_files(repo, parts[1], parts[3]))
    if not files:
        return 0
    try:
        config = json.load(open(config_path, encoding="utf-8"))
        evaluation = config.setdefault("evaluation", {})
        sample = evaluation.setdefault("sample", {})
        sample["size"] = 0          # 快速档：不抽 dev 题，只跑 anchor 组
        evaluation["repeats"] = 1
        config.setdefault("mechanical", {})["tests"] = []
    except (OSError, ValueError) as error:
        note(f"门禁配置读不懂（{error}），放行")
        return 0
    timeout = float(os.environ.get("EP_EVAL_GATE_TIMEOUT") or 180)
    python = os.environ.get("EP_EVAL_GATE_PYTHON") or "python3"
    with tempfile.TemporaryDirectory() as tmp:
        fast = os.path.join(tmp, "eval-gate.fast.json")
        with open(fast, "w", encoding="utf-8") as fh:
            json.dump(config, fh, ensure_ascii=False)
        cmd = [python, gate, "--config", fast, "--repo", repo, "--json", "gate", "--files", *sorted(files), "--quiet"]
        try:
            run = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            note(f"评测超过 {timeout:.0f} 秒，放行（可设 EP_EVAL_GATE_TIMEOUT 调整）")
            return 0
        except OSError as error:
            note(f"跑不起来门禁（{error}），放行")
            return 0
    try:
        verdict = json.loads(run.stdout)
    except ValueError:
        verdict = None
    if not isinstance(verdict, dict) or "decision" not in verdict:
        if run.returncode == 0:  # 例如"未触及受保护路径"，门禁只打印了一行文字
            return 0
        tail = (run.stderr or "").strip().splitlines()[-1:] or ["无输出"]
        note(f"门禁没有给出可读的结论（退出码 {run.returncode}：{tail[0][:160]}），可能评测服务连不上，放行")
        return 0
    for warning in verdict.get("warnings") or []:
        note("警告：" + str(warning))
    if verdict["decision"] == "REJECT":
        note("拒绝推送：" + "；".join(str(r) for r in verdict.get("reasons") or []))
        note("确需推送时设 EP_EVAL_GATE_SKIP=1 再推；锚点题长期未过的登记到 config/eval-gate.json 的 known_failing_anchors")
        return 1
    if verdict["decision"] == "INSUFFICIENT":
        note("证据不足，放行：" + "；".join(str(r) for r in verdict.get("reasons") or []))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def hooks_dir(repo: Path) -> Path:
    """共享钩子目录：core.hooksPath 优先，否则 <git-common-dir>/hooks（所有 worktree 共用）。"""
    configured = run_git(repo, "config", "--get", "core.hooksPath")
    if configured.returncode == 0 and configured.stdout.strip():
        path = Path(os.path.expanduser(configured.stdout.strip()))
        return path if path.is_absolute() else Path(run_git(repo, "rev-parse", "--show-toplevel").stdout.strip()) / path
    common = run_git(repo, "rev-parse", "--git-common-dir")
    if common.returncode != 0:
        raise SystemExit(f"{repo} 不在 git 仓库里：{common.stderr.strip()}")
    path = Path(common.stdout.strip())
    if not path.is_absolute():
        path = repo / path
    return path.resolve() / "hooks"


def is_ours(path: Path) -> bool:
    try:
        return MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def plan(repo: Path, uninstall: bool) -> dict:
    target = hooks_dir(repo) / HOOK_NAME
    if uninstall:
        if not target.exists():
            return {"action": "none", "target": target, "why": "没有 pre-push 钩子，无需卸载"}
        if not is_ours(target):
            return {"action": "refuse", "target": target, "why": "现有 pre-push 不是本脚本装的，不动；请手工删除相关行"}
        return {"action": "remove", "target": target, "why": "移除本脚本装的 pre-push"}
    if target.exists() and not is_ours(target):
        return {"action": "refuse", "target": target,
                "why": "已有不是本脚本装的 pre-push，不覆盖；请手工合并：在它里面加一行调用 "
                       f"`python3 {Path(__file__).name} --print-hook` 输出的脚本，或把钩子内容复制进去"}
    if target.exists():
        return {"action": "update", "target": target, "why": "已装过本钩子，按当前版本更新"}
    return {"action": "create", "target": target, "why": "新装 pre-push 钩子"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".", help="仓库或其任一工作树，默认当前目录")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只显示（默认）")
    mode.add_argument("--apply", action="store_true", help="真的写入或移除")
    ap.add_argument("--uninstall", action="store_true", help="移除本脚本装的钩子")
    ap.add_argument("--print-hook", action="store_true", help="只打印钩子内容")
    args = ap.parse_args(argv)
    if args.print_hook:
        sys.stdout.write(HOOK_SOURCE)
        return 0
    repo = Path(args.repo).resolve()
    result = plan(repo, args.uninstall)
    target: Path = result["target"]
    print(f"钩子目录（所有工作树共享）：{target.parent}")
    print(f"目标：{target}\n动作：{result['action']}（{result['why']}）")
    if result["action"] == "refuse":
        return 1
    if result["action"] == "none":
        return 0
    if not args.apply:
        print("这是 dry-run，没有写任何文件；加 --apply 才执行。")
        if not args.uninstall:
            print("装上后：所有用本仓库建的工作树里 git push 都会触发快速档评测（只跑锚点题，需要线上 API 可用）。")
        return 0
    if result["action"] == "remove":
        target.unlink()
        print("已移除。")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(HOOK_SOURCE, encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print("已写入。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
