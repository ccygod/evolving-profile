"use client";

import { Fragment, useState } from "react";
import { Check, ChevronDown, ChevronRight, Copy, Search } from "lucide-react";
import { useEp7 } from "@/lib/use-ep7";
import { enableCommand, filterSwitches, gateLabel, isIneffectiveSwitch, rollbackCommand, switchNameGroups, WIRING_LABELS, WIRING_LABELS_EN, type DataGate, type Json, type SwitchFilter, type SwitchRow } from "@/lib/ep7";
import { Badge, Empty, FilterChip, Gate, PageHeader, Section, Stat, TABLE_CLASS, TONE_CALLOUT, TruncatedNotice } from "@/components/ep7-ui";
import { useTx, type Tx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

const filters = (tx: Tx): Array<{ key: SwitchFilter; label: string }> => [
  { key: "all", label: tx("全部", "All") }, { key: "set", label: tx("已显式设置", "Explicitly set") }, { key: "补偿类", label: tx("补偿类", "Compensating") }, { key: "不变类", label: tx("不变类", "Invariant") },
  { key: "ineffective", label: tx("翻了无效", "No effect") }, { key: "env", label: tx("环境变量", "Env var") }, { key: "config", label: tx("配置文件", "Config file") }, { key: "code", label: tx("代码常量", "Code constant") }, { key: "none", label: tx("还没有开关", "No switch yet") },
];
const typeLabel = (tx: Tx, type: string) => ({ env: tx("环境变量", "Env var"), config: tx("配置文件", "Config file"), code: tx("代码常量", "Code constant"), none: tx("还没有开关", "No switch yet") } as Record<string, string>)[type] ?? type;
const classLabel = (tx: Tx, value: string) => value === "补偿类" ? tx("补偿类", "Compensating") : value === "不变类" ? tx("不变类", "Invariant") : value;

/** 复制到剪贴板；浏览器不允许时退回选中文本由人手动复制。 */
async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

function CopyButton({ text, label, testId }: { text: string; label: string; testId?: string }) {
  const tx = useTx();
  const [state, setState] = useState<"idle" | "done" | "failed">("idle");
  return <button type="button" data-testid={testId} onClick={async (event) => {
    event.stopPropagation();
    setState((await copyText(text)) ? "done" : "failed");
    setTimeout(() => setState("idle"), 2000);
  }} className="inline-flex items-center gap-1 whitespace-nowrap rounded-md border border-border bg-card px-2 py-1 text-[11px] font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
    {state === "done" ? <Check className="h-3 w-3 text-emerald-600 dark:text-emerald-400" /> : <Copy className="h-3 w-3" />}
    {state === "done" ? tx("已复制", "Copied") : state === "failed" ? tx("复制失败，请手动选中", "Copy failed; select manually") : label}
  </button>;
}

function CurrentCell({ row }: { row: SwitchRow }) {
  const tx = useTx();
  if (row.type === "none") return <span className="text-muted-foreground">{tx("还没有开关", "No switch yet")}</span>;
  if (row.type === "code") return <span className="text-muted-foreground">{tx("代码常量", "Code constant")} <span className="font-mono text-[11px]">{row.name}</span></span>;
  if (!row.is_set) return <span className="text-muted-foreground">{row.source?.startsWith("内置默认") ? tx("内置默认（写在代码里）", "Built-in default (in code)") : tx("未设置（走默认）", "Not set (default)")}</span>;
  return <span><Badge tone="info">{row.current ?? "—"}</Badge><div className="mt-0.5 break-all text-[10px] text-muted-foreground">{row.source}</div></span>;
}

function SwitchTable({ rows }: { rows: SwitchRow[] }) {
  const tx = useTx();
  const [filter, setFilter] = useState<SwitchFilter>("all");
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const shown = filterSwitches(rows, filter, query);
  const wiringLabels = tx("zh", "en") === "zh" ? WIRING_LABELS : WIRING_LABELS_EN;
  return <div className="space-y-3">
    <div className="flex flex-wrap items-center gap-2">
      <div className="flex flex-wrap gap-1.5" data-guide="switches-filters" role="tablist" aria-label={tx("开关筛选", "Switch filters")}>
        {filters(tx).map(({ key, label }) => <FilterChip key={key} testId={`switch-filter-${key}`} active={filter === key} onClick={() => setFilter(key)}>
          {label} <span className="tabular-nums opacity-75">{filterSwitches(rows, key, query).length}</span></FilterChip>)}
      </div>
      <label className="relative ml-auto w-full sm:w-60" data-guide="switches-search">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
        <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder={tx("按机制、开关名搜索", "Search mechanism or switch")} aria-label={tx("按机制、开关名搜索", "Search mechanism or switch")} data-testid="switch-search"
          className="w-full rounded-lg border border-border bg-background py-1.5 pl-8 pr-2.5 text-xs focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring" />
      </label>
    </div>
    {shown.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[1040px]")} data-testid="switch-table">
      <thead><tr><th className="w-5" /><th className="min-w-[13rem]">{tx("机制", "Mechanism")}</th><th className="w-[15rem]">{tx("开关", "Switch")}</th><th className="min-w-[8rem]">{tx("当前值", "Current")}</th><th>{tx("默认值", "Default")}</th><th className="min-w-[7rem]">{tx("生效方式", "Takes effect")}</th><th className="min-w-[10rem]">{tx("回退办法", "Rollback")}</th><th /></tr></thead>
      <tbody>{shown.map((row) => {
        const key = `${row.mechanism}:${row.name ?? row.type}`;
        const enable = enableCommand(row);
        const names = switchNameGroups(row);
        const rollback = rollbackCommand(row);
        const expanded = open === key;
        return <Fragment key={key}>
          <tr className={cn("cursor-pointer align-top transition-colors hover:bg-accent/40 focus-visible:bg-accent/40 focus-visible:outline-none", isIneffectiveSwitch(row) && "opacity-60", expanded && "bg-accent/30")} data-wiring={row.wiring?.status ?? "unknown"}
            onClick={() => setOpen(expanded ? null : key)} tabIndex={0} aria-expanded={expanded}
            onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); setOpen(expanded ? null : key); } }}>
            <td className="py-2 text-muted-foreground">{expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}</td>
            <td className="py-2"><div className="font-medium">{row.mechanism_name ?? row.mechanism}</div>
              <div className="font-mono text-[10px] text-muted-foreground">{row.mechanism} · {row.category}</div>
              <div className="mt-1 flex flex-wrap gap-1"><Badge tone={row.class === "补偿类" ? "warn" : "info"}>{classLabel(tx, row.class)}</Badge>
                {row.wiring && row.wiring.status !== "wired" && <span data-testid={`wiring-${row.mechanism}`}><Badge tone={row.wiring.status === "unwired" ? "bad" : "warn"}>{wiringLabels[row.wiring.status]}</Badge></span>}</div></td>
            <td className="py-2 text-xs"><div>{typeLabel(tx, row.type)}</div><div className="w-[14rem] break-all font-mono text-[10px] text-muted-foreground">{row.name ?? "—"}</div>
              {row.file && <div className="w-[14rem] break-all font-mono text-[10px] text-muted-foreground">{row.file}</div>}</td>
            <td className="py-2 text-xs"><CurrentCell row={row} /></td>
            <td className="py-2 text-xs">{row.default ?? <span className="text-muted-foreground">—</span>}</td>
            <td className="py-2 text-xs">{row.restart ?? "—"}</td>
            <td className="max-w-[16rem] py-2 text-xs text-muted-foreground">{row.how_off ?? "—"}</td>
            <td className="whitespace-nowrap py-2">{isIneffectiveSwitch(row) ? <button type="button" disabled data-testid={`copy-enable-${row.mechanism}`} title={row.wiring?.note ?? tx("没有任何代码读取这个开关", "No code reads this switch")} className="cursor-not-allowed rounded-md border border-border px-2 py-1 text-[11px] font-medium text-muted-foreground opacity-60">{tx("翻了无效 · 不提供命令", "No effect · no command")}</button> : enable ? <CopyButton text={enable} label={tx("复制启用命令", "Copy enable command")} testId={`copy-enable-${row.mechanism}`} /> : <span className="text-[10px] text-muted-foreground">{tx("无命令", "No command")}</span>}</td>
          </tr>
          {expanded && <tr className="bg-muted/40"><td /><td colSpan={7} className="space-y-1.5 px-3 py-3 text-xs leading-relaxed">
            {row.wiring && row.wiring.status !== "wired" && <div className={cn("rounded-md border p-2", TONE_CALLOUT[row.wiring.status === "unwired" ? "bad" : "warn"])} data-testid="wiring-detail">
              <b>{row.wiring.status === "unwired" ? tx("翻了无效：", "No effect if flipped: ") : tx("部分接线：", "Partly wired: ")}</b>{row.wiring.effect_of_flipping ?? "—"}
              {row.wiring.note && <div className="mt-1 text-[11px] opacity-90">{row.wiring.note}</div>}</div>}
            <div><b>{tx("做什么：", "What it does: ")}</b>{row.does ?? "—"}</div>
            {row.compensates && <div><b>{tx("补的短板：", "Compensates for: ")}</b>{row.compensates}</div>}
            {row.note && <div><b>{tx("备注：", "Note: ")}</b>{row.note}</div>}
            {names.synonyms.length > 0 && <div data-testid="switch-synonyms"><b>{tx("同义名：", "Synonyms: ")}</b><span className="font-mono">{names.synonyms.join(tx("、", ", "))}</span></div>}
            {names.related.length > 0 && <div data-testid="switch-related"><b>{tx("相关参数：", "Related parameters: ")}</b><span className="font-mono">{names.related.join(tx("、", ", "))}</span></div>}
            {row.env_override && <div><b>{tx("环境变量覆盖：", "Env override: ")}</b><span className="font-mono">{row.env_override.join(tx("、", ", "))}</span></div>}
            {enable && <div><div className="mb-1 flex items-center gap-2"><b>{tx("启用命令", "Enable command")}</b><CopyButton text={enable} label={tx("复制", "Copy")} /></div><pre className="overflow-x-auto whitespace-pre-wrap rounded-md border border-border bg-background p-2 font-mono text-[11px]" data-testid="enable-command">{enable}</pre></div>}
            {rollback && <div><div className="mb-1 flex items-center gap-2"><b>{tx("回退命令", "Rollback command")}</b><CopyButton text={rollback} label={tx("复制", "Copy")} /></div><pre className="overflow-x-auto whitespace-pre-wrap rounded-md border border-border bg-background p-2 font-mono text-[11px]">{rollback}</pre></div>}
            {!enable && !isIneffectiveSwitch(row) && <div className="text-muted-foreground">{row.type === "code" ? tx("这是源码里的常量，要改只能改源码并重装运行副本。", "This is a source constant; change the source and reinstall the runtime copy.") : tx("这个机制还没有开关，暂时没有可用的启用方式。", "This mechanism has no switch yet, so there is no way to enable it.")}</div>}
          </td></tr>}
        </Fragment>;
      })}</tbody>
    </table></div> : <Empty>{query ? tx(`没有匹配“${query}”的开关`, `No switches match "${query}"`) : tx("这个筛选下没有开关", "No switches in this filter")}</Empty>}
  </div>;
}

