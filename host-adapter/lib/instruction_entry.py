"""Shared versioned manual loader for colocated host adapters and MCP runtime.

钩子注入的使用说明在这里定型（EP 7.0 C 统一接线）：
- 工具暴露方式（lib/tool_facade_surface.resolve_surface，可按宿主）为 both / facade 时，换成四入口契约（T6/T8 读路径侧）；
- 分档投递开关开着时（J15，lib/recall_delivery.tier_delivery），按本轮模型所在档的 injection.usage_note
  取说明长短：brief 两三句、standard 原文、stepwise 原文加分步提示。
都不生效（legacy 且分档关）时返回 guidance 的 instruction_block 原文，逐字节不变。
"""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import os
import sys
from .quiet_failures import note as _note_quiet

GUIDANCE_ROOT = Path(os.environ.get('EVOLVING_PROFILE_GUIDANCE_SRC') or Path(__file__).resolve().parents[2] / 'guidance')
sys.path.insert(0, str(GUIDANCE_ROOT))
from memory_usage_instructions import CORE_TEXT, VERSION, content_sha256, record  # noqa: E402
from memory_usage_instructions import instruction_block as _guidance_instruction_block  # noqa: E402

TAG = 'evolving_profile_memory_use_instruction'
CONTRACT_VERSION = 'ep-four-entry-contract.v1'

# 路由建议里点名的旧工具 -> 新入口写法（facade/both 时替换；长名在前，避免子串误换）
ROUTE_NAMES = (
    ('ep_exhaustive_search', 'ep_find（mode="inventory"）'),
    ('user_preference', 'ep_find（kinds=["preference"]）'),
    ('user_research', 'ep_find（exhaustive=true）'),
    ('user_recall', 'ep_find（kinds=["fact"]）'),
    ('agent_research', 'ep_find（kinds=["process"], exhaustive=true）'),
    ('agent_recall', 'ep_find（kinds=["process"]）'),
    ('find_sources', 'ep_find（terms=[…]）'),
    ('read_research', 'ep_read'),
    ('read_source', 'ep_read'),
    ('read_scenario_summary', 'ep_read（id="session:…"）'),
    ('search_scenario_summary', 'ep_find（kinds=["scenario"]）'),
    ('refresh_runtime_guidance', 'ep_status（topic="runtime"）'),
)

BRIEF_TEXT = (
    "EP 提供你自己不可能知道的东西：用户偏好、历史事实与经历、Agent 过往经验、私有知识库。"
    "缺什么就查什么（偏好 user_preference、历史 user_recall/user_research、过程 agent_recall、原文 read_source），"
    "判断与取舍由你决定；当前用户要求优先，候选是待核实的来源陈述，关键结论先回读原文。每次调用带本轮 check_id。"
)
STEPWISE_TEXT = (
    "\n分步做法：①先看本轮注入的路由建议与候选偏好；②按建议调用对应工具（偏好 user_preference、单点历史 user_recall、"
    "盘点与时间线 user_research、过程经验 agent_recall）；③结果为空或主体不符时升级一次 user_research；"
    "④关键数值、日期、原话先 read_source 回读；⑤回答时分开写已核实与待核实。"
)


def instruction_receipt():
    return {
        'instruction_version': VERSION,
        'content_sha256': content_sha256(),
        'core_text': CORE_TEXT,
        'source_file': str(GUIDANCE_ROOT / 'memory_usage_instructions.py'),
        'stage': 'hook_context_prepared',
        'model_context_visibility': 'not_measured',
    }


def usage_note(hook_input=None) -> str | None:
    """分档投递开着时本轮模型档的 usage_note（brief/standard/stepwise），关着时 None。"""
    try:
        from lib.recall_delivery import tier_delivery
        tier = tier_delivery(hook_input=hook_input, entry='recall')
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("instruction_entry.usage_note", quiet_exc)
        tier = None
    return ((tier or {}).get('injection') or {}).get('usage_note') if tier else None


def _block(host: str, version: str, text: str) -> str:
    return f'<{TAG} version="{version}" sha256="{sha256(text.encode()).hexdigest()}" host="{host}">\n' + text + f'\n</{TAG}>'


def brief_block(block: str) -> str:
    """整段说明书放不下时的短版（宿主限长用）。四入口契约与已经是短版的不换。"""
    import re
    head = block.split('>', 1)[0]
    version = re.search(r'\bversion="([^"]*)"', head)
    if not version or 'deduped=' in head or version.group(1) != VERSION:
        return block
    host = re.search(r'\bhost="([^"]*)"', head)
    return _block(host.group(1) if host else 'unknown', VERSION + '+brief',
                  BRIEF_TEXT + '（因宿主上限只给短版，全文用 read_memory_instructions 读。）')


def surface_mode(env=None, hook_input=None) -> str:
    """工具暴露方式（legacy/both/facade），按当前宿主取；读不到时 legacy。"""
    env = dict(os.environ if env is None else env)
    try:
        if not env.get('EVOLVING_PROFILE_HOST_ID'):
            from lib.host_identity import resolve_host_id
            host = resolve_host_id('recall', hook_input if isinstance(hook_input, dict) else None, env)
            if host and not str(host).startswith('unidentified'):
                env['EVOLVING_PROFILE_HOST_ID'] = host
        from lib.tool_facade_surface import resolve_surface
        return resolve_surface(env)['mode']
    except Exception as quiet_exc:  # noqa: BLE001
        _note_quiet("instruction_entry.surface_mode", quiet_exc)
        return 'legacy'


def contract_block(host: str) -> str:
    from lib.tool_facade_surface import contract_text
    return _block(host, CONTRACT_VERSION, contract_text())


def route_tool_names(text: str, mode: str) -> str:
    """路由建议里的旧工具名随暴露方式换成新入口写法；legacy 原样返回。both 时在新写法后保留旧名。"""
    if mode not in ('both', 'facade'):
        return text
    import re
    for old, new in ROUTE_NAMES:
        repl = new if mode == 'facade' else new + '（旧名 ' + old + '）'
        text = re.sub(r'(?<![A-Za-z_])' + old + r'(?![A-Za-z_])', lambda _m, r=repl: r, text)
    return text


def instruction_block(host: str, *, hook_input=None, env=None) -> str:
    if surface_mode(env, hook_input) in ('both', 'facade'):
        try:
            return contract_block(host)
        except Exception as quiet_exc:  # noqa: BLE001 — 契约文件读不到时退回原说明
            _note_quiet("instruction_entry.instruction_block", quiet_exc)
    note = usage_note(hook_input)
    if note == 'brief':
        return _block(host, VERSION + '+brief', BRIEF_TEXT)
    if note == 'stepwise':
        return _block(host, VERSION + '+stepwise', CORE_TEXT + STEPWISE_TEXT)
    return _guidance_instruction_block(host)
