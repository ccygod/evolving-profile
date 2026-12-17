"use client";

import { useState } from "react";
import { useEp7 } from "@/lib/use-ep7";
import { ratioText, switchRows, type Json, type ToolUsageChannel, type ToolUsageMerged, type ToolUsageTool } from "@/lib/ep7";
import { Badge, Empty, Gate, PageHeader, Section, Stat } from "@/components/ep7-ui";

type Mode = "split" | "merged";

function SplitTable({ tools }: { tools: Record<string, ToolUsageTool> }) {
  const rows = Object.entries(tools);
  if (!rows.length) return <Empty>窗口内没有工具调用</Empty>;
  return <div className="overflow-x-auto"><table className="w-full text-sm [&_td]:pr-3 [&_th]:pr-3" data-testid="tool-usage-split">
    <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">工具名</th><th>对应入口</th><th>调用</th><th>失败</th><th>空返回</th><th>累计返回</th><th>最近一次</th></tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name} className="border-t">
      <td className="py-1.5 font-mono text-xs">{name} {row.legacy_name && <Badge>旧名</Badge>}</td>
      <td className="font-mono text-xs">{row.entry ?? "—"}</td>
      <td className="tabular-nums">{row.calls}</td>
      <td className="tabular-nums">{row.failed}</td>
      <td className="tabular-nums">{row.empty} <span className="text-[10px] text-muted-foreground">{ratioText(row.empty, row.calls)}</span></td>
      <td className="tabular-nums">{row.returned}</td>
      <td className="text-xs text-muted-foreground">{row.last_at?.slice(0, 19).replace("T", " ") ?? "—"}</td>
    </tr>)}</tbody></table></div>;
}

function MergedTable({ merged }: { merged: Record<string, ToolUsageMerged> }) {
  const rows = Object.entries(merged);
  if (!rows.length) return <Empty>窗口内没有工具调用</Empty>;
  return <div className="overflow-x-auto"><table className="w-full text-sm [&_td]:pr-3 [&_th]:pr-3" data-testid="tool-usage-merged">
    <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">入口（旧名并入后）</th><th>合计调用</th><th>新名直调</th><th>旧名调用</th><th>失败</th><th>空返回</th><th>用到的旧名</th></tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name} className="border-t align-top">
      <td className="py-1.5 font-mono text-xs">{name}</td>
      <td className="tabular-nums">{row.calls}</td>
      <td className="tabular-nums">{row.via_new_name}</td>
      <td className="tabular-nums">{row.via_legacy_name} <span className="text-[10px] text-muted-foreground">{ratioText(row.via_legacy_name, row.calls)}</span></td>
      <td className="tabular-nums">{row.failed}</td>
      <td className="tabular-nums">{row.empty} <span className="text-[10px] text-muted-foreground">{ratioText(row.empty, row.calls)}</span></td>
      <td className="text-xs text-muted-foreground">{Object.entries(row.legacy_tools).map(([tool, n]) => `${tool} ${n}`).join("、") || "—"}</td>
    </tr>)}</tbody></table></div>;
}

function ChannelTable({ channels }: { channels: Record<string, ToolUsageChannel> }) {
  const rows = Object.entries(channels);
  if (!rows.length) return <Empty>还没有四入口的通道记录（入口模式还是 legacy，或窗口内没有经入口的调用）</Empty>;
  return <div className="overflow-x-auto"><table className="w-full text-sm [&_td]:pr-3 [&_th]:pr-3" data-testid="tool-usage-channels">
    <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">通道</th><th>调用</th><th>超时</th><th>失败</th><th>空返回</th><th>空而它路命中</th><th>耗时 p50 / p90</th><th>来自入口</th></tr></thead>
    <tbody>{rows.map(([name, row]) => <tr key={name} className="border-t align-top">
      <td className="py-1.5 font-mono text-xs">{name}{row.kind && <span className="ml-1 text-[10px] text-muted-foreground">{row.kind}</span>}</td>
      <td className="tabular-nums">{row.calls}</td>
      <td className="tabular-nums">{row.timed_out} <span className="text-[10px] text-muted-foreground">{ratioText(row.timed_out, row.calls)}</span></td>
      <td className="tabular-nums">{row.failed}</td>
      <td className="tabular-nums">{row.empty} <span className="text-[10px] text-muted-foreground">{ratioText(row.empty, row.calls)}</span></td>
      <td className="tabular-nums">{row.empty_while_other_hit ?? 0}</td>
      <td className="tabular-nums">{row.latency_ms_p50 ?? "—"} / {row.latency_ms_p90 ?? "—"} ms</td>
      <td className="text-xs text-muted-foreground">{Object.entries(row.parents).map(([parent, n]) => `${parent} ${n}`).join("、") || "—"}</td>
    </tr>)}</tbody></table></div>;
}

