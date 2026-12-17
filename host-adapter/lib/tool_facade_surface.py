"""EP 7.0 T5/T6：四入口的工具声明、暴露方式三态、旧名对照、四入口契约文本与占用统计。

暴露方式（tool surface）三态：
  legacy  只暴露旧工具（现状，仓库默认）
  both    新旧都暴露；旧工具描述前加一行"建议改用 ep_find/…"
  facade  只暴露四入口；旧工具名不再列出，但照常可调（别名解析，行为不变）
取值顺序：环境变量 EVOLVING_PROFILE_TOOL_SURFACE_MODE > 配置文件里该宿主的值 > 配置文件 default > legacy。
配置文件：EVOLVING_PROFILE_TOOL_SURFACE_CONFIG，缺省 ~/.evolving-profile/tool-surface.json，
形如 {"default":"legacy","hosts":{"codex":"both","claude-desktop":"facade"}}。宿主名取 EVOLVING_PROFILE_HOST_ID。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

SURFACE_MODES = ("legacy", "both", "facade")
SURFACE_ENV = "EVOLVING_PROFILE_TOOL_SURFACE_MODE"
SURFACE_CONFIG_ENV = "EVOLVING_PROFILE_TOOL_SURFACE_CONFIG"
DEFAULT_SURFACE = "legacy"
CONTRACT_PATH = Path(__file__).with_name("tool_facade_contract.txt")

# 旧工具 -> (新入口, 对应写法)。T1 盘点的 30 个工具全部在内。
LEGACY_MAP: dict[str, tuple[str, str]] = {
    "user_recall": ("ep_find", "query=…（默认路由；只查事实可加 kinds=[\"fact\"], mode=\"point\"）"),
    "user_research": ("ep_find", "query=…, exhaustive=true"),
    "ep_exhaustive_search": ("ep_find", "mode=\"inventory\", time_range={start,end}, scope={project,host,group_by}"),
    "find_sources": ("ep_find", "terms=[\"原话片段\",…]"),
    "user_preference": ("ep_find", "query=…, kinds=[\"preference\"]（task 可直接传字符串）"),
    "agent_recall": ("ep_find", "query=…, kinds=[\"process\"]"),
    "agent_research": ("ep_find", "query=…, kinds=[\"process\"], exhaustive=true"),
    "search_scenario_summary": ("ep_find", "query=…, kinds=[\"scenario\"]"),
    "catalog_search": ("ep_find", "query=…, kinds=[\"catalog\"]"),
    "catalog_list": ("ep_find", "kinds=[\"catalog\"]，query 留空"),
    "kb_search": ("ep_find", "query=…, kinds=[\"kb\"]"),
    "personal_record_search": ("ep_find", "query=…, kinds=[\"record\"]"),
    "rag_search": ("ep_find", "query=…, kinds=[\"rag\"]"),
    "read_source": ("ep_read", "id=<记忆 UUID>, cursor=next_offset"),
    "read_research": ("ep_read", "id=\"research:<research_id>\", cursor=offset"),
    "read_agent_process_memory": ("ep_read", "id=\"pm_…\""),
    "read_scenario_summary": ("ep_read", "id=\"session:…\"/\"project:…\", section=tier 或 \"episode:<id>\""),
    "read_preference_unit": ("ep_read", "id=\"pref:<单元编号>\", section=revision"),
    "read_preference": ("ep_read", "id=\"pref:all\""),
    "catalog_read": ("ep_read", "id=\"topic:<topic_id>\""),
    "kb_read": ("ep_read", "id=\"kb-…\" 或 \"kb:<mount>:<path>\", section=…"),
    "refresh_runtime_guidance": ("ep_status", "topic=\"runtime\", runtime_event={failure,…}"),
    "kb_status": ("ep_status", "topic=\"kb\""),
    "kb_reflect": ("ep_status", "topic=\"kb_reflect\"（命令行 ep reflect）"),
    "read_memory_instructions": ("ep_status", "topic=\"instructions\"（命令行 ep guide）"),
    "memory_check": ("ep_status", "topic=\"route\", query=…（ep_find 已内置路由）"),
    "scenario_gate": ("ep_status", "topic=\"scenario_gate\", options={…}"),
    "kb_propose": ("ep_write", "target=\"kb_propose\", payload={…}"),
    "kb_note": ("ep_write", "target=\"kb_note\", payload={…}"),
    "kb_ledger": ("ep_write", "target=\"kb_ledger\", payload={action,…}（只读台账用命令行 ep ledger）"),
}
# 第二轮：Codex 原先单列的 13 个写入/记录类工具并入 ep_write（target 用 kind 短名或旧名，payload 与旧工具参数相同）。
# 权限不放宽：受治理宿主原先调不到的，经 ep_write 也调不到（适配器 _facade_authorize）。
WRITE_ALIAS_MAP: dict[str, tuple[str, str]] = {
    "record_agent_process_draft": ("ep_write", "target=\"process_draft\", payload={…}"),
    "promote_agent_process_memory": ("ep_write", "target=\"process_promote\", payload={…}"),
    "record_agent_trajectory": ("ep_write", "target=\"trajectory\", payload={…}"),
    "prepare_agent_process_context": ("ep_write", "target=\"process_context\", payload={…}"),
    "write_agent_process_workspace": ("ep_write", "target=\"process_workspace\", payload={…}"),
    "revalidate_agent_process_memory": ("ep_write", "target=\"process_revalidate\", payload={…}"),
    "evaluate_agent_process_memory": ("ep_write", "target=\"process_evaluate\", payload={…}"),
    "manage_agent_process_rollout": ("ep_write", "target=\"process_rollout\", payload={…}"),
    "record_agent_capability_observation": ("ep_write", "target=\"capability_observation\", payload={…}"),
    "record_evidence_decision": ("ep_write", "target=\"evidence_decision\", payload={…}"),
    "update_task_state": ("ep_write", "target=\"task_state\", payload={…}"),
    "review_operation_risk": ("ep_write", "target=\"operation_risk\", payload={…}"),
    "audit_thread_history": ("ep_write", "target=\"thread_audit\", payload={…}"),
}
LEGACY_MAP.update(WRITE_ALIAS_MAP)

_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_ID = {"type": "string", "description": "当前 Prompt 的 check_id，原样传入（用于归因）"}
FIND_TOOL = {
    "name": "ep_find",
    "description": ("找：事实、偏好、过程经验、知识库、会话纪要的统一检索。只给 query 时由 EP 判定查哪几类并合并返回；"
                    "想指定就传 kinds（以你为准）。exhaustive=true 查全（盘点/时间线），terms 查原话。"
                    "返回 outcome(hit/partial/none)、items[]（id 可交给 ep_read）、coverage（查了多大范围）、next（翻页 cursor 或该读的 id）。"),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "query": {"type": "string", "description": "当前问题，带上必要前文与对象"},
        "kinds": {"type": "array", "items": {"type": "string", "enum": ["fact", "preference", "process", "kb", "scenario", "catalog", "record", "rag"]},
                  "description": "只查这几类；不传由 EP 路由"},
        "exhaustive": {"type": "boolean", "description": "true=查全（多对象、时间线、盘点）"},
        "time_range": {"type": "object", "properties": {"start": {"type": "string"}, "end": {"type": "string"}}},
        "as_of": {"type": "string", "description": "按某时点读（ISO 日期）"},
        "include_superseded": {"type": "boolean", "description": "连被取代的旧值一起返回"},
        "terms": {"type": "array", "items": {"type": "string"}, "description": "字面原话短语"},
        "mode": {"type": "string", "enum": ["point", "research", "literal", "inventory"], "description": "事实类取法（少用）"},
        "scope": {"type": ["object", "string"], "description": "筛选：project/host/mounts/context_type"},
        "task": {"type": ["object", "string"], "description": "偏好类的当前任务（可直接给字符串）"},
        "facets": {"type": "array", "items": {"type": "string"}, "description": "查全时的分面子问题"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "preview_chars": {"type": "integer", "minimum": 80, "maximum": 4000},
        "cursor": {"type": "string", "description": "上一页 next[].cursor"},
        "options": {"type": "object", "description": "按类透传旧工具参数，如 {\"fact\":{\"budget\":\"mid\"}}"},
        "check_id": _ID}},
    "annotations": _RO,
}
READ_TOOL = {
    "name": "ep_read",
    "description": ("读原文：传 ep_find 返回的任意 id（记忆、research:…、pm_…、session:…、pref:…、kb-…、topic:…），"
                    "按前缀自动分流；cursor 续读下一段/下一页。关键结论先读原文再下。"),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "id": {"type": "string"}, "ids": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "section": {"type": "string", "description": "document/chunk、纪要档位或 episode:<id>、知识库小节、偏好 revision"},
        "cursor": {"type": ["integer", "string"]},
        "options": {"type": "object", "description": "透传旧读取工具参数，如 max_chars"},
        "check_id": _ID}},
    "annotations": _RO,
}
STATUS_TOOL = {
    "name": "ep_status",
    "description": ("看现状：EP 自身健康与覆盖（topic=overview）、目录、说明书、本轮检索回执（receipt）、知识库状态（kb），"
                    "工具失败后的运行恢复（topic=runtime + runtime_event）。问本机当前状态时先用它，不查历史。"),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "topic": {"type": "string", "enum": ["overview", "coverage", "catalog", "instructions", "contract", "receipt",
                                             "runtime", "kb", "kb_reflect", "kb_ledger", "route", "scenario_gate"]},
        "query": {"type": "string"}, "task": {"type": ["object", "string"]},
        "runtime_event": {"type": ["object", "string"], "description": "{failure, tool, capability, occurrence}"},
        "options": {"type": "object"}, "check_id": _ID}},
    "annotations": _RO,
}
WRITE_TOOL = {
    "name": "ep_write",
    "description": ("写：知识库 target=kb_propose（提案）/ kb_note（纠正、缺口、冲突信号）/ kb_ledger（台账标注），沉淀前先读《沉淀与提炼说明书》、只在用户明确要求时写；"
                    "过程经验与任务记录 target=process_draft / process_promote / trajectory / process_context / process_workspace / "
                    "process_revalidate / process_evaluate / process_rollout / capability_observation / evidence_decision / task_state / "
                    "operation_risk / thread_audit（也可写旧工具名）。payload 与旧工具参数相同，约束与权限不变。"),
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "target": {"type": "string"},
        "payload": {"type": "object"}, "check_id": _ID}, "required": ["target", "payload"]},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}
FACADE_TOOLS = [FIND_TOOL, READ_TOOL, STATUS_TOOL, WRITE_TOOL]


def contract_text() -> str:
    """四入口契约（供钩子固定前缀使用）。"""
    return CONTRACT_PATH.read_text(encoding="utf-8").strip()


def _host(env) -> str:
    return str(env.get("EVOLVING_PROFILE_HOST_ID") or env.get("HINDSIGHT_AGENT_NAME") or "codex").strip().lower()


def resolve_surface(env=None, home: Path | None = None) -> dict:
    env = os.environ if env is None else env
    host = _host(env)
    raw = str(env.get(SURFACE_ENV) or "").strip().lower()
    if raw:
        mode, source = raw, "env"
    else:
        path = Path(env.get(SURFACE_CONFIG_ENV) or (Path(home) if home else Path.home()) / ".evolving-profile/tool-surface.json")
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        hosts = config.get("hosts") if isinstance(config.get("hosts"), dict) else {}
        match = next((v for k, v in hosts.items() if str(k).lower() == host), None)
        if match is None:
            match = next((v for k, v in hosts.items() if str(k).lower() in host), None)
        mode, source = (str(match).lower(), "config_host") if match else (str(config.get("default") or "").lower(), "config_default")
        if not mode:
            mode, source = DEFAULT_SURFACE, "repo_default"
    if mode not in SURFACE_MODES:
        return {"mode": DEFAULT_SURFACE, "source": "invalid_value_fallback", "invalid_value": mode[:40], "host": host}
    return {"mode": mode, "source": source, "host": host}


def _hinted(tool: dict) -> dict:
    entry, how = LEGACY_MAP[tool["name"]]
    return {**tool, "description": f"建议改用 {entry}（{how}）；本工具保留为兼容别名，行为不变。\n" + str(tool.get("description") or "")}


def apply_surface(tools: list[dict], mode: str) -> list[dict]:
    """按暴露方式改写 tools/list。facade 隐藏已映射的旧工具（30 个读/知识库工具 + 第二轮并入 ep_write 的 13 个写入/记录工具）。"""
    if mode == "legacy":
        return list(tools)
    if mode == "both":
        return [_hinted(t) if t.get("name") in LEGACY_MAP else t for t in tools] + FACADE_TOOLS
    return FACADE_TOOLS + [t for t in tools if t.get("name") not in LEGACY_MAP]


def instructions_for(mode: str, legacy_text: str) -> str:
    if mode == "facade":
        return contract_text()
    if mode == "both":
        return legacy_text + "\n\n" + "新入口（与上面的旧工具等价，任选其一）：ep_find 找、ep_read 读原文、ep_status 看现状、ep_write 写知识库；旧工具名仍可用。"
    return legacy_text


def estimate_tokens(text: str) -> dict:
    """占用估算口径：CJK 字符按 1 字≈1 token，其余字符按 4 字符≈1 token（经验系数）；可用 tiktoken 时另给 o200k 实数。"""
    cjk = sum(1 for ch in text if "㐀" <= ch <= "鿿" or "＀" <= ch <= "￯" or "　" <= ch <= "〿")
    other = len(text) - cjk
    out = {"chars": len(text), "cjk_chars": cjk, "estimate": round(cjk + other / 4)}
    try:
        import tiktoken
        out["o200k"] = len(tiktoken.get_encoding("o200k_base").encode(text, disallowed_special=()))
    except Exception:  # noqa: BLE001
        pass
    return out


def surface_footprint(tools: list[dict], instructions: str = "") -> dict:
    body = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    return {"tool_count": len(tools), "tools": estimate_tokens(body), "instructions": estimate_tokens(instructions),
            "total": estimate_tokens(body + instructions)}
