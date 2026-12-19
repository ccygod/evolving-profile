"""自我进化飞轮（PRD 工作流 J）的公共部分：开关默认值、日期与文件读取小工具。

约定（与 kb_governance 一致）：
* 纯函数为主，不在导入时依赖 knowledge_plane；需要配置时由调用方传 ``cfg`` 字典。
* 会改变线上行为的功能挂在配置 ``flywheel.*`` 下，默认关；只读统计与清单类默认开。
* 本层不直接写主库的任何文件：规则文档的修订只产出“提案内容”。
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import sys
from pathlib import Path
from typing import Any

FW_DEFAULTS: dict[str, Any] = {
    # ---- 只读统计与清单（默认开）
    "card_enabled": True,            # J1 规则卡字段读取与校验（字段缺失时向后兼容）
    "reports_enabled": True,         # J9/J10/J12/J13 的只读报告
    "sunset_list_enabled": True,     # J12 到期休眠建议清单（只出清单）
    "resident_list_enabled": True,   # J13 缺对照记录清单
    # ---- 会改变行为的开关（默认关）
    "gate_enabled": False,           # J4 规则修订合入前的机械检查一票否决
    "gate_rule_budget": 40,          # J4 每份文档现行条目上限（与 write.rule_budget 一致）
    "gate_run_tests": False,         # J4 是否跑相关测试（慢，开了才跑）
    "gate_separation_enabled": False,  # J4 “诊断、起草、审计分开”分权：用户已决定不做，只留开关
    "batch_enabled": False,          # J9 攒批再改：不够批量就不出修订建议（会延后提案）
    "batch_min_signals": 5,          # J9 一批最少有效信号
    "batch_max_signals": 10,         # J9 一批最多（超出分下一批）
    "cooldown_days": 7,              # J9 规则簇改过之后的最小冷却期
    "structural_review_patches": 3,  # J9 同一领域窗口内补丁次数 ≥ 它就提醒结构复审
    "structural_review_window_days": 30,
    "auto_dormant_enabled": False,   # J12 到期自动休眠（默认只出清单）
    "sunset_days": 90,               # J12 model_workaround 类到期天数
    "discover_enabled": False,       # J6 夜间自发现（影子）
    "discover_reask_hours": 48,      # J6 同一问题换助手重问的时间窗
    "inject_audit_enabled": False,   # J7 缺陷注入体检（影子）
    # ---- J7 裁判体检（lib/judge_checkup.py）
    "judge_checkup_gate": False,     # 体检失守或过期时自动复盘暂停新的自动生效并自动重测（不产生待审队列）
    "judge_checkup_schedule": False,  # 守护进程每周跑一次体检
    "judge_checkup_interval_days": 7,
    "judge_checkup_valid_days": 14,  # 体检有效期；超过或换了裁判模型而未重测视为过期
    "judge_checkup_min_catch_rate": 0.8,
    "judge_checkup_min_score_variance": 0.0,  # 打分方差必须大于它
    "judge_checkup_samples": 28,     # 已知缺陷样本数（25–30）
    "judge_checkup_controls": 6,     # 无缺陷对照（只记误报率）
    "judge_checkup_paraphrases": 6,  # 改写措辞复测（只记翻转率）
    "judge_checkup_rotate_after": 2,  # 连续失守几次换下一个异家族裁判
    "judge_checkup_retest_hours": 6,  # 门禁触发的自动重测至少间隔
    "judge_checkup_max_tokens": 80000,  # 单次体检词元上限（与全局每日护栏叠加）
    "replay_runs": 3,                # J3 每例运行次数
    "replay_snapshot_enabled": True, # J3 回放结果里附冻结快照（只加字段，不改判定）
    "judge_rotation_days": 7,        # J8 裁判轮换周期
    "judge_deterministic_first": True,
    "judge_candidates": ["codex-default"],  # J8 可用的裁判模型标识（调度者按实际可用的填）
    "judge_exclude_executor_family": True,
    "niche_profile_enabled": False,  # J11 生态位档案：只留开关，不实现
    "coalition_prune_enabled": False,  # J11 联盟贡献剪枝：只留开关，不实现
}

# 与机制级日落（另一位负责）约定一致的字段名
F_EXPIRES, F_VERIFIED, F_STATUS = "expires_at", "last_verified_at", "status"
STATUSES = ("active", "dormant_suggested", "dormant")
KINDS = ("domain_invariant", "model_workaround", "unlabeled")


# 翻了不会自动发生任何事的开关：启动时提示一次（每进程每开关一次）。
UNWIRED_SWITCHES = {
    "niche_profile_enabled": "J11 只留开关，没有实现",
    "coalition_prune_enabled": "J11 只留开关，没有实现",
    "gate_separation_enabled": "J4 分权已决定不做，只留开关",
    "discover_enabled": "只有手动运行 flywheel-report.py 才读它，没有定时调用方",
    "inject_audit_enabled": "只有手动调用 inject_audit 才读它，没有定时调用方",
}
_NOTICED: set = set()


def notice_unwired(user_cfg: dict | None, *, stream=None) -> list[str]:
    shown = []
    for key, why in UNWIRED_SWITCHES.items():
        if (user_cfg or {}).get(key) and key not in _NOTICED:
            _NOTICED.add(key)
            shown.append(key)
            print(f"[EP] flywheel.{key} 已打开，但没有自动读取方：{why}；翻了不会自动改变任何行为。", file=stream or sys.stderr)
    return shown


def fcfg(cfg: dict | None = None) -> dict:
    out = json.loads(json.dumps(FW_DEFAULTS))
    user = (cfg or {}).get("flywheel") or {}
    for k, v in user.items():
        out[k] = v
    notice_unwired(user)
    return out


def parse_time(value: Any) -> "_dt.datetime | None":
    """ISO 日期或时间 → 带时区的 datetime；无法解析返回 None。纯日期按当地零点。"""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        d = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def now_local() -> "_dt.datetime":
    return _dt.datetime.now().astimezone()


def iso(d: "_dt.datetime") -> str:
    return d.isoformat(timespec="seconds")


def read_jsonl(path: Path, limit: int = 20000) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="ignore").splitlines()[-limit:]
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            rows.append(v)
    return rows


RULE_ID = re.compile(r"\[((?:g|r)-\d{2,3})\]")
RULE_ENTRY = re.compile(r"^(\s*)(?:[-*]|\d+\.)\s+(?:\*\*)?\[([a-z]{1,3})-(\d{2,3})\](?:\*\*)?\s?")
HISTORY_MARK = "\n## 历史"


def live_rules(text: str) -> dict[str, str]:
    """一份元认知文档里现行条目：编号 → 正文（含续行）。“历史”区的旧原文不算。
    与 knowledge_plane._entry_blocks 同一套判定（条目 = 编号行加其后更深缩进的续行）。"""
    body = text.split(HISTORY_MARK, 1)[0]
    lines = body.splitlines()
    out: dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = RULE_ENTRY.match(lines[i])
        if not m:
            i += 1
            continue
        indent, j = len(m.group(1)), i + 1
        while j < len(lines):
            l = lines[j]
            nm = RULE_ENTRY.match(l)
            if not l.strip() or l.lstrip().startswith("#") or (nm and len(nm.group(1)) <= indent):
                break
            if len(l) - len(l.lstrip()) <= indent:
                break
            j += 1
        rid = f"{m.group(2)}-{m.group(3)}"
        out.setdefault(rid, "\n".join([RULE_ENTRY.sub("", lines[i], count=1)] + lines[i + 1:j]).strip())
        i = j
    return out


def frontmatter_id(text: str) -> str:
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return ""
    for line in m.group(1).splitlines():
        if line.startswith("id:"):
            return line.split(":", 1)[1].strip().strip("'\"")
    return ""


def find_doc(root: Path, kb_id: str) -> Path | None:
    """按 kb_id 在 meta/ 与 wiki/ 里找元认知文档（不读索引库，只读文件）。"""
    for sub in ("meta", "wiki"):
        for f in sorted((Path(root) / sub).glob("*.md")):
            try:
                head = f.read_text(encoding="utf-8", errors="ignore")[:600]
            except OSError:
                continue
            if frontmatter_id(head + "\n") == kb_id or f"\nid: {kb_id}" in head:
                return f
    return None