function SwitchList({ title, counts }: { title: string; counts: Record<string, number> }) {
  const rows = switchRows(counts);
  return <div>
    <div className="mb-1 text-xs font-medium">{title}</div>
    {rows.length ? <ul className="space-y-0.5 text-xs">{rows.map(([path, n]) => <li key={path} className="flex justify-between gap-3 border-b border-dashed py-0.5"><span className="font-mono">{path}</span><span className="tabular-nums">{n}</span></li>)}</ul>
      : <div className="text-xs text-muted-foreground">窗口内没有先空后换的情形</div>}
  </div>;
}

/** 工具用量：旧名与四入口新名分开看或合并看，通道明细，选错分析（先空后换）。数据全部来自状态服务。 */
export function ToolUsageView() {
  const state = useEp7("tool-usage");
  const [mode, setMode] = useState<Mode>("merged");
  return <div className="space-y-5" data-testid="tool-usage-view">
    <PageHeader kicker="Tool usage · 工具用量" title="工具用量"
      intro={<>宿主调用 EP 工具的次数。四入口（ep_find / ep_read / ep_status / ep_write）上线后，旧工具名仍可调用：“分开看”按调用时用的名字，“合并看”把旧名并到它对应的入口，才看得出迁移进度。入口内部各通道的耗时与命中单列。</>}
      onReload={() => void state.reload()} />
    <Gate state={state}>{(data: Json) => <>
      <div className="grid gap-3 md:grid-cols-5">
        <Stat label="窗口内调用" value={data.total_calls} hint={`近 ${Math.round(data.window_hours / 24)} 天（${data.window_hours} 小时）`} />
        <Stat label="经四入口新名" value={data.entry_calls} hint={ratioText(data.entry_calls, data.total_calls)} />
        <Stat label="仍走旧名" value={data.legacy_name_calls} hint={ratioText(data.legacy_name_calls, data.total_calls)} />
        <Stat label="通道子记录" value={data.channel_rows} hint="同一次入口调用的明细，不算独立调用" />
        <Stat label="入口模式" value={Object.keys(data.by_surface ?? {}).join(" / ") || "—"} hint={Object.entries(data.by_surface ?? {}).map(([key, n]) => `${key} ${n}`).join(" · ")} />
      </div>
      <Section id="by-tool" title="按工具" hint="两种口径看同一批调用。合并看里，旧名调用算进它对应入口的合计。"
        actions={<div className="flex gap-1.5" role="tablist" aria-label="口径">
          {([["merged", "合并看"], ["split", "分开看"]] as const).map(([key, label]) => <button key={key} type="button" data-testid={`usage-mode-${key}`} onClick={() => setMode(key)}
            className={`rounded-lg border px-2.5 py-1 text-xs font-medium ${mode === key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-accent"}`}>{label}</button>)}
        </div>}>
        {mode === "merged" ? <MergedTable merged={data.merged} /> : <SplitTable tools={data.by_tool} />}
      </Section>
      <Section id="channels" title="通道明细" hint="入口内部并行查的各条通道。“空而它路命中”：这条通道空返回、同一次入口调用里别的通道有结果，说明它这次多查了。">
        <ChannelTable channels={data.by_channel} />
      </Section>
      <Section id="wrong-choice" title="选错分析" hint={data.wrong_choice?.definition}>
        <div className="grid gap-4 md:grid-cols-2">
          <SwitchList title="按调用时用的名字" counts={data.wrong_choice?.raw} />
          <SwitchList title="旧名并入入口之后" counts={data.wrong_choice?.merged} />
        </div>
      </Section>
    </>}</Gate>
  </div>;
}
