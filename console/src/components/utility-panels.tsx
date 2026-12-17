"use client";

import type { ReactNode } from "react";
import { sampleState, pct, type Json } from "@/lib/ep7";
import { Badge, Empty, Stat } from "@/components/ep7-ui";

/** 样本不足时只写一行字，不画任何占比；样本够了才画堆叠条。 */
function ShareBar({ helps, neutral, hurts }: { helps: number; neutral: number; hurts: number }) {
  const total = helps + neutral + hurts;
  if (!total) return null;
  const part = (value: number) => `${(value / total) * 100}%`;
  return <div className="flex h-2 overflow-hidden rounded-full bg-muted" role="img" aria-label={`有益 ${helps}、无差别 ${neutral}、有害 ${hurts}`}>
    <div style={{ width: part(helps), background: "#10b981" }} /><div style={{ width: part(neutral), background: "#94a3b8" }} /><div style={{ width: part(hurts), background: "#ef4444" }} />
  </div>;
}

function HostRow({ row, minPairs }: { row: Json; minPairs: number }) {
  const state = sampleState(row.pairs, minPairs);
  return <div className="rounded-lg border p-3" data-testid={`utility-host-${row.family}`}>
    <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
      <div className="text-sm font-medium">{row.family}</div>
      <Badge tone={state.insufficient ? "warn" : "ok"}>{state.insufficient ? `${state.label}，需 ≥ ${minPairs}` : state.label}</Badge>
    </div>
    {state.insufficient
      ? <div className="text-xs text-muted-foreground">配对太少，不显示占比和净胜率，避免被个别样本误导。已有：有益 {row.mem_helps} · 无差别 {row.no_difference} · 有害 {row.mem_hurts}（另有 {row.inconclusive} 对无法判定）。</div>
      : <div className="space-y-2">
        <ShareBar helps={row.mem_helps} neutral={row.no_difference} hurts={row.mem_hurts} />
        <div className="grid gap-2 text-xs md:grid-cols-4">
          <span>净胜率 <b>{pct(row.net_win_rate)}</b></span><span>有益 {pct(row.helpful_share)}</span><span>无差别 {pct(row.neutral_share)}</span>
          <span>有害 {pct(row.harmful_share)}{row.harmful_ci ? `（95% 区间 ${pct(row.harmful_ci[0])}–${pct(row.harmful_ci[1])}）` : ""}</span>
        </div>
      </div>}
  </div>;
}

function PassiveRow({ row, minTurns }: { row: Json; minTurns: number }) {
  const arm = (cell: Json | undefined) => cell ? `${cell.corrected}/${cell.n}（${pct(cell.rate)}）` : "—";
  const n = Math.min(row.injected?.n ?? 0, row.not_injected?.n ?? 0);
  const state = sampleState(n, minTurns);
  return <tr className="border-t align-top">
    <td className="py-1.5 font-medium">{row.family}</td>
    <td className="tabular-nums">{arm(row.injected)}</td><td className="tabular-nums">{arm(row.not_injected)}</td>
    <td className="text-xs">{state.insufficient
      ? <Badge tone="warn">{`样本不足（较小一组 n=${n}，需 ≥ ${minTurns}）`}</Badge>
      : row.rate_diff_injected_minus_not ? <span className="tabular-nums">{pct(row.rate_diff_injected_minus_not.diff)}（95% 区间 {pct(row.rate_diff_injected_minus_not.ci?.[0])}–{pct(row.rate_diff_injected_minus_not.ci?.[1])}）</span> : "—"}</td>
  </tr>;
}

