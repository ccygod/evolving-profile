"use client";

import { useState } from "react";
import { useEp7 } from "@/lib/use-ep7";
import { ratioText, switchRows, type Json, type ToolUsageChannel, type ToolUsageMerged, type ToolUsageTool } from "@/lib/ep7";
import { Badge, Empty, FilterChip, Gate, PageHeader, Section, Stat, TABLE_CLASS } from "@/components/ep7-ui";
import { formatCount, formatDateTime, useTx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

type Mode = "split" | "merged";

/** 数字 + 灰色占比，两种表共用。 */
function CountWithRatio({ value, whole }: { value: number; whole: number }) {
  return <>{formatCount(value)} <span className="text-[10px] text-muted-foreground">{ratioText(value, whole)}</span></>;
}

function SplitTable({ tools }: { tools: Record<string, ToolUsageTool> }) {
  const tx = useTx();
  const rows = Object.entries(tools);
  if (!rows.length) return <Empty>{tx("窗口内没有工具调用", "No tool calls in this window")}</Empty>;
  return <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[720px]")} data-testid="tool-usage-split">
    <thead><tr><th>{tx("工具名", "Tool")}</th><th>{tx("对应入口", "Entry")}</th><th className="text-right">{tx("调用", "Calls")}</th><th className="text-right">{tx("失败", "Failed")}</th><th className="text-right">{tx("空返回", "Empty")}</th><th className="text-right">{tx("累计返回", "Returned")}</th><th>{tx("最近一次", "Last call")}</th></tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name}>
      <td className="py-2 font-mono text-xs">{name} {row.legacy_name && <Badge>{tx("旧名", "Legacy")}</Badge>}</td>
      <td className="font-mono text-xs">{row.entry ?? "—"}</td>
      <td className="text-right tabular-nums">{formatCount(row.calls)}</td>
      <td className="text-right tabular-nums">{formatCount(row.failed)}</td>
      <td className="text-right tabular-nums"><CountWithRatio value={row.empty} whole={row.calls} /></td>
      <td className="text-right tabular-nums">{formatCount(row.returned)}</td>
      <td className="whitespace-nowrap text-xs text-muted-foreground">{row.last_at ? formatDateTime(row.last_at) : "—"}</td>
    </tr>)}</tbody></table></div>;
}

function MergedTable({ merged }: { merged: Record<string, ToolUsageMerged> }) {
  const tx = useTx();
  const rows = Object.entries(merged);
  if (!rows.length) return <Empty>{tx("窗口内没有工具调用", "No tool calls in this window")}</Empty>;
  return <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[720px]")} data-testid="tool-usage-merged">
    <thead><tr><th>{tx("入口（旧名并入后）", "Entry (legacy merged)")}</th><th className="text-right">{tx("合计调用", "Calls")}</th><th className="text-right">{tx("新名直调", "Via new name")}</th><th className="text-right">{tx("旧名调用", "Via legacy name")}</th><th className="text-right">{tx("失败", "Failed")}</th><th className="text-right">{tx("空返回", "Empty")}</th><th>{tx("用到的旧名", "Legacy names used")}</th></tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name} className="align-top">
      <td className="py-2 font-mono text-xs">{name}</td>
      <td className="text-right font-medium tabular-nums">{formatCount(row.calls)}</td>
      <td className="text-right tabular-nums">{formatCount(row.via_new_name)}</td>
      <td className="whitespace-nowrap text-right tabular-nums"><CountWithRatio value={row.via_legacy_name} whole={row.calls} /></td>
      <td className="text-right tabular-nums">{formatCount(row.failed)}</td>
      <td className="whitespace-nowrap text-right tabular-nums"><CountWithRatio value={row.empty} whole={row.calls} /></td>
      <td className="pl-2 text-xs leading-relaxed text-muted-foreground">{Object.entries(row.legacy_tools).map(([tool, n]) => <span key={tool} className="mr-2 inline-block whitespace-nowrap"><span className="font-mono">{tool}</span> {formatCount(n)}</span>)}{!Object.keys(row.legacy_tools).length && "—"}</td>
    </tr>)}</tbody></table></div>;
}

function ChannelTable({ channels }: { channels: Record<string, ToolUsageChannel> }) {
  const tx = useTx();
  const rows = Object.entries(channels);
  if (!rows.length) return <Empty>{tx("还没有四入口的通道记录（入口模式还是 legacy，或窗口内没有经入口的调用）", "No four-entry channel records yet (entry mode is still legacy, or no calls went through an entry in this window)")}</Empty>;
  return <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[760px]")} data-testid="tool-usage-channels">
    <thead><tr><th>{tx("通道", "Channel")}</th><th className="text-right">{tx("调用", "Calls")}</th><th className="text-right">{tx("超时", "Timed out")}</th><th className="text-right">{tx("失败", "Failed")}</th><th className="text-right">{tx("空返回", "Empty")}</th><th className="text-right">{tx("空而它路命中", "Empty, other hit")}</th><th className="text-right">{tx("耗时 p50 / p90", "Latency p50 / p90")}</th><th>{tx("来自入口", "From entry")}</th></tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name} className="align-top">
      <td className="py-2 font-mono text-xs">{name}{row.kind && <span className="ml-1 text-[10px] text-muted-foreground">{row.kind}</span>}</td>
      <td className="text-right tabular-nums">{formatCount(row.calls)}</td>
      <td className="text-right tabular-nums"><CountWithRatio value={row.timed_out} whole={row.calls} /></td>
      <td className="text-right tabular-nums">{formatCount(row.failed)}</td>
      <td className="text-right tabular-nums"><CountWithRatio value={row.empty} whole={row.calls} /></td>
      <td className="text-right tabular-nums">{formatCount(row.empty_while_other_hit ?? 0)}</td>
      <td className="whitespace-nowrap text-right tabular-nums">{formatCount(row.latency_ms_p50)} / {formatCount(row.latency_ms_p90)} ms</td>
      <td className="text-xs text-muted-foreground">{Object.entries(row.parents).map(([parent, n]) => `${parent} ${formatCount(n)}`).join(tx("、", ", ")) || "—"}</td>
    </tr>)}</tbody></table></div>;
}

