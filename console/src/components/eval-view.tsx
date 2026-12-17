"use client";

import { useState } from "react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useEp7 } from "@/lib/use-ep7";
import { GROUP_COLORS, GROUP_LABELS, groupDeltas, pct, trendRows, type EvalRun, type Json } from "@/lib/ep7";
import { Badge, BarList, Empty, Gate, PageHeader, Section, Stat, Unavailable, readOnlyNote } from "@/components/ep7-ui";

const GROUP_ORDER = ["dev", "holdout", "anchor", "out_of_bank", "trap"];

function GroupTable({ latest, previous }: { latest?: EvalRun; previous?: EvalRun }) {
  const rows = groupDeltas(latest, previous).sort((a, b) => GROUP_ORDER.indexOf(a.group) - GROUP_ORDER.indexOf(b.group));
  if (!rows.length) return <Empty>没有分组数据</Empty>;
  return <table className="w-full text-sm" data-testid="eval-group-table">
    <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">分组</th><th>通过 / 题数</th><th>命中率</th><th>95% 区间</th><th>上一次</th><th>变化（百分点）</th></tr></thead>
    <tbody>{rows.map((row) => <tr key={row.group} className="border-t">
      <td className="py-1.5"><span className="mr-2 inline-block h-2.5 w-2.5 rounded-full" style={{ background: GROUP_COLORS[row.group] }} />{GROUP_LABELS[row.group] ?? row.group}</td>
      <td className="tabular-nums">{row.pass ?? "—"} / {row.cases ?? "—"}</td>
      <td className="font-medium tabular-nums">{pct(row.rate)}</td>
      <td className="tabular-nums text-muted-foreground">{row.ci95 ? `${pct(row.ci95[0], 0)} – ${pct(row.ci95[1], 0)}` : "—"}</td>
      <td className="tabular-nums text-muted-foreground">{pct(row.previous)}</td>
      <td className={`tabular-nums ${row.delta == null ? "" : row.delta < 0 ? "text-red-600" : row.delta > 0 ? "text-emerald-600" : ""}`}>{row.delta == null ? "—" : `${row.delta > 0 ? "+" : ""}${row.delta}`}</td>
    </tr>)}</tbody>
  </table>;
}

