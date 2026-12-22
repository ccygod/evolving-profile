"""EP 7.0 新增状态的单一清单：备份、受保护路径、保留策略和发版检查都读这一份。

所有路径都是相对状态目录（默认 ~/.evolving-profile）的相对路径。新增 7.0 状态时只改这里，
备份（backup-data-sidecars.py）、受保护路径（ep-health-watch.py）、保留（ep-trace-lifecycle.py）
和备份覆盖检查（release-check.py）会一起跟上；test_ep7_state_paths.py 校验它们的口径一致。

只有数据，没有副作用：本模块不读写文件系统（除 existing_ep7_paths 只读检查存在性）。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# ---------------------------------------------------------------- 备份：单个文件（相对状态目录）
# .sqlite/.sqlite3 走 SQLite 在线备份，.json/.jsonl 走稳定副本（jsonl 只取完整行前缀）。
BACKUP_FILES = (
    # B 尺子与信号：题库（含个人信息，只进加密备份）、效用闭环
    "eval/memory-golden/golden.jsonl",
    "eval/memory-golden/process-memory-candidates.jsonl",
    "eval/outcome-signals/signals.sqlite",
    "eval/utility/credits.sqlite",
    "eval/utility/router-shadow.jsonl",
    "eval/utility/arbiter-labels.jsonl",
    # J 机制登记的验证与休眠状态
    "mechanisms/verification.json",
    "mechanisms/dormant.json",
    # 机制退役：已对强档关掉的机制与变更记录（撤销与追查的依据）
    "mechanisms/retired.json",
    "mechanisms/changes.jsonl",
    # I 知识库治理层新增账本（合并/取代账本、提案检查、复核记录、矛盾扫描）
    "knowledge-plane/merge-ledger.jsonl",
    "knowledge-plane/proposal-checks.jsonl",
    "knowledge-plane/doc-reviews.jsonl",
    "knowledge-plane/contradictions.jsonl",
    # F 偏好评审队列与续跑缓存（缓存里是已花过模型费用的评审结论）
    "guidance-v1/preference-review-queue.json",
    "guidance-v1/publication-review-cache.json",
    # 过程记忆的增量写：日志里是最近尚未压实的记录（只在这里，records.json 里还没有），必须和基线一起备份
    "process-memory/records.journal.jsonl",
    "process-memory/records.untrusted.json",        # 信任分流的非可信分区
    "process-memory/records.distill-gate.jsonl",    # 提炼门槛裁决留痕
    "process-memory/records.staging.jsonl",         # 暂存写入日志（可选路径，没开时不存在）
    # 前瞻意图（默认的文件存储）
    "process-memory/error-fixes.jsonl",             # 报错与修法的配对账本（只在这里，不进过程记忆）
    "host-integrations/personal-records.json",      # 个人记录（唯一一份）
    "intents/forward-intents.jsonl",
    # 偏好冲突落地的回执（回退要用）
    "guidance-v1/preference-conflicts/decisions.jsonl",
    # 合成会话登记（评测与探针会话的标记，召回统计据此排除）
    "audit/synthetic-sessions.jsonl",
    # 主动提醒的决策日志（影子期评估的依据，只追加）
    "proactive/decisions.jsonl",
    # 知识库自动复盘：每次运行的记录与状态（控制台展示与撤销的依据）
    "knowledge-plane/auto-reflect-runs.jsonl",
    "knowledge-plane/auto-reflect-state.json",
    # 人工体检：夜间对照的人工配对标注（裁判校准用，只追加）
    "eval/utility/human-labels.jsonl",
)

# 由别处的备份清单负责、这里不重复登记的 7.0 相关文件（覆盖检查据此不误报）
BACKED_UP_ELSEWHERE = (
    "process-memory/records.json",   # backup-data-sidecars.py 的 FILES：过程记忆基线
)

# ---------------------------------------------------------------- 备份：目录树（目录 -> 允许的后缀）
BACKUP_TREES = {
    "summaries": {".md"},                                      # 会话、日、周、项目纪要正文（库里只有路径和哈希）
    "eval/utility/nightly": {".json", ".jsonl"},               # 夜间对照的运行记录与状态
    "eval/utility/mechanisms": {".json", ".jsonl"},            # 逐个关掉机制的夜间对比：运行记录与状态
    "eval/memory-golden/results": {".json", ".jsonl"},        # 评测结果，保留全部
    "eval/utility/replay": {".json", ".jsonl"},                # 配对重放结果
    "audit/turn-traces": {".jsonl", ".gz"},                    # 只追加的轮次轨迹（含压缩归档）
    "audit/mechanism-fires": {".jsonl", ".gz"},                # 机制与常驻规则触发日志（J10，只追加，含压缩归档）
    "eval/judge-checkup": {".json", ".jsonl"},                 # J7 裁判体检结果与状态（门禁据此判断有效期）
    "model-tiers": {".json", ".jsonl"},                        # 校准、榜单先验、告警
    "guidance-v1/preference-backfill": {".json", ".jsonl"},    # 偏好回填工作目录（含按批回退所需的前像）
    "eval/spot-check": {".json", ".jsonl"},                    # 人工抽检判断与随机抽审清单（只追加）
    "corrections": {".json", ".jsonl"},                        # 存量修正的清单（按批回退的唯一依据）
    "retain-failed": {".json"},                                # 写入失败的待重试队列（含负载，可能有用户原话；只进加密备份）
    "state/human-checkup": {".json", ".jsonl"},                # 人工体检待测队列、历史记录（含题目与用户答案）、入队流水、事件源游标
    "eval/human-checkup": {".jsonl"},                          # 人工体检的偏好判断标注（只追加）
}

# 目录下"直接放着的"文件（不递归，子目录如临时草稿目录不算）-> 允许的后缀。
# 题库目录里整理阶段产生的候选、待定修复、盘点等中间文件放在目录第一层，丢了要重新整理。
BACKUP_FLAT_DIRS = {
    "eval/memory-golden": {".json", ".jsonl"},
}

# ---------------------------------------------------------------- 备份：配置（来源 runtime/config，归档名 ep/config-7/<名>）
# 这些是 7.0 新增或被调过的契约配置；密钥类字段命中时整份跳过并在报告里列出。
CONFIG_NAMES = (
    "eval-gate.json",
    "mechanism-registry.json",
    "model-tiers.json",
    "utility.json",
    "recall-policy.json",
    "human-checkup.json",
)
# 状态目录 config/ 下用户本地的保留策略配置
LOCAL_CONFIG_NAMES = ("trace-retention.json",)
CONFIG_ARCHIVE_DIR = "config-7"
_SECRET_KEY = re.compile(r"(?i)(api[_-]?key|secret|password|passwd|token|authorization|private[_-]?key)")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_SECRET_VALUE = re.compile(r"(?<![A-Za-z0-9])(?:sk-|gsk_)[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}|BEGIN (?:RSA|OPENSSH|EC) PRIVATE KEY")

# ---------------------------------------------------------------- 受保护路径（清理工具与代理不得删除；消失即告警）
PROTECTED = (
    "eval/memory-golden/golden.jsonl",
    "eval/memory-golden/results",
    "eval/memory-golden/process-memory-candidates.jsonl",
    "eval/outcome-signals/signals.sqlite",
    "eval/utility",
    "summaries",
    "host-integrations/personal-records.json",
    "process-memory/error-fixes.jsonl",
    "audit/turn-traces",
    "audit/mechanism-fires",
    "eval/judge-checkup",
    "model-tiers",
    "mechanisms",
    "knowledge-plane/merge-ledger.jsonl",
    "knowledge-plane/proposal-checks.jsonl",
    "knowledge-plane/doc-reviews.jsonl",
    "knowledge-plane/contradictions.jsonl",
    "knowledge-plane/auto-reflect-runs.jsonl",
    "knowledge-plane/auto-reflect-state.json",
    "corrections",
    "guidance-v1/preference-review-queue.json",
    "guidance-v1/publication-review-cache.json",
    "guidance-v1/preference-backfill",
    "eval/spot-check",
    "retain-failed",
    "process-memory/records.untrusted.json",
    "process-memory/records.distill-gate.jsonl",
    "intents/forward-intents.jsonl",
    "guidance-v1/preference-conflicts/decisions.jsonl",
    "proactive/decisions.jsonl",
    "state/human-checkup",
    "eval/human-checkup",
)

# 要备份、但不能列入"消失即告警"的文件：压实会删掉日志，暂存日志按需创建，审计登记可能被轮转。
PROTECTED_EXEMPT = (
    "process-memory/records.journal.jsonl",
    "process-memory/records.staging.jsonl",
    "audit/synthetic-sessions.jsonl",
)

# ---------------------------------------------------------------- 有意不备份的 7.0 状态（可重建或临时），登记以便覆盖检查不误报
NOT_BACKED_UP = {
    "eval/memory-golden/work*": "题库整理的临时脚本与草稿（work、work-b……任何 work 开头的目录）",
    "eval/memory-golden/validate.py": "题库校验脚本（源码仓里有 memory-eval.py 的同等功能）",
    "eval/memory-golden/retarget-ids.txt": "题库整理的临时清单",
    "eval/storage-bench": "存储基准的一次性产物",
    "knowledge-plane/governance-report.json": "治理报告缓存，kb-governance.py report --write-cache 可重建",
    "mechanisms/launchd.out.log": "日志",
    "eval/judge-checkup/spawn.log": "门禁触发的重测子进程输出日志",
    "model-tiers/launchd.out.log": "日志",
    "model-tiers/launchd.err.log": "日志",
    "process-memory/records.search-view.sqlite": "过程记忆检索视图，派生物，process-search-view.py build 可重建",
    "process-memory/workspaces": "读路径的临时工作区，可重建",
    "process-memory/quarantine-tmp": "写到一半被杀留下的临时文件的隔离区，最多 5 个、保留 7 天，不含有效数据",
}

# 7.0 状态所在的顶层区域；覆盖检查只在这些区域里找"存在但没被备份"的文件。
SCAN_ROOTS = ("eval/memory-golden", "eval/outcome-signals", "eval/utility", "audit/turn-traces", "audit/mechanism-fires",
              "eval/judge-checkup", "model-tiers",
              "mechanisms", "guidance-v1/preference-backfill", "retain-failed", "eval/spot-check",
              "process-memory", "summaries", "intents", "guidance-v1/preference-conflicts", "proactive")
SCAN_SKIP_MARKERS = (".pre-", ".bak", ".tmp", ".lock", "-wal", "-shm", ".DS_Store")


# ---------------------------------------------------------------- 恢复后要重建的派生物（备份不含，或含了也该重建）
# 相对状态目录的路径 -> 重建命令（命令在 runtime/host-adapter 下运行）。恢复演练和备份清单的"恢复顺序"都读这里。
REBUILD_AFTER_RESTORE = {
    "process-memory/records.search-view.sqlite": "python3 process-search-view.py build  （过程记忆检索视图，派生物；去重批次标记 dedupe_batch 在 records.json 里随原始层恢复）",
    "knowledge-plane/index.sqlite": "kb 索引重建（既有流程，见知识库治理说明）",
}


def state_root() -> Path:
    return Path(os.environ.get("EVOLVING_PROFILE_STATE_ROOT") or Path.home() / ".evolving-profile")


def is_backed_up(relative: str) -> bool:
    """某个相对路径是否被 7.0 备份清单覆盖（精确文件，或在受备份目录树内且后缀被允许）。"""
    rel = relative.replace("\\", "/").lstrip("/")
    if rel in BACKUP_FILES or rel in BACKED_UP_ELSEWHERE:
        return True
    suffix = Path(rel).suffix
    parent = str(Path(rel).parent).replace("\\", "/")
    if parent in BACKUP_FLAT_DIRS and suffix in BACKUP_FLAT_DIRS[parent]:
        return True
    for tree, suffixes in BACKUP_TREES.items():
        if rel.startswith(tree + "/") and suffix in suffixes:
            return True
    return False


def config_has_secret(text: str) -> bool:
    """配置里出现密钥式键名（且值非空非占位）或密钥式取值时返回 True，用于决定整份跳过。"""
    import json

    try:
        data = json.loads(text)
    except ValueError:
        return True  # 读不懂的配置不进备份清单

    def walk(node) -> bool:
        if isinstance(node, dict):
            for key, value in node.items():
                if _SECRET_KEY.search(str(key)) and isinstance(value, str) and len(value.strip()) >= 16 \
                        and not _ENV_NAME.match(value.strip()) and not value.startswith(("$", "env:", "ENV:")):
                    return True  # 环境变量名（EP_X_API_KEY）与请求头名不算密钥
                if walk(value):
                    return True
        elif isinstance(node, list):
            return any(walk(item) for item in node)
        elif isinstance(node, str):
            return bool(_SECRET_VALUE.search(node))
        return False

    return walk(data)


def existing_ep7_paths(root: Path | None = None) -> list[str]:
    """状态目录下现在真实存在的 7.0 文件（相对路径）；只读，跳过临时与备份副本。"""
    base = Path(root) if root else state_root()
    found: list[str] = []
    for scan in SCAN_ROOTS:
        top = base / scan
        if not top.exists():
            continue
        for directory, dirs, names in os.walk(top, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in sorted(names):
                if any(marker in name for marker in SCAN_SKIP_MARKERS):
                    continue
                found.append(str((Path(directory) / name).relative_to(base)))
    for rel in BACKUP_FILES:
        if (base / rel).is_file() and rel not in found:
            found.append(rel)
    return sorted(set(found))


def _not_backed_up(rel: str, key: str) -> bool:
    if key.endswith("*"):                       # 结尾带 * 表示前缀匹配（按路径文本，不要求分隔符）
        return rel.startswith(key[:-1])
    return rel == key or rel.startswith(key.rstrip("/") + "/")


def uncovered(root: Path | None = None) -> list[str]:
    """存在、但既不在备份清单、也没登记为"有意不备份"的 7.0 文件。"""
    out = []
    for rel in existing_ep7_paths(root):
        if is_backed_up(rel):
            continue
        if any(_not_backed_up(rel, k) for k in NOT_BACKED_UP):
            continue
        out.append(rel)
    return out
