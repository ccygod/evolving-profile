"""Shared versioned manual loader for colocated host adapters and MCP runtime.

钩子注入的使用说明在这里定型（EP 7.0 C 统一接线）：分档投递开关开着时（J15，lib/recall_delivery.tier_delivery），
按本轮模型所在档的 injection.usage_note 取说明长短：brief 两三句、standard 原文、stepwise 原文加分步提示。
不生效时返回 guidance 的 instruction_block 原文，逐字节不变。
"""
from hashlib import sha256
from pathlib import Path
import os
import sys

GUIDANCE_ROOT = Path(os.environ.get('EVOLVING_PROFILE_GUIDANCE_SRC') or Path(__file__).resolve().parents[2] / 'guidance')
sys.path.insert(0, str(GUIDANCE_ROOT))
from memory_usage_instructions import CORE_TEXT, VERSION, content_sha256, record  # noqa: E402
from memory_usage_instructions import instruction_block as _guidance_instruction_block  # noqa: E402

TAG = 'evolving_profile_memory_use_instruction'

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
    except Exception:  # noqa: BLE001
        tier = None
    return ((tier or {}).get('injection') or {}).get('usage_note') if tier else None


def _block(host: str, version: str, text: str) -> str:
    return f'<{TAG} version="{version}" sha256="{sha256(text.encode()).hexdigest()}" host="{host}">\n' + text + f'\n</{TAG}>'


def instruction_block(host: str, *, hook_input=None, env=None) -> str:
    note = usage_note(hook_input)
    if note == 'brief':
        return _block(host, VERSION + '+brief', BRIEF_TEXT)
    if note == 'stepwise':
        return _block(host, VERSION + '+stepwise', CORE_TEXT + STEPWISE_TEXT)
    return _guidance_instruction_block(host)
