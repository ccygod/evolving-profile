// EP 7.0 四入口与旧工具名的对照（与 host-adapter/lib/tool_facade_surface.py 的 LEGACY_MAP 保持一致）。
// 暴露方式 both/facade 下宿主调的是 ep_find/ep_read/ep_status/ep_write；旧名仍可调（活动日志 via_alias=true）。
// 统计时旧名与新名既能分开看（按 tool 原名），也能合并看（旧名并到它对应的入口）。
export const ENTRY_TOOLS = ["ep_find", "ep_read", "ep_status", "ep_write"] as const;
export type EntryTool = (typeof ENTRY_TOOLS)[number];

const FIND = ["user_recall", "user_research", "ep_exhaustive_search", "find_sources", "user_preference", "agent_recall",
  "agent_research", "search_scenario_summary", "catalog_search", "catalog_list", "kb_search", "personal_record_search", "rag_search"];
const READ = ["read_source", "read_research", "read_agent_process_memory", "read_scenario_summary", "read_preference_unit",
  "read_preference", "catalog_read", "kb_read"];
const STATUS = ["refresh_runtime_guidance", "kb_status", "kb_reflect", "read_memory_instructions", "memory_check", "scenario_gate"];
const WRITE = ["kb_propose", "kb_note", "kb_ledger", "record_agent_process_draft", "promote_agent_process_memory",
  "record_agent_trajectory", "prepare_agent_process_context", "write_agent_process_workspace", "revalidate_agent_process_memory",
  "evaluate_agent_process_memory", "manage_agent_process_rollout", "record_agent_capability_observation",
  "record_evidence_decision", "update_task_state", "review_operation_risk", "audit_thread_history"];

export const LEGACY_TO_ENTRY: Record<string, EntryTool> = Object.fromEntries([
  ...FIND.map((t) => [t, "ep_find"]), ...READ.map((t) => [t, "ep_read"]),
  ...STATUS.map((t) => [t, "ep_status"]), ...WRITE.map((t) => [t, "ep_write"]),
]) as Record<string, EntryTool>;

export const ENTRY_LABELS: Record<EntryTool, string> = { ep_find: "EP Find", ep_read: "EP Read", ep_status: "EP Status", ep_write: "EP Write" };

/** mcp__<server>__<tool> -> <tool> */
export function bareToolName(tool: unknown): string {
  return String(tool ?? "").split("__").pop() || "";
}

export function isEntryTool(tool: unknown): tool is EntryTool {
  return (ENTRY_TOOLS as readonly string[]).includes(bareToolName(tool));
}

/** 活动日志里四入口按通道写的子记录（record_type=facade_channel，tool 形如 "ep_find:user_recall"）。 */
export function isFacadeChannelRow(row: any): boolean {
  return row?.record_type === "facade_channel" || /^ep_(find|read|status|write):/.test(String(row?.tool ?? ""));
}

/** 合并口径：旧名并到它对应的入口；新名与未映射的工具原样。 */
export function entryOf(tool: unknown, aliasOf?: unknown): string {
  const name = bareToolName(tool);
  if (isEntryTool(name)) return name;
  if (typeof aliasOf === "string" && aliasOf) return aliasOf;
  return LEGACY_TO_ENTRY[name] ?? name;
}

/** 节点/分支按旧工具名配置时，把对应入口名也算进来（ep_find 的通道明细另见子记录）。 */
export function withEntryNames(tools: string[]): string[] {
  const entries = new Set(tools.map((t) => LEGACY_TO_ENTRY[t]).filter(Boolean));
  return [...tools, ...entries];
}
