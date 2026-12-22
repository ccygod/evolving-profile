"use client";

import { useState } from "react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useEp7 } from "@/lib/use-ep7";
import { GROUP_COLORS, GROUP_LABELS, GROUP_LABELS_EN, groupDeltas, pct, trendRows, type EvalRun, type Json } from "@/lib/ep7";
import { UtilityPanel } from "@/components/utility-panels";
import { SampleGatesSection } from "@/components/sample-gates-panel";
import { Badge, BarList, Empty, Gate, PageHeader, ReadOnlyNote, Section, Stat, TABLE_CLASS, TONE_TEXT } from "@/components/ep7-ui";
import { formatCount, formatDateTime, useTx, type Tx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

const groupLabel = (tx: Tx, group: string) => (tx("zh", "en") === "zh" ? GROUP_LABELS : GROUP_LABELS_EN)[group] ?? group;

const GROUP_ORDER = ["dev", "holdout", "anchor", "out_of_bank", "trap"];

function GroupTable({ latest, previous }: { latest?: EvalRun; previous?: EvalRun }) {
  const tx = useTx();
  const rows = groupDeltas(latest, previous).sort((a, b) => GROUP_ORDER.indexOf(a.group) - GROUP_ORDER.indexOf(b.group));
  if (!rows.length) return <Empty>{tx("没有分组数据", "No group data")}</Empty>;
  return <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[560px]")} data-testid="eval-group-table">
    <thead><tr><th>{tx("分组", "Group")}</th><th>{tx("通过 / 题数", "Passed / cases")}</th><th>{tx("命中率", "Hit rate")}</th><th>{tx("95% 区间", "95% CI")}</th><th>{tx("上一次", "Previous")}</th><th>{tx("变化（百分点）", "Change (pp)")}</th></tr></thead>
    <tbody>{rows.map((row) => <tr key={row.group}>
      <td className="py-2"><span className="mr-2 inline-block h-2.5 w-2.5 rounded-full" style={{ background: GROUP_COLORS[row.group] }} />{groupLabel(tx, row.group)}</td>
      <td className="tabular-nums">{row.pass ?? "—"} / {row.cases ?? "—"}</td>
      <td className="font-medium tabular-nums">{pct(row.rate)}</td>
      <td className="tabular-nums text-muted-foreground">{row.ci95 ? `${pct(row.ci95[0], 0)} – ${pct(row.ci95[1], 0)}` : "—"}</td>
      <td className="tabular-nums text-muted-foreground">{pct(row.previous)}</td>
      <td className={`tabular-nums ${row.delta == null ? "" : row.delta < 0 ? TONE_TEXT.bad : row.delta > 0 ? TONE_TEXT.ok : ""}`}>{row.delta == null ? "—" : `${row.delta > 0 ? "+" : ""}${row.delta}`}</td>
    </tr>)}</tbody>
  </table></div>;
}

function EvalSection() {
  const tx = useTx();
  const state = useEp7("eval");
  const [small, setSmall] = useState(false);
  return <Gate state={state}>{(data: Json) => {
    const runs: EvalRun[] = data.runs;
    const comparable = runs.filter((run) => run.comparable);
    const latest = runs.find((run) => run.file === data.latest);
    const previous = runs.find((run) => run.file === data.previous);
    const rows = trendRows(runs, small);
    const groups = GROUP_ORDER.filter((group) => runs.some((run) => run.groups[group]));
    const base = latest?.baseline;
    return <div className="space-y-4">
      <section className="grid grid-cols-2 gap-3 xl:grid-cols-4" data-guide="eval-latest-run">
        <Stat label={tx("最近一次全量运行", "Latest full run")} value={<span className="text-lg">{latest?.label ?? "—"}</span>} hint={`${latest?.at ? formatDateTime(latest.at) : ""} · ${tx(`${latest?.questions ?? 0} 题`, `${latest?.questions ?? 0} cases`)} · ${tx("提交", "commit")} ${latest?.commit ?? "—"}`} />
        <Stat label={tx("总命中率", "Overall hit rate")} value={pct(latest?.overall?.rate)} hint={latest?.overall?.ci95 ? `${tx("95% 区间", "95% CI")} ${pct(latest.overall.ci95[0], 0)} – ${pct(latest.overall.ci95[1], 0)}` : undefined} />
        <Stat label={tx("对朴素基线净值", "Net vs naive baseline")} value={base?.paired && base?.net != null ? (base.net > 0 ? `+${base.net}` : base.net) : "—"} tone={!base?.paired ? undefined : base.verdict === "pass" ? "ok" : base.verdict ? "bad" : undefined}
          hint={`${tx("系统", "System")} ${pct(base?.system_rate)} · ${tx("基线", "baseline")} ${pct(base?.baseline_rate)} · ${tx("裁决", "verdict")} ${base?.verdict ?? "—"}`} />
        <Stat label={tx("锚点题未过", "Anchors failed")} value={(data.anchors_failed as string[]).length} tone={(data.anchors_failed as string[]).length ? "bad" : "ok"} hint={data.anchors_run ? tx(`取自 ${formatDateTime(data.anchors_run.at)} 那次运行，共 ${data.anchors_run.cases ?? "—"} 道锚点（最近的运行可能没跑锚点）`, `From the ${formatDateTime(data.anchors_run.at)} run, ${data.anchors_run.cases ?? "—"} anchors (newer runs may skip anchors)`) : tx("还没有跑过锚点题", "No anchor run yet")} />
      </section>

      <Section guide="eval-trend" title={tx("各分组命中率走势", "Hit rate by group")} hint={tx(`按运行顺序排列，共 ${rows.length} 次${small ? "（含小样本冒烟运行）" : `全量运行；已隐藏 ${runs.length - comparable.length} 次小样本运行`}。参数只看开发集定，留出集单独报。`, `In run order, ${rows.length} runs${small ? " (including small smoke runs)" : `; ${runs.length - comparable.length} small runs hidden`}. Parameters are tuned on dev only; holdout is reported separately.`)}
        actions={<label className="flex items-center gap-1.5 text-xs text-muted-foreground"><input type="checkbox" className="accent-primary" checked={small} onChange={(event) => setSmall(event.target.checked)} />{tx("含小样本运行", "Include small runs")}</label>}>
        {rows.length ? <div className="h-72" data-testid="eval-trend"><ResponsiveContainer width="100%" height="100%"><LineChart data={rows}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" /><XAxis dataKey="index" stroke="var(--muted-foreground)" tick={{ fontSize: 11 }} label={{ value: tx("运行序号", "Run #"), position: "insideBottomRight", offset: -2, fontSize: 11 }} />
          <YAxis domain={[0, 1]} stroke="var(--muted-foreground)" tick={{ fontSize: 11 }} tickFormatter={(value) => `${Math.round(Number(value) * 100)}%`} />
          <Tooltip contentStyle={{ background: "var(--popover)", border: "1px solid var(--border)", borderRadius: 8, fontSize: 12, color: "var(--popover-foreground)" }} formatter={(value, name) => [pct(typeof value === "number" ? value : null), String(name)]} labelFormatter={(index) => { const row = rows[Number(index) - 1]; return row ? `#${index} · ${row.label} · ${String(row.at).slice(0, 16).replace("T", " ")}` : String(index); }} />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          <Line isAnimationActive={false} dataKey="overall" name={tx("总体", "Overall")} stroke="var(--foreground)" strokeWidth={2.5} dot connectNulls />
          {groups.map((group) => <Line isAnimationActive={false} key={group} dataKey={group} name={groupLabel(tx, group)} stroke={GROUP_COLORS[group]} dot={false} connectNulls />)}
          <Line isAnimationActive={false} dataKey="baseline" name={tx("朴素基线", "Naive baseline")} stroke="#94a3b8" strokeDasharray="5 4" dot={false} connectNulls />
        </LineChart></ResponsiveContainer></div> : <Empty>{tx("还没有全量运行记录", "No full runs yet")}</Empty>}
      </Section>

      <Section guide="eval-compare" title={tx("当前与上一次、与基线对比", "Latest vs previous and baseline")} hint={tx("变化按百分点计；陷阱题与库外题的“命中率”是拒答/不误答的反向指标，以评测说明为准。", "Changes are in percentage points. For trap and out-of-bank groups, “hit rate” means correctly declining, per the eval notes.")}>
        <GroupTable latest={latest} previous={previous} />
      </Section>

      <section className="grid gap-4 xl:grid-cols-2">
        <Section guide="eval-anchors" title={tx("未过的锚点题", "Failed anchors")} hint={tx("只给题目 id，不展示题面。最新一次未过的在上，右侧是累计未过次数。", "Case ids only, no question text. Latest failures on top; the right column counts failures over time.")} id="anchors">
          {(data.anchors_failed as string[]).length ? <div className="flex flex-wrap gap-2" data-testid="eval-anchors-failed">
            {(data.anchors_failed as string[]).map((id) => <Badge key={id} tone="bad">{id}</Badge>)}</div> : <Empty>{tx("最近一次锚点题全部通过", "All anchors passed in the latest run")}</Empty>}
          {(data.anchor_failure_runs as Array<{ id: string; runs: number; of: number }>).length > 0 && <div className="mt-4">
            <div className="mb-2 text-xs text-muted-foreground">{tx("历史上未过过的锚点题（未过次数 / 全量运行次数）", "Anchors that ever failed (failures / full runs)")}</div>
            <BarList rows={(data.anchor_failure_runs as Array<{ id: string; runs: number; of: number }>).map((row) => ({ label: row.id, value: row.runs }))} color="#ef4444" suffix={` / ${comparable.length}`} />
          </div>}
        </Section>
        <Section title={tx("返回体积与延迟", "Payload size and latency")} hint={tx("每次运行的中位数与 P95；体积是返回给宿主的字符数（字符），Token 为估算值。", "Median and P95 per run; size is characters returned to the host, tokens are estimated.")}>
          <div className="max-h-72 overflow-auto"><table className={cn(TABLE_CLASS, "text-xs [&_td]:text-right [&_td:first-child]:text-left [&_th]:text-right [&_th:first-child]:text-left")} data-testid="eval-payload-table">
            <thead className="sticky top-0 bg-card"><tr><th>{tx("运行", "Run")}</th><th>{tx("体积 p50", "Size p50")}</th><th>{tx("体积 p95", "Size p95")}</th><th>Token p50</th><th>{tx("延迟 p50", "Latency p50")}</th><th>{tx("延迟 p95", "Latency p95")}</th></tr></thead>
            <tbody>{comparable.slice().reverse().map((run) => <tr key={run.file}><td className="py-1.5"><span className="font-mono">{run.label}</span><div className="text-[10px] text-muted-foreground">{formatDateTime(run.at)}</div></td>
              <td className="tabular-nums">{run.payload_chars.p50?.toLocaleString() ?? "—"}</td><td className="tabular-nums">{run.payload_chars.p95?.toLocaleString() ?? "—"}</td>
              <td className="tabular-nums">{run.payload_tokens_est.p50?.toLocaleString() ?? "—"}</td>
              <td className="tabular-nums">{run.latency_ms.p50 != null ? `${Math.round(run.latency_ms.p50)} ms` : "—"}</td><td className="tabular-nums">{run.latency_ms.p95 != null ? `${Math.round(run.latency_ms.p95)} ms` : "—"}</td></tr>)}</tbody>
          </table></div>
        </Section>
      </section>
    </div>;
  }}</Gate>;
}

function TraceSection() {
  const tx = useTx();
  const state = useEp7("turn-traces");
  return <Section guide="eval-turn-traces" id="turn-traces" title={tx("回执轨迹", "Turn receipts")} hint={tx("每一轮注入与工具调用都有回执（候选集、分数、策略、代码版本）。这里只汇总计数，条目只显示回执 id 前缀。", "Every injection and tool call leaves a receipt (candidates, scores, policy, code version). Only counts are summarized here; entries show receipt id prefixes.")}>
    <Gate state={state}>{(data: Json) => <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <Stat label={tx(`近 ${data.window_days} 天投递`, `Injections, last ${data.window_days} days`)} value={data.totals.injection ?? 0} hint={tx(`工具调用 ${formatCount(data.totals.tool_call ?? 0)}${data.probe_injections ? ` · 另有 ${formatCount(data.probe_injections)} 次测试探针未计入` : ""}`, `Tool calls ${formatCount(data.totals.tool_call ?? 0)}${data.probe_injections ? ` · ${formatCount(data.probe_injections)} test probes excluded` : ""}`)} />
        <Stat label={tx("平均投递条数", "Avg items injected")} value={data.injected_avg ?? "—"} hint={tx(`其中 ${data.injected_zero} 次未投递`, `${data.injected_zero} turns injected nothing`)} />
        <Stat label={tx("平均候选数", "Avg candidates")} value={data.candidates_avg ?? "—"} />
        <Stat label={tx("覆盖宿主", "Hosts")} value={Object.keys(data.by_host).length} />
      </div>
      <div className="grid gap-4 xl:grid-cols-3">
        <div><div className="mb-2 text-xs font-medium">{tx("按宿主", "By host")}</div><BarList rows={Object.entries(data.by_host as Record<string, number>).map(([label, value]) => ({ label, value }))} /></div>
        <div><div className="mb-2 text-xs font-medium">{tx("按模型标识", "By model")}</div><BarList color="#8b5cf6" rows={Object.entries(data.by_model as Record<string, number>).map(([label, value]) => ({ label, value }))} /></div>
        <div><div className="mb-2 text-xs font-medium">{tx("按检索动作", "By retrieval action")}</div><BarList color="#10b981" rows={Object.entries(data.by_action as Record<string, number>).map(([label, value]) => ({ label, value }))} /></div>
      </div>
      <div className="max-h-64 overflow-auto"><table className={cn(TABLE_CLASS, "text-xs")}><thead className="sticky top-0 bg-card"><tr><th>{tx("时间", "Time")}</th><th>{tx("回执", "Receipt")}</th><th>{tx("宿主", "Host")}</th><th>{tx("动作", "Action")}</th><th>{tx("候选", "Candidates")}</th><th>{tx("投递", "Injected")}</th><th>{tx("来源", "Origin")}</th></tr></thead>
        <tbody>{(data.recent as Json[]).map((row) => <tr key={`${row.at}${row.check}`}><td className="whitespace-nowrap py-1.5 tabular-nums">{formatDateTime(row.at, true)}</td><td className="font-mono">{row.check}</td><td>{row.host}</td><td>{row.action}</td><td className="tabular-nums">{row.candidates ?? "—"}</td><td className="tabular-nums">{row.injected}</td><td>{row.origin}</td></tr>)}</tbody></table></div>
    </div>}</Gate>
  </Section>;
}

function UtilitySection() {
  const tx = useTx();
  const state = useEp7("utility");
  return <Section guide="eval-utility" id="utility" title={tx("效用看板（K9）", "Utility board (K9)")} hint={tx("各宿主相对“无记忆”的净胜率、有益/无效/有害占比、最有害的 10 条。样本不足时只写样本量，不画占比。", "Per-host net win rate versus “no memory”, helpful / neutral / harmful shares, and the 10 most harmful items. With too few samples only the sample size is shown.")}>
    <Gate state={state}>{(data: Json) => <UtilityPanel data={data} />}</Gate>
  </Section>;
}

export function EvalView() {
  const tx = useTx();
  const state = useEp7("eval");
  return <div className="space-y-5" data-testid="eval-view">
    <PageHeader kicker="Evaluation" title={tx("评测", "Evaluation")} loading={state.loading} intro={<>{tx("记忆侧黄金题集的每次运行：分组命中率与置信区间、相对朴素基线的净值、返回体积与延迟、未过的锚点题 id。题面与记忆原文不出现在页面里。", "Every run of the memory golden set: per-group hit rate with confidence intervals, net value over a naive baseline, payload size and latency, and failed anchor ids. Questions and memory text never appear on this page.")}<ReadOnlyNote /></>} onReload={() => void state.reload()} />
    <EvalSection />
    <TraceSection />
    <UtilitySection />
    <SampleGatesSection />
  </div>;
}
