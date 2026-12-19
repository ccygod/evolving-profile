// 主模型与备用模型各自的 token 用量：状态服务 /api/ep7/budget 的 member_usage 字段的前端侧取数与归并。
// 读不到（接口失败、没升级、该字段不可用）一律是 null，页面写"未知"，不能当成 0。
import type { Json } from "@/lib/ep7";

export type UsageWindowName = "today" | "d7" | "d14";

export type UsageGroup = {
  key: string; slot: number | null; role: "primary" | "fallback" | "other"; label: string; name: string | null; model: string | null;
  status: "active" | "disabled" | "removed" | null; disabled_reason: string | null;
  input_tokens: number; output_tokens: number; total_tokens: number; calls: number; failed: number; fallback_calls: number; estimated_calls: number;
};

export type UsageWindow = { start_day: string; end_day: string; groups: UsageGroup[]; total: Omit<UsageGroup, "key" | "slot" | "role" | "label" | "name" | "model" | "status" | "disabled_reason">; by_model: Json[] };

export type MemberUsage = {
  available: true; at?: string; timezone?: string; today?: string; complete: boolean;
  sources: Record<string, { available: boolean; reason?: string }>;
  chain: Json[]; windows: Record<UsageWindowName, UsageWindow>;
};

const NUMBER_FIELDS = ["input_tokens", "output_tokens", "total_tokens", "calls", "failed", "fallback_calls", "estimated_calls"] as const;

const isCount = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0;

function validWindow(value: Json): value is UsageWindow {
  return Boolean(value) && Array.isArray(value.groups) && value.groups.every((group: Json) => group && typeof group.key === "string" && NUMBER_FIELDS.every((field) => isCount(group[field])));
}

/** 从 /api/ep7/budget 的返回里取 member_usage；任何一处不对（没升级、不可用、数字缺失）都返回 null，即"未知"。 */
export function memberUsageOf(budget: Json | null | undefined): MemberUsage | null {
  const usage = budget?.member_usage;
  if (!usage || usage.available !== true || !usage.windows) return null;
  for (const name of ["today", "d7", "d14"] as const) if (!validWindow(usage.windows[name])) return null;
  return usage as MemberUsage;
}

/** 某个槽位（0 是主，1 起是备用）在某个窗口里的用量；设置里没有这个槽位时返回 null。 */
export function groupForSlot(usage: MemberUsage | null, window: UsageWindowName, slot: number): UsageGroup | null {
  return usage?.windows[window].groups.find((group) => group.slot === slot) ?? null;
}

export type UsageSplit = { primary: number; fallback: number; other: number; legacy: number; total: number };

/** 今天（或别的窗口）总量里主、备用、链外、未归类各占多少。备用含"旧记录里分不出第几个"的那一组。 */
export function usageSplit(usage: MemberUsage | null, window: UsageWindowName = "today"): UsageSplit | null {
  if (!usage) return null;
  const split: UsageSplit = { primary: 0, fallback: 0, other: 0, legacy: 0, total: 0 };
  for (const group of usage.windows[window].groups) {
    const tokens = group.total_tokens;
    if (group.key === "primary") split.primary += tokens;
    else if (group.role === "fallback") split.fallback += tokens;
    else if (group.key === "legacy_unclassified") split.legacy += tokens;
    else split.other += tokens;
    split.total += tokens;
  }
  return split;
}

/** 占比文字，总量为 0 时不给百分比。 */
export function shareText(part: number, total: number): string {
  return total > 0 ? `${((part / total) * 100).toFixed(part / total >= 0.1 ? 0 : 1)}%` : "—";
}

export type UsageRowKind = "primary" | "fallback" | "fallback_unspecified" | "other" | "legacy";
export type UsageRow = { key: string; kind: UsageRowKind; slot: number | null; name: string | null; model: string | null; disabled: boolean; value: number };

/** 用量构成的行：主供应商、每个备用供应商各一行（设置里有几个就几行，用量为 0 也列出），
 *  再加上有用量时才出现的三类：旧记录里分不出第几个的备用、链外模型、未归类旧记录。 */
export function usageRows(usage: MemberUsage | null, window: UsageWindowName = "today"): UsageRow[] | null {
  if (!usage) return null;
  const rows: UsageRow[] = [];
  const extra: Record<"fallback_unspecified" | "other" | "legacy", number> = { fallback_unspecified: 0, other: 0, legacy: 0 };
  for (const group of usage.windows[window].groups) {
    if (group.slot !== null && group.slot !== undefined && (group.role === "primary" || group.role === "fallback")) {
      rows.push({ key: group.key, kind: group.role, slot: Number(group.slot), name: group.name, model: group.model, disabled: group.status === "disabled", value: group.total_tokens });
    } else if (group.role === "fallback") extra.fallback_unspecified += group.total_tokens;
    else if (group.key === "legacy_unclassified") extra.legacy += group.total_tokens;
    else extra.other += group.total_tokens;
  }
  rows.sort((a, b) => (a.slot ?? 0) - (b.slot ?? 0));
  for (const kind of ["fallback_unspecified", "other", "legacy"] as const) {
    if (extra[kind] > 0) rows.push({ key: kind, kind, slot: null, name: null, model: null, disabled: false, value: extra[kind] });
  }
  return rows;
}
