// EP 7.0 只读投影的前端侧：资源白名单、类型、取数 hook 和几个纯函数（便于单测）。
export const EP7_RESOURCES = [
  "overview", "eval", "turn-traces", "outcome-signals", "supersession", "preference-governance",
  "kb-governance", "evolution", "episodes", "budget", "utility",
] as const;
export type Ep7Resource = (typeof EP7_RESOURCES)[number];

// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type Json = any;

export type EvalGroup = { cases: number | null; pass: number | null; rate: number | null; ci95: [number, number] | null };
export type EvalRun = {
  file: string; at: string; label: string; commit: string | null; questions: number; conclusion: string | null; comparable: boolean;
  overall: EvalGroup | null; groups: Record<string, EvalGroup>;
  baseline: { system_rate: number | null; baseline_rate: number | null; net: number | null; verdict: string | null } | null;
  payload_chars: { p50: number | null; p95: number | null }; latency_ms: { p50: number | null; p95: number | null };
  payload_tokens_est: { p50: number | null; p95: number | null };
  anchors_failed: string[]; trap_alarms: number;
};

export const GROUP_LABELS: Record<string, string> = { dev: "开发集", holdout: "留出集", anchor: "历史锚点", out_of_bank: "库外题", trap: "陷阱题" };
export const GROUP_COLORS: Record<string, string> = { dev: "#2563eb", holdout: "#10b981", anchor: "#f59e0b", out_of_bank: "#8b5cf6", trap: "#ef4444" };

/** 趋势图数据：每次运行一行，每个分组一列命中率；默认只画全量（comparable）运行。 */
export function trendRows(runs: EvalRun[], includeSmall = false) {
  return runs.filter((run) => includeSmall || run.comparable).map((run, index) => ({
    index: index + 1, at: run.at, label: run.label, file: run.file, overall: run.overall?.rate ?? null,
    baseline: run.baseline?.baseline_rate ?? null,
    ...Object.fromEntries(Object.entries(run.groups).map(([group, row]) => [group, row.rate])),
  }));
}

/** 当前（最新全量）与上一次的分组对比：delta 为百分点差。 */
export function groupDeltas(latest: EvalRun | undefined, previous: EvalRun | undefined) {
  if (!latest) return [];
  return Object.entries(latest.groups).map(([group, row]) => {
    const before = previous?.groups[group]?.rate;
    return { group, rate: row.rate, cases: row.cases, pass: row.pass, ci95: row.ci95, previous: before ?? null,
      delta: row.rate != null && before != null ? Math.round((row.rate - before) * 1000) / 10 : null };
  });
}

export type Mechanism = {
  id: string; name: string; category: string; kind: string; class: "补偿类" | "不变类"; judgement: string | null; compensates: string | null;
  does: string | null; verified_basis: string | null; switch: { type: string | null; key: string | null; off: string | null }; default_on_tiers: string[];
  last_verified: string | null; expires: string | null; expired: boolean; dormant: boolean; sunset_advice: { action: string; reason: string } | null;
};

export type MechanismFilter = "all" | "补偿类" | "不变类" | "expiring" | "advice";

export function filterMechanisms(rows: Mechanism[], filter: MechanismFilter, today = new Date(), soonDays = 30): Mechanism[] {
  const horizon = today.getTime() + soonDays * 86_400_000;
  switch (filter) {
    case "补偿类": case "不变类": return rows.filter((row) => row.class === filter);
    case "expiring": return rows.filter((row) => row.expires && (row.expired || Date.parse(row.expires) <= horizon));
    case "advice": return rows.filter((row) => row.sunset_advice || row.dormant);
    default: return rows;
  }
}

export function daysUntil(date: string | null, today = new Date()): number | null {
  if (!date) return null;
  const target = Date.parse(date);
  return Number.isNaN(target) ? null : Math.round((target - today.getTime()) / 86_400_000);
}

export const pct = (value: number | null | undefined, digits = 1) => (value == null ? "—" : `${(value * 100).toFixed(digits)}%`);
