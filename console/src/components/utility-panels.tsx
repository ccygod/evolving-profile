"use client";

import type { ReactNode } from "react";
import { sampleState, pct, type Json } from "@/lib/ep7";
import { Badge, Empty, Stat, SURFACE_CLASS, TABLE_CLASS, TONE_TEXT } from "@/components/ep7-ui";
import { formatCount, useTx, type Tx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

/** 样本不足时只写一行字，不画任何占比；样本够了才画堆叠条。 */
function ShareBar({ helps, neutral, hurts }: { helps: number; neutral: number; hurts: number }) {
  const tx = useTx();
  const total = helps + neutral + hurts;
  if (!total) return null;
  const part = (value: number) => `${(value / total) * 100}%`;
  return <div className="flex h-2 overflow-hidden rounded-full bg-muted" role="img" aria-label={tx(`有益 ${helps}、无差别 ${neutral}、有害 ${hurts}`, `Helpful ${helps}, no difference ${neutral}, harmful ${hurts}`)}>
    <div style={{ width: part(helps), background: "#10b981" }} /><div style={{ width: part(neutral), background: "#94a3b8" }} /><div style={{ width: part(hurts), background: "#ef4444" }} />
  </div>;
}

function HostRow({ row, minPairs }: { row: Json; minPairs: number }) {
  const tx = useTx();
  const state = sampleState(row.pairs, minPairs, tx);
  return <div className="rounded-lg border border-border p-3" data-testid={`utility-host-${row.family}`}>
    <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
      <div className="text-sm font-medium">{row.family}</div>
      <Badge tone={state.insufficient ? "warn" : "ok"}>{state.insufficient ? tx(`${state.label}，需 ≥ ${minPairs}`, `${state.label}; needs ≥ ${minPairs}`) : state.label}</Badge>
    </div>
    {state.insufficient
      ? <div className="text-xs text-muted-foreground">{tx(`配对太少，不显示占比和净胜率，避免被个别样本误导。已有：有益 ${row.mem_helps} · 无差别 ${row.no_difference} · 有害 ${row.mem_hurts}（另有 ${row.inconclusive} 对无法判定）。`, `Too few pairs to show shares or net win rate. So far: helpful ${row.mem_helps} · no difference ${row.no_difference} · harmful ${row.mem_hurts} (${row.inconclusive} pairs inconclusive).`)}</div>
      : <div className="space-y-2">
        <ShareBar helps={row.mem_helps} neutral={row.no_difference} hurts={row.mem_hurts} />
        <div className="grid gap-2 text-xs md:grid-cols-4">
          <span>{tx("净胜率", "Net win")} <b>{pct(row.net_win_rate)}</b></span><span>{tx("有益", "Helpful")} {pct(row.helpful_share)}</span><span>{tx("无差别", "No difference")} {pct(row.neutral_share)}</span>
          <span>{tx("有害", "Harmful")} {pct(row.harmful_share)}{row.harmful_ci ? tx(`（95% 区间 ${pct(row.harmful_ci[0])}–${pct(row.harmful_ci[1])}）`, ` (95% CI ${pct(row.harmful_ci[0])}–${pct(row.harmful_ci[1])})`) : ""}</span>
        </div>
      </div>}
  </div>;
}

function PassiveRow({ row, minTurns, tx }: { row: Json; minTurns: number; tx: Tx }) {
  const arm = (cell: Json | undefined) => cell ? `${cell.corrected}/${cell.n}（${pct(cell.rate)}）` : "—";
  const n = Math.min(row.injected?.n ?? 0, row.not_injected?.n ?? 0);
  const state = sampleState(n, minTurns, tx);
  return <tr className="align-top">
    <td className="py-2 font-medium">{row.family}</td>
    <td className="tabular-nums">{arm(row.injected)}</td><td className="tabular-nums">{arm(row.not_injected)}</td>
    <td className="text-xs">{state.insufficient
      ? <Badge tone="warn">{tx(`样本不足（较小一组 n=${n}，需 ≥ ${minTurns}）`, `Too few samples (smaller arm n=${n}, needs ≥ ${minTurns})`)}</Badge>
      : row.rate_diff_injected_minus_not ? <span className="tabular-nums">{pct(row.rate_diff_injected_minus_not.diff)}（{tx("95% 区间", "95% CI")} {pct(row.rate_diff_injected_minus_not.ci?.[0])}–{pct(row.rate_diff_injected_minus_not.ci?.[1])}）</span> : "—"}</td>
  </tr>;
}

/** K9 效用看板：主动版（重放配对，反事实）与被动版（回执与结果信号的相关性）。 */
export function UtilityPanel({ data }: { data: Json }) {
  const tx = useTx();
  const hosts = (data.active.hosts as Json[]) ?? [];
  const passive = (data.passive.by_family as Json[]) ?? [];
  const minPairs = data.active.min_pairs_per_host ?? 30;
  const minTurns = data.passive.overall?.min_turns_per_arm ?? 30;
  const inv = data.inventory ?? {};
  return <div className="space-y-6" data-testid="utility-panel">
    <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
      <Stat label={tx(`近 ${data.window_days} 天有回执的轮`, `Turns with receipts, ${data.window_days} days`)} value={inv.turns_with_receipt ?? "—"} hint={tx(`其中注入了记忆 ${formatCount(inv.turns_with_injection)}`, `${formatCount(inv.turns_with_injection)} with injected memory`)} />
      <Stat label={tx("结果信号", "Outcome signals")} value={inv.signals_total ?? "—"} hint={tx(`绑定回执 ${formatCount(inv.signals_with_check_id)} · 覆盖会话 ${formatCount(inv.sessions_covered)}`, `${formatCount(inv.signals_with_check_id)} bound · ${formatCount(inv.sessions_covered)} sessions`)} />
      <Stat label={tx("重放配对", "Replay pairs")} value={data.active.replayed_pairs} hint={data.credits_db_present ? tx("信用库已存在", "Credit store present") : tx("信用库还没建（重放尚未跑过）", "No credit store yet (replay has not run)")} tone={data.active.replayed_pairs ? undefined : "warn"} />
      <Stat label={tx("有信用记录的记忆", "Memories with credit")} value={data.active.memories_with_credit} />
      <Stat label={tx("信用事件", "Credit events")} value={data.active.memory_events} />
    </div>

    <div>
      <div className="mb-2 flex flex-wrap items-center gap-2 text-sm font-semibold">{tx("主动版：各宿主相对“无记忆”的净胜率", "Active: net win rate versus “no memory” per host")} <Badge tone="ok">{tx("可谈因果", "Causal")}</Badge></div>
      <p className="mb-3 text-xs leading-relaxed text-muted-foreground">{tx(`同一轮同一问题，带记忆与不带记忆各重放一次，再由异家族评审比较。净胜率 = (带了才对 − 带了反而错) ÷ 有效配对数；每个宿主至少 ${minPairs} 对才下结论。`, `Each turn is replayed with and without memory and judged by a model from another family. Net win = (right only with memory − wrong only with memory) ÷ valid pairs; each host needs at least ${minPairs} pairs.`)}</p>
      {hosts.length ? <div className="grid gap-3 md:grid-cols-2">{hosts.map((row) => <HostRow key={row.family} row={row} minPairs={minPairs} />)}</div>
        : <Empty>{tx("样本不足（n=0）：还没有重放配对，主动版没有数据。重放默认只 dry-run，由命令行触发后这里才会出现数字。", "Too few samples (n=0): no replay pairs yet. Replay is dry-run by default; numbers appear after it is run from the CLI.")}</Empty>}
    </div>

    <div>
      <div className="mb-2 text-sm font-semibold">{tx("最有害的 10 条记忆", "10 most harmful memories")}</div>
      {(data.active.top_harmful as Json[]).length
        ? <table className={cn(TABLE_CLASS, "text-xs")}><thead><tr><th>{tx("记忆 id", "Memory id")}</th><th>{tx("说明", "Note")}</th></tr></thead>
          <tbody>{(data.active.top_harmful as Json[]).map((row) => <tr key={row.memory_id}><td className="py-1.5 font-mono">{row.memory_id}</td><td>{row.one_line}{row.sample_insufficient && <span className="ml-1"><Badge tone="warn">{tx("样本不足", "Few samples")}</Badge></span>}</td></tr>)}</tbody></table>
        : <Empty>{tx(`没有被记为有害的记忆（n=${data.active.memory_events}）。`, `No memories recorded as harmful (n=${data.active.memory_events}).`)}</Empty>}
    </div>

    <div>
      <div className="mb-2 flex flex-wrap items-center gap-2 text-sm font-semibold">{tx("被动版：注入与事后被纠正的相关性", "Passive: injection versus later correction")} <Badge tone="warn">{tx("只是相关，不是因果", "Correlation, not causation")}</Badge></div>
      <p className="mb-3 text-xs leading-relaxed text-muted-foreground">{data.passive.caveat}{tx(`。统计“被纠正/明确否定/重问”的轮占比，注入组与未注入组各自至少 ${minTurns} 轮才给差值。`, `. Share of turns that were corrected, rejected or re-asked; a difference is shown only when both arms have at least ${minTurns} turns.`)}</p>
      {passive.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[620px]")} data-testid="utility-passive"><thead><tr><th>{tx("宿主家族", "Host family")}</th><th>{tx("注入组 被纠正/轮数", "Injected: corrected / turns")}</th><th>{tx("未注入组 被纠正/轮数", "Not injected: corrected / turns")}</th><th>{tx("差值（注入 − 未注入）", "Difference (injected − not)")}</th></tr></thead>
        <tbody>{passive.map((row) => <PassiveRow key={row.family} row={row} minTurns={minTurns} tx={tx} />)}</tbody></table></div>
        : <Empty>{tx("样本不足（n=0）：窗口内没有符合条件的轮次。", "Too few samples (n=0): no qualifying turns in this window.")}</Empty>}
      {data.passive.dropped_turns && <div className="mt-2 text-[11px] text-muted-foreground">{tx(`已排除：非真实用户提问 ${data.passive.dropped_turns.origin} 轮，所在会话未做信号提取 ${data.passive.dropped_turns.session_not_covered} 轮。`, `Excluded: ${data.passive.dropped_turns.origin} non-user turns, ${data.passive.dropped_turns.session_not_covered} turns in sessions without signal extraction.`)}</div>}
    </div>
  </div>;
}

const methodLabel = (tx: Tx, key: string) => ({
  delta_with_vs_without: tx("有它没它差值", "With vs without"), cross_project_reuse: tx("跨项目复用率", "Cross-project reuse"), no_collateral_damage: tx("不误伤邻近题", "No collateral damage"), rule_density: tx("规则密度", "Rule density"), traceability: tx("可追溯", "Traceability"),
} as Record<string, string>)[key] ?? key;
const METHOD_KEYS = ["delta_with_vs_without", "cross_project_reuse", "no_collateral_damage", "rule_density", "traceability"];

/** I11 方法论质量五项：n 小于门槛时只写“样本不足（n=…）”，数值降为灰色参考，不放大显示。 */
export function MethodQualityCards({ data, min }: { data: Json; min?: number }): ReactNode {
  const tx = useTx();
  return <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5" data-testid="method-quality">{METHOD_KEYS.map((key) => {
    const row = data[key] as Json | undefined;
    const state = sampleState(row?.n, min, tx);
    if (!row) return <Stat key={key} label={methodLabel(tx, key)} value="—" hint={tx("没有数据", "No data")} />;
    return <div key={key} className={cn("p-4", SURFACE_CLASS)} data-testid={`mq-${key}`}>
      <div className="text-xs font-medium text-muted-foreground">{methodLabel(tx, key)}</div>
      {state.insufficient
        ? <><div className={cn("mt-2 text-sm font-semibold", TONE_TEXT.warn)}>{state.label}</div><div className="mt-1 text-xs text-muted-foreground">{tx(`参考值 ${row.value ?? "—"}，样本太少不作结论`, `Reference value ${row.value ?? "—"}; too few samples to conclude`)}</div></>
        : <><div className="mt-2 text-2xl font-semibold tabular-nums">{row.value ?? "—"}</div><div className="mt-1 text-xs text-muted-foreground">{state.label}</div></>}
      {row.basis && <div className="mt-1 line-clamp-3 text-[11px] text-muted-foreground" title={String(row.basis)}>{row.basis}</div>}
    </div>;
  })}</div>;
}
