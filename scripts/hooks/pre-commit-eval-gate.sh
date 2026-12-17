#!/bin/sh
# EP 记忆侧变更硬门禁：git pre-commit / pre-merge-commit 钩子样例（EP 7.0.0 M1 B9）。
#
# 作用：提交（或合并提交）触及 config/eval-gate.json 里 protected_paths 的文件时，
# 调用 scripts/eval-gate.py gate --staged：跑锚点题 + 固定小抽样并与基线比较，
# 机械检查失败、锚点题失败或显著回归就拒绝提交；没触及受保护路径则直接放行、不跑评测。
#
# 本脚本只是样例，不会自动安装。需要时由你自己在目标仓库里安装，例如：
#   cp scripts/hooks/pre-commit-eval-gate.sh .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
#   cp scripts/hooks/pre-commit-eval-gate.sh .git/hooks/pre-merge-commit && chmod +x .git/hooks/pre-merge-commit
# 卸载：
#   rm -f "$(git rev-parse --git-common-dir)/hooks/pre-commit" "$(git rev-parse --git-common-dir)/hooks/pre-merge-commit"
#   （若设过 core.hooksPath，则删该目录下的同名文件）
#
# 注意（共享）：钩子目录属于主仓库的 .git（git rev-parse --git-common-dir），用 git worktree 建出的所有工作树共享同一个
# hooks 目录。装一次，所有工作树里的提交都会触发；并行有多个工作树在提交时先别装，或接受它们都会跑评测
# （约 1 分钟、需要线上 API 可用）。安装请用上面的 --git-common-dir 路径，而不是某个工作树里的 .git 文件。
#
# 生效范围：钩子只对受保护路径生效——提交没触及 config/eval-gate.json 的 protected_paths 就秒过、不跑评测。
# protected_paths 与 ignore_paths 都可在该配置里增删（支持 * 通配，路径相对仓库根）；每个工作树读的是它自己检出的
# config/eval-gate.json。查看某些文件是否受保护：
#   python3 scripts/eval-gate.py paths --files host-adapter/recall.py
# 已知长期未过的锚点题登记在同一配置的 known_failing_anchors（带登记日期与原因，上限 known_failing_anchors_max），
# 只在上一次基线里它就是失败时不拦；名单外的锚点题未过照拦。
#
# 可用的环境变量：
#   EP_EVAL_GATE_PYTHON  运行门禁的 Python（默认 python3；评测要能导入 host-adapter 的依赖，
#                        通常指向 EP 的测试虚拟环境里的 python）
#   EP_EVAL_GATE_ARGS    追加给 eval-gate.py 的参数，例如 "--json"
# 说明：评测跑的是工作区里的代码（含未暂存的改动）；证据不足时默认只警告不阻断，
# 改 config/eval-gate.json 的 insufficient_evidence 为 "block" 可改成阻断。
set -eu

REPO=$(git rev-parse --show-toplevel)
GATE="$REPO/scripts/eval-gate.py"
PY=${EP_EVAL_GATE_PYTHON:-python3}

if [ ! -f "$GATE" ]; then
  echo "[记忆评测门禁] 找不到 $GATE，跳过（这个仓库不是 EP 源码仓？）" >&2
  exit 0
fi

# shellcheck disable=SC2086
exec "$PY" "$GATE" --repo "$REPO" ${EP_EVAL_GATE_ARGS:-} gate --staged --quiet
