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


def governed_mode():
    return os.environ.get('EVOLVING_PROFILE_ACCESS_MODE')=='read-only' or os.environ.get('EVOLVING_PROFILE_HOST_ID','codex')!='codex'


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
