"""Execution authorization is enforced independently from tool discovery."""
import os

READ_TOOLS=frozenset({'memory_check','user_preference','refresh_runtime_guidance','read_preference',
    'read_preference_unit','read_memory_instructions','user_recall','user_research','read_research',
    'read_source','find_sources','catalog_list','catalog_search','catalog_read',
    'search_scenario_summary','read_scenario_summary','scenario_gate','agent_recall','agent_research',
    'read_agent_process_memory','rag_search','personal_record_search','ep_exhaustive_search',
    'kb_search','kb_read','kb_status','kb_reflect',
    # EP 7.0 T3 四入口（读）；内部只转调上面这些只读实现
    'ep_find','ep_read','ep_status'})
# 知识平面（EP 知识库）的提案写入：只写主库 inbox/，经人工审核才进 wiki/。
# EVOLVING_PROFILE_ACCESS_MODE=read-only 保护的是记忆平面，不限制知识库沉淀；
# Agent 是否沉淀、怎么沉淀，由它在用户明确指令下先读知识库《沉淀与提炼说明书》后自行判断。
INBOX_WRITE_TOOLS=frozenset({'kb_propose','kb_note','kb_ledger','ep_write'})  # ep_write 只转调左边三个  # kb_note / kb_ledger 只追加信号、标签与案例，不改规则正文


def host_declared():
    """进程是否声明了宿主（环境变量 EVOLVING_PROFILE_HOST_ID）。没声明的是历史上的 stdio 直连入口。"""
    return (os.environ.get('EVOLVING_PROFILE_HOST_ID') or '').strip().lower()


def governed_mode():
    """显式声明为非 codex 的宿主、或只读模式，走受限工具集。

    没有声明宿主（空）的进程保持原行为：不受治理。这是有意保留的，不是"默认当成 codex"：豆包的桥接脚本
    （doubao/ep.py）为了不触发命名空间绑定而清掉全部宿主变量，并依赖这条路径；线上 MCP 由启动脚本绑定宿主，
    只有绕过启动脚本直接起模块的进程才会走到这里。要收紧它，先让豆包桥接改用 EVOLVING_PROFILE_AGENT_NAME
    声明归属（该变量只影响归因，不触发命名空间），再把这里改成"未声明即受治理"，见 U 报告。"""
    if os.environ.get('EVOLVING_PROFILE_ACCESS_MODE')=='read-only':return True
    declared=host_declared()
    return bool(declared) and declared!='codex'


def allowed_tool_names(profile,authorization):
    allowed=authorization.get('allowed_tools')
    base=READ_TOOLS|INBOX_WRITE_TOOLS
    return base if allowed is None else base.intersection(allowed)


def authorize_tool_call(name,arguments,authorization):
    if name not in allowed_tool_names({},authorization):raise PermissionError('tool_not_authorized')
    if not isinstance(arguments,dict):raise ValueError('arguments_object_required')


def filter_tools(tools,authorization=None):
    allowed=allowed_tool_names({},authorization or {})
    return [tool for tool in tools if tool.get('name') in allowed]