function SwitchList({ title, counts }: { title: string; counts: Record<string, number> }) {
  const tx = useTx();
  const rows = switchRows(counts);
  return <div>
    <div className="mb-1.5 text-xs font-medium">{title}</div>
    {rows.length ? <ul className="divide-y divide-border/70 text-xs">{rows.map(([path, n]) => <li key={path} className="flex justify-between gap-3 py-1"><span className="break-all font-mono">{path.replace("→", " → ")}</span><span className="tabular-nums">{formatCount(n)}</span></li>)}</ul>
      : <div className="text-xs text-muted-foreground">{tx("窗口内没有先空后换的情形", "No empty-then-switch cases in this window")}</div>}
  </div>;
}

/** 工具用量：旧名与四入口新名分开看或合并看，通道明细，选错分析（先空后换）。数据全部来自状态服务。 */
export function ToolUsageView() {
  const tx = useTx();
  const state = useEp7("tool-usage");
  const [mode, setMode] = useState<Mode>("merged");
  return <div className="space-y-5" data-testid="tool-usage-view">
    <PageHeader kicker="Tool usage" title={tx("工具用量", "Tool usage")} loading={state.loading}
      intro={tx("宿主调用 EP 工具的次数。四入口（ep_find / ep_read / ep_status / ep_write）上线后，旧工具名仍可调用：“分开看”按调用时用的名字，“合并看”把旧名并到它对应的入口，才看得出迁移进度。入口内部各通道的耗时与命中单列。",
        "How often hosts call EP tools. Legacy tool names still work after the four entries (ep_find / ep_read / ep_status / ep_write) shipped: “Split” groups by the name used, “Merged” folds legacy names into their entry to show migration progress. Per-channel latency and hits are listed separately.")}
      onReload={() => void state.reload()} />
    <Gate state={state}>{(data: Json) => <>
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5" data-guide="tool-usage-overview">
        <Stat label={tx("窗口内调用", "Calls in window")} value={data.total_calls} hint={tx(`近 ${Math.round(data.window_hours / 24)} 天（${data.window_hours} 小时）`, `Last ${Math.round(data.window_hours / 24)} days (${data.window_hours} h)`)} />
        <Stat label={tx("经四入口新名", "Via new entry names")} value={data.entry_calls} hint={ratioText(data.entry_calls, data.total_calls)} />
        <Stat label={tx("仍走旧名", "Still via legacy names")} value={data.legacy_name_calls} hint={ratioText(data.legacy_name_calls, data.total_calls)} />
        <Stat label={tx("通道子记录", "Channel sub-records")} value={data.channel_rows} hint={tx("同一次入口调用的明细，不算独立调用", "Details of one entry call, not separate calls")} />
        <Stat label={tx("入口模式", "Entry mode")} value={Object.keys(data.by_surface ?? {}).join(" / ") || "—"} hint={Object.entries(data.by_surface ?? {}).map(([key, n]) => `${key} ${formatCount(n)}`).join(" · ")} />
      </div>
      <Section guide="tool-usage-by-tool" id="by-tool" title={tx("按工具", "By tool")} hint={tx("两种口径看同一批调用。合并看里，旧名调用算进它对应入口的合计。", "Two views of the same calls. In Merged, legacy-name calls count toward their entry's total.")}
        actions={<div className="flex gap-1.5" data-guide="tool-usage-mode" role="tablist" aria-label={tx("口径", "View")}>
          {([["merged", tx("合并看", "Merged")], ["split", tx("分开看", "Split")]] as const).map(([key, label]) => <FilterChip key={key} testId={`usage-mode-${key}`} active={mode === key} onClick={() => setMode(key)}>{label}</FilterChip>)}
        </div>}>
        {mode === "merged" ? <MergedTable merged={data.merged} /> : <SplitTable tools={data.by_tool} />}
      </Section>
      <Section guide="tool-usage-channels" id="channels" title={tx("通道明细", "Channels")} hint={tx("入口内部并行查的各条通道。“空而它路命中”：这条通道空返回、同一次入口调用里别的通道有结果，说明它这次多查了。", "Channels queried in parallel inside an entry. “Empty, other hit”: this channel returned nothing while another channel in the same call did, so it was an extra lookup.")}>
        <ChannelTable channels={data.by_channel} />
      </Section>
      <Section guide="tool-usage-wrong-choice" id="wrong-choice" title={tx("选错分析", "Wrong-tool analysis")} hint={data.wrong_choice?.definition}>
        <div className="grid gap-6 md:grid-cols-2">
          <SwitchList title={tx("按调用时用的名字", "By name used")} counts={data.wrong_choice?.raw} />
          <SwitchList title={tx("旧名并入入口之后", "After merging legacy names")} counts={data.wrong_choice?.merged} />
        </div>
      </Section>
    </>}</Gate>
  </div>;
}