function GateRow({ gate }: { gate: DataGate }) {
  const tx = useTx();
  const width = gate.progress == null ? 0 : Math.max(2, Math.round(gate.progress * 100));
  return <div className="space-y-1" data-testid={`gate-${gate.id}`}>
    <div className="flex flex-wrap items-baseline justify-between gap-2 text-xs"><span className="font-medium">{gate.name}</span>
      <span className="flex items-center gap-1.5 tabular-nums">{gateLabel(gate, tx)} {gate.reached ? <Badge tone="ok">{tx("已到门槛", "Threshold reached")}</Badge> : <Badge>{tx("未到", "Not yet")}</Badge>}</span></div>
    <div className="h-2 overflow-hidden rounded-full bg-muted"><div className="h-full rounded-full bg-sky-500" style={{ width: `${width}%` }} /></div>
    <div className="text-[11px] text-muted-foreground">{gate.enables}</div>
  </div>;
}

export function SwitchesView() {
  const tx = useTx();
  const state = useEp7("switches");
  return <div className="space-y-5" data-testid="switches-view">
    <PageHeader kicker="Switches & Mechanisms" title={tx("开关与机制", "Switches & mechanisms")} loading={state.loading}
      intro={tx("每个机制的开关：当前值、默认值、所属机制、回退办法。本页只读，不提供在线修改（改配置涉及重启与回退，请用“复制启用命令”到终端执行）。含 KEY、TOKEN、URL 字样的项和连接串一律不显示值。",
        "Every mechanism's switch: current value, default, owning mechanism and rollback. Read-only: changing configuration involves restarts and rollback, so copy the enable command and run it in a terminal. Values of KEY, TOKEN, URL and connection strings are never shown.")}
      onReload={() => void state.reload()} />
    <Gate state={state} hideTruncated>{(data: Json) => {
      const rows = data.rows as SwitchRow[];
      const total = Number(data.counts?.total ?? rows.length);
      const ineffective = rows.filter(isIneffectiveSwitch).length;
      return <>
        {(data.truncated || total > rows.length) && <TruncatedNotice shown={rows.length} total={total} />}
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6" data-guide="switches-overview">
          <Stat label={tx("登记的开关", "Registered switches")} value={total} hint={tx("每个机制各一行", "One row per mechanism")} />
          <Stat label={tx("环境变量类", "Env vars")} value={data.counts.env ?? 0} />
          <Stat label={tx("配置文件类", "Config files")} value={data.counts.config ?? 0} />
          <Stat label={tx("代码常量 / 还没有开关", "Code constants / no switch")} value={`${data.counts.code ?? 0} / ${data.counts.none ?? 0}`} />
          <Stat label={tx("已显式设置", "Explicitly set")} value={data.counts.set} hint={tx("其余走默认值", "The rest use defaults")} />
          <Stat label={tx("翻了无效", "No effect if flipped")} value={ineffective} hint={tx("登记表标为没有读取方的开关", "Registry marks no reader for these")} tone={ineffective ? "warn" : undefined} />
        </div>
        <Section guide="switches-gates" id="gates" title={tx("数据门进度", "Data gates")} hint={tx("需要攒够样本才有意义的机制，默认关闭，样本到门槛后才建议开启。无数据文件表示该机制还没产生过样本。", "Mechanisms that only make sense with enough samples stay off until the threshold is reached. “No data file” means no samples yet.")}>
          {(data.data_gates as DataGate[]).length ? <div className="grid gap-4 md:grid-cols-2">{(data.data_gates as DataGate[]).map((gate) => <GateRow key={gate.id} gate={gate} />)}</div> : <Empty>{tx("没有读到效用配置，数据门进度不可用", "No utility configuration found; gate progress is unavailable")}</Empty>}
        </Section>
        <Section guide="switches-table" id="switch-table" title={tx("开关一览", "All switches")} hint={tx("点一行展开看做什么、补的短板、启用与回退命令。“未设置”表示在 API 环境文件、LaunchAgent 环境和部署的配置文件里都没有显式写，行为取默认值。", "Click a row for what it does, what it compensates for, and enable / rollback commands. “Not set” means it is absent from the API env file, LaunchAgent env and deployed config, so the default applies.")}>
          <SwitchTable rows={rows} />
          <p className="mt-3 text-[11px] text-muted-foreground">{data.note}（{tx("已检查", "checked")}：{(data.sources_checked as string[]).slice(0, 2).join(tx("、", ", "))} {tx(`等 ${(data.sources_checked as string[]).length} 处`, `and ${(data.sources_checked as string[]).length} sources in total`)}）</p>
        </Section>
      </>;
    }}</Gate>
  </div>;
}