/** K9 效用看板：主动版（重放配对，反事实）与被动版（回执与结果信号的相关性）。 */
export function UtilityPanel({ data }: { data: Json }) {
  const hosts = (data.active.hosts as Json[]) ?? [];
  const passive = (data.passive.by_family as Json[]) ?? [];
  const minPairs = data.active.min_pairs_per_host ?? 30;
  const minTurns = data.passive.overall?.min_turns_per_arm ?? 30;
  const inv = data.inventory ?? {};
  return <div className="space-y-5" data-testid="utility-panel">
    <div className="grid gap-3 md:grid-cols-5">
      <Stat label={`近 ${data.window_days} 天有回执的轮`} value={inv.turns_with_receipt ?? "—"} hint={`其中注入了记忆 ${inv.turns_with_injection ?? "—"}`} />
      <Stat label="结果信号" value={inv.signals_total ?? "—"} hint={`绑定回执 ${inv.signals_with_check_id ?? "—"} · 覆盖会话 ${inv.sessions_covered ?? "—"}`} />
      <Stat label="重放配对" value={data.active.replayed_pairs} hint={data.credits_db_present ? "信用库已存在" : "信用库还没建（重放尚未跑过）"} tone={data.active.replayed_pairs ? undefined : "warn"} />
      <Stat label="有信用记录的记忆" value={data.active.memories_with_credit} />
      <Stat label="信用事件" value={data.active.memory_events} />
    </div>

    <div>
      <div className="mb-2 flex items-center gap-2 text-sm font-semibold">主动版：各宿主相对“无记忆”的净胜率 <Badge tone="ok">可谈因果</Badge></div>
      <p className="mb-2 text-xs text-muted-foreground">同一轮同一问题，带记忆与不带记忆各重放一次，再由异家族评审比较。净胜率 = (带了才对 − 带了反而错) ÷ 有效配对数；每个宿主至少 {minPairs} 对才下结论。</p>
      {hosts.length ? <div className="grid gap-3 md:grid-cols-2">{hosts.map((row) => <HostRow key={row.family} row={row} minPairs={minPairs} />)}</div>
        : <Empty>样本不足（n=0）：还没有重放配对，主动版没有数据。重放默认只 dry-run，由命令行触发后这里才会出现数字。</Empty>}
    </div>

    <div>
      <div className="mb-2 text-sm font-semibold">最有害的 10 条记忆</div>
      {(data.active.top_harmful as Json[]).length
        ? <table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">记忆 id</th><th>说明</th></tr></thead>
          <tbody>{(data.active.top_harmful as Json[]).map((row) => <tr key={row.memory_id} className="border-t"><td className="py-1 font-mono">{row.memory_id}</td><td>{row.one_line}{row.sample_insufficient && <Badge tone="warn">样本不足</Badge>}</td></tr>)}</tbody></table>
        : <Empty>没有被记为有害的记忆（n={data.active.memory_events}）。</Empty>}
    </div>

    <div>
      <div className="mb-2 flex items-center gap-2 text-sm font-semibold">被动版：注入与事后被纠正的相关性 <Badge tone="warn">只是相关，不是因果</Badge></div>
      <p className="mb-2 text-xs text-muted-foreground">{data.passive.caveat}。统计“被纠正/明确否定/重问”的轮占比，注入组与未注入组各自至少 {minTurns} 轮才给差值。</p>
      {passive.length ? <div className="overflow-x-auto"><table className="w-full text-sm" data-testid="utility-passive"><thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">宿主家族</th><th>注入组 被纠正/轮数</th><th>未注入组 被纠正/轮数</th><th>差值（注入 − 未注入）</th></tr></thead>
        <tbody>{passive.map((row) => <PassiveRow key={row.family} row={row} minTurns={minTurns} />)}</tbody></table></div>
        : <Empty>样本不足（n=0）：窗口内没有符合条件的轮次。</Empty>}
      {data.passive.dropped_turns && <div className="mt-2 text-[11px] text-muted-foreground">已排除：非真实用户提问 {data.passive.dropped_turns.origin} 轮，所在会话未做信号提取 {data.passive.dropped_turns.session_not_covered} 轮。</div>}
    </div>
  </div>;
}

const METHOD_LABELS: Record<string, string> = {
  delta_with_vs_without: "有它没它差值", cross_project_reuse: "跨项目复用率", no_collateral_damage: "不误伤邻近题", rule_density: "规则密度", traceability: "可追溯",
};

/** I11 方法论质量五项：n 小于门槛时只写“样本不足（n=…）”，数值降为灰色参考，不放大显示。 */
export function MethodQualityCards({ data, min }: { data: Json; min?: number }): ReactNode {
  return <div className="grid gap-3 md:grid-cols-5" data-testid="method-quality">{Object.keys(METHOD_LABELS).map((key) => {
    const row = data[key] as Json | undefined;
    const state = sampleState(row?.n, min);
    if (!row) return <Stat key={key} label={METHOD_LABELS[key]} value="—" hint="没有数据" />;
    return <div key={key} className="rounded-xl border bg-card p-4" data-testid={`mq-${key}`}>
      <div className="text-xs text-muted-foreground">{METHOD_LABELS[key]}</div>
      {state.insufficient
        ? <><div className="mt-2 text-sm font-semibold text-amber-600">{state.label}</div><div className="mt-1 text-xs text-muted-foreground">参考值 {row.value ?? "—"}，样本太少不作结论</div></>
        : <><div className="mt-2 text-2xl font-semibold">{row.value ?? "—"}</div><div className="mt-1 text-xs text-muted-foreground">{state.label}</div></>}
      {row.basis && <div className="mt-1 line-clamp-3 text-[11px] text-muted-foreground" title={String(row.basis)}>{row.basis}</div>}
    </div>;
  })}</div>;
}