function EvalSection() {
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
      <section className="grid gap-3 md:grid-cols-4">
        <Stat label="最近一次全量运行" value={latest?.label ?? "—"} hint={`${latest?.at?.slice(0, 16).replace("T", " ") ?? ""} · ${latest?.questions ?? 0} 题 · 提交 ${latest?.commit ?? "—"}`} />
        <Stat label="总命中率" value={pct(latest?.overall?.rate)} hint={latest?.overall?.ci95 ? `95% 区间 ${pct(latest.overall.ci95[0], 0)} – ${pct(latest.overall.ci95[1], 0)}` : undefined} />
        <Stat label="对朴素基线净值" value={base?.net != null ? (base.net > 0 ? `+${base.net}` : base.net) : "—"} tone={base?.verdict === "pass" ? "ok" : base?.verdict ? "bad" : undefined}
          hint={`系统 ${pct(base?.system_rate)} · 基线 ${pct(base?.baseline_rate)} · 裁决 ${base?.verdict ?? "—"}`} />
        <Stat label="锚点题未过" value={(data.anchors_failed as string[]).length} tone={(data.anchors_failed as string[]).length ? "bad" : "ok"} hint={`结论：${latest?.conclusion ?? "—"}（锚点必须全过）`} />
      </section>

      <Section title="各分组命中率走势" hint={`按运行顺序排列，共 ${rows.length} 次${small ? "（含小样本冒烟运行）" : `全量运行；已隐藏 ${runs.length - comparable.length} 次小样本运行`}。参数只看开发集定，留出集单独报。`}
        actions={<label className="flex items-center gap-1.5 text-xs text-muted-foreground"><input type="checkbox" checked={small} onChange={(event) => setSmall(event.target.checked)} />含小样本运行</label>}>
        {rows.length ? <div className="h-72" data-testid="eval-trend"><ResponsiveContainer width="100%" height="100%"><LineChart data={rows}>
          <CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="index" tick={{ fontSize: 11 }} label={{ value: "运行序号", position: "insideBottomRight", offset: -2, fontSize: 11 }} />
          <YAxis domain={[0, 1]} tick={{ fontSize: 11 }} tickFormatter={(value) => `${Math.round(Number(value) * 100)}%`} />
          <Tooltip formatter={(value, name) => [pct(typeof value === "number" ? value : null), String(name)]} labelFormatter={(index) => { const row = rows[Number(index) - 1]; return row ? `#${index} · ${row.label} · ${String(row.at).slice(0, 16).replace("T", " ")}` : String(index); }} />
          <Legend />
          <Line isAnimationActive={false} dataKey="overall" name="总体" stroke="#0f172a" strokeWidth={2.5} dot connectNulls />
          {groups.map((group) => <Line isAnimationActive={false} key={group} dataKey={group} name={GROUP_LABELS[group] ?? group} stroke={GROUP_COLORS[group]} dot={false} connectNulls />)}
          <Line isAnimationActive={false} dataKey="baseline" name="朴素基线" stroke="#94a3b8" strokeDasharray="5 4" dot={false} connectNulls />
        </LineChart></ResponsiveContainer></div> : <Empty>还没有全量运行记录</Empty>}
      </Section>

      <Section title="当前与上一次、与基线对比" hint="变化按百分点计；陷阱题与库外题的“命中率”是拒答/不误答的反向指标，以评测说明为准。">
        <GroupTable latest={latest} previous={previous} />
      </Section>

      <section className="grid gap-4 xl:grid-cols-2">
        <Section title="未过的锚点题" hint="只给题目 id，不展示题面。最新一次未过的在上，右侧是累计未过次数。" id="anchors">
          {(data.anchors_failed as string[]).length ? <div className="flex flex-wrap gap-2" data-testid="eval-anchors-failed">
            {(data.anchors_failed as string[]).map((id) => <Badge key={id} tone="bad">{id}</Badge>)}</div> : <Empty>最近一次锚点题全部通过</Empty>}
          {(data.anchor_failure_runs as Array<{ id: string; runs: number; of: number }>).length > 0 && <div className="mt-4">
            <div className="mb-2 text-xs text-muted-foreground">历史上未过过的锚点题（未过次数 / 全量运行次数）</div>
            <BarList rows={(data.anchor_failure_runs as Array<{ id: string; runs: number; of: number }>).map((row) => ({ label: row.id, value: row.runs }))} color="#ef4444" suffix={` / ${comparable.length}`} />
          </div>}
        </Section>
        <Section title="返回体积与延迟" hint="每次运行的中位数与 P95；体积是返回给宿主的字符数，括号内为估算 Token。">
          <div className="max-h-72 overflow-auto"><table className="w-full text-xs" data-testid="eval-payload-table">
            <thead><tr className="text-left text-muted-foreground"><th className="py-1">运行</th><th>体积 p50</th><th>体积 p95</th><th>Token p50</th><th>延迟 p50</th><th>延迟 p95</th></tr></thead>
            <tbody>{comparable.slice().reverse().map((run) => <tr key={run.file} className="border-t"><td className="py-1">{run.label}<div className="text-[10px] text-muted-foreground">{run.at.slice(5, 16).replace("T", " ")}</div></td>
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
  const state = useEp7("turn-traces");
  return <Section id="turn-traces" title="回执轨迹" hint="每一轮注入与工具调用都有回执（候选集、分数、策略、代码版本）。这里只汇总计数，条目只显示回执 id 前缀。">
    <Gate state={state}>{(data: Json) => <div className="space-y-4">
      <div className="grid gap-3 md:grid-cols-4">
        <Stat label={`近 ${data.window_days} 天投递`} value={data.totals.injection ?? 0} hint={`工具调用 ${data.totals.tool_call ?? 0}`} />
        <Stat label="平均投递条数" value={data.injected_avg ?? "—"} hint={`其中 ${data.injected_zero} 次未投递`} />
        <Stat label="平均候选数" value={data.candidates_avg ?? "—"} />
        <Stat label="覆盖宿主" value={Object.keys(data.by_host).length} />
      </div>
      <div className="grid gap-4 xl:grid-cols-3">
        <div><div className="mb-2 text-xs font-medium">按宿主</div><BarList rows={Object.entries(data.by_host as Record<string, number>).map(([label, value]) => ({ label, value }))} /></div>
        <div><div className="mb-2 text-xs font-medium">按模型标识</div><BarList color="#8b5cf6" rows={Object.entries(data.by_model as Record<string, number>).map(([label, value]) => ({ label, value }))} /></div>
        <div><div className="mb-2 text-xs font-medium">按检索动作</div><BarList color="#10b981" rows={Object.entries(data.by_action as Record<string, number>).map(([label, value]) => ({ label, value }))} /></div>
      </div>
      <div className="max-h-64 overflow-auto"><table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">时间</th><th>回执</th><th>宿主</th><th>动作</th><th>候选</th><th>投递</th><th>来源</th></tr></thead>
        <tbody>{(data.recent as Json[]).map((row) => <tr key={`${row.at}${row.check}`} className="border-t"><td className="py-1 tabular-nums">{String(row.at).slice(5, 19).replace("T", " ")}</td><td className="font-mono">{row.check}</td><td>{row.host}</td><td>{row.action}</td><td className="tabular-nums">{row.candidates ?? "—"}</td><td className="tabular-nums">{row.injected}</td><td>{row.origin}</td></tr>)}</tbody></table></div>
    </div>}</Gate>
  </Section>;
}

function UtilitySection() {
  const state = useEp7("utility");
  return <Section id="utility" title="效用看板（K9）" hint="各宿主相对“无记忆”的净胜率、有益/无效/有害占比、最有害的 10 条。">
    {state.data && state.data.available === false
      ? <div className="space-y-2"><Unavailable reason={state.data.reason} />
        {(state.data.panels as string[] | undefined)?.length ? <ul className="list-inside list-disc text-xs text-muted-foreground">{(state.data.panels as string[]).map((panel) => <li key={panel}>{panel}</li>)}</ul> : null}</div>
      : <Gate state={state}>{(data: Json) => <pre className="max-h-64 overflow-auto rounded bg-muted p-2 text-xs">{JSON.stringify(data, null, 1)}</pre>}</Gate>}
  </Section>;
}

export function EvalView() {
  const state = useEp7("eval");
  return <div className="space-y-5" data-testid="eval-view">
    <PageHeader kicker="Evaluation · 评测" title="评测" intro={<>记忆侧黄金题集的每次运行：分组命中率与置信区间、相对朴素基线的净值、返回体积与延迟、未过的锚点题 id。题面与记忆原文不出现在页面里。{readOnlyNote}</>} onReload={() => void state.reload()} />
    <EvalSection />
    <TraceSection />
    <UtilitySection />
  </div>;
}
