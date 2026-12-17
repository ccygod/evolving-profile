"use client";

import { Fragment, useState } from "react";
import { Check, Copy } from "lucide-react";
import { useEp7 } from "@/lib/use-ep7";
import { enableCommand, filterSwitches, gateLabel, isIneffectiveSwitch, rollbackCommand, WIRING_LABELS, type DataGate, type Json, type SwitchFilter, type SwitchRow } from "@/lib/ep7";
import { Badge, Empty, Gate, PageHeader, Section, Stat } from "@/components/ep7-ui";

const FILTERS: Array<{ key: SwitchFilter; label: string }> = [
  { key: "all", label: "全部" }, { key: "set", label: "已显式设置" }, { key: "补偿类", label: "补偿类" }, { key: "不变类", label: "不变类" },
  { key: "ineffective", label: "翻了无效" }, { key: "env", label: "环境变量" }, { key: "config", label: "配置文件" }, { key: "code", label: "代码常量" }, { key: "none", label: "还没有开关" },
];
const TYPE_LABELS: Record<string, string> = { env: "环境变量", config: "配置文件", code: "代码常量", none: "还没有开关" };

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
  const [state, setState] = useState<"idle" | "done" | "failed">("idle");
  return <button type="button" data-testid={testId} onClick={async (event) => {
    event.stopPropagation();
    setState((await copyText(text)) ? "done" : "failed");
    setTimeout(() => setState("idle"), 2000);
  }} className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium hover:bg-accent">
    {state === "done" ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
    {state === "done" ? "已复制" : state === "failed" ? "复制失败，请手动选中" : label}
  </button>;
}

function CurrentCell({ row }: { row: SwitchRow }) {
  if (row.type === "none") return <span className="text-muted-foreground">尚未接线</span>;
  if (row.type === "code") return <span className="text-muted-foreground">代码常量 {row.name}</span>;
  if (!row.is_set) return <span className="text-muted-foreground">{row.source?.startsWith("内置默认") ? "内置默认（写在代码里）" : "未设置（走默认）"}</span>;
  return <span><Badge tone="info">{row.current ?? "—"}</Badge><div className="mt-0.5 text-[10px] text-muted-foreground">{row.source}</div></span>;
}

function SwitchTable({ rows }: { rows: SwitchRow[] }) {
  const [filter, setFilter] = useState<SwitchFilter>("all");
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const shown = filterSwitches(rows, filter, query);
  return <div className="space-y-3">
    <div className="flex flex-wrap items-center gap-1.5" role="tablist" aria-label="开关筛选">
      {FILTERS.map(({ key, label }) => <button key={key} type="button" data-testid={`switch-filter-${key}`} onClick={() => setFilter(key)}
        className={`rounded-lg border px-2.5 py-1 text-xs font-medium ${filter === key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-accent"}`}>
        {label}（{filterSwitches(rows, key, query).length}）</button>)}
      <input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="按机制、开关名搜索" data-testid="switch-search"
        className="ml-auto w-56 rounded-lg border bg-background px-2.5 py-1 text-xs" />
    </div>
    {shown.length ? <div className="overflow-x-auto"><table className="w-full text-sm [&_td]:pr-3 [&_th]:pr-3" data-testid="switch-table">
      <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">机制</th><th>开关</th><th>当前值</th><th>默认值</th><th>生效方式</th><th>回退办法</th><th /></tr></thead>
      <tbody>{shown.map((row) => {
        const key = `${row.mechanism}:${row.name ?? row.type}`;
        const enable = enableCommand(row);
        const rollback = rollbackCommand(row);
        return <Fragment key={key}>
          <tr className={`cursor-pointer border-t align-top hover:bg-accent/40 ${isIneffectiveSwitch(row) ? "opacity-60" : ""}`} data-wiring={row.wiring?.status ?? "unknown"} onClick={() => setOpen(open === key ? null : key)}>
            <td className="py-1.5"><div className="font-medium">{row.mechanism_name ?? row.mechanism}</div>
              <div className="font-mono text-[10px] text-muted-foreground">{row.mechanism} · {row.category}</div>
              <Badge tone={row.class === "补偿类" ? "warn" : "info"}>{row.class}</Badge>
              {row.wiring && row.wiring.status !== "wired" && <span className="ml-1" data-testid={`wiring-${row.mechanism}`}><Badge tone={row.wiring.status === "unwired" ? "bad" : "warn"}>{WIRING_LABELS[row.wiring.status]}</Badge></span>}</td>
            <td className="text-xs"><div>{TYPE_LABELS[row.type]}</div><div className="max-w-[16rem] break-all font-mono text-[10px] text-muted-foreground">{row.name ?? "—"}</div>
              {row.file && <div className="font-mono text-[10px] text-muted-foreground">{row.file}</div>}</td>
            <td className="text-xs"><CurrentCell row={row} /></td>
            <td className="text-xs">{row.default ?? <span className="text-muted-foreground">—</span>}</td>
            <td className="text-xs">{row.restart ?? "—"}</td>
            <td className="max-w-[16rem] text-xs text-muted-foreground">{row.how_off ?? "—"}</td>
            <td className="whitespace-nowrap">{isIneffectiveSwitch(row) ? <button type="button" disabled data-testid={`copy-enable-${row.mechanism}`} title={row.wiring?.note ?? "没有任何代码读取这个开关"} className="cursor-not-allowed rounded-md border px-2 py-1 text-[11px] font-medium text-muted-foreground opacity-60">翻了无效 · 不提供命令</button> : enable ? <CopyButton text={enable} label="复制启用命令" testId={`copy-enable-${row.mechanism}`} /> : <span className="text-[10px] text-muted-foreground">无命令</span>}</td>
          </tr>
          {open === key && <tr className="bg-muted/40"><td colSpan={7} className="space-y-1.5 px-3 py-2 text-xs">
            {row.wiring && row.wiring.status !== "wired" && <div className={`rounded border p-2 ${row.wiring.status === "unwired" ? "border-red-200 bg-red-50 text-red-800" : "border-amber-200 bg-amber-50 text-amber-800"}`} data-testid="wiring-detail">
              <b>{row.wiring.status === "unwired" ? "翻了无效：" : "部分接线："}</b>{row.wiring.effect_of_flipping ?? "—"}
              {row.wiring.note && <div className="mt-1 text-[11px] opacity-90">{row.wiring.note}</div>}</div>}
            <div><b>做什么：</b>{row.does ?? "—"}</div>
            {row.compensates && <div><b>补的短板：</b>{row.compensates}</div>}
            {row.note && <div><b>备注：</b>{row.note}</div>}
            {row.aliases.length > 0 && <div><b>别名：</b><span className="font-mono">{row.aliases.join("、")}</span></div>}
            {row.env_override && <div><b>环境变量覆盖：</b><span className="font-mono">{row.env_override.join("、")}</span></div>}
            {enable && <div><div className="mb-1 flex items-center gap-2"><b>启用命令</b><CopyButton text={enable} label="复制" /></div><pre className="overflow-x-auto whitespace-pre-wrap rounded bg-background p-2 font-mono text-[11px]" data-testid="enable-command">{enable}</pre></div>}
            {rollback && <div><div className="mb-1 flex items-center gap-2"><b>回退命令</b><CopyButton text={rollback} label="复制" /></div><pre className="overflow-x-auto whitespace-pre-wrap rounded bg-background p-2 font-mono text-[11px]">{rollback}</pre></div>}
            {!enable && !isIneffectiveSwitch(row) && <div className="text-muted-foreground">{row.type === "code" ? "这是源码里的常量，要改只能改源码并重装运行副本。" : "这个开关还没接线，暂时没有可用的启用方式。"}</div>}
          </td></tr>}
        </Fragment>;
      })}</tbody>
    </table></div> : <Empty>这个筛选下没有开关</Empty>}
  </div>;
}

function GateRow({ gate }: { gate: DataGate }) {
  const width = gate.progress == null ? 0 : Math.max(2, Math.round(gate.progress * 100));
  return <div className="space-y-1" data-testid={`gate-${gate.id}`}>
    <div className="flex flex-wrap items-baseline justify-between gap-2 text-xs"><span className="font-medium">{gate.name}</span>
      <span className="tabular-nums">{gateLabel(gate)} {gate.reached ? <Badge tone="ok">已到门槛</Badge> : <Badge>未到</Badge>}</span></div>
    <div className="h-2 overflow-hidden rounded-full bg-muted"><div className="h-full rounded-full bg-sky-500" style={{ width: `${width}%` }} /></div>
    <div className="text-[11px] text-muted-foreground">{gate.enables}</div>
  </div>;
}

export function SwitchesView() {
  const state = useEp7("switches");
  return <div className="space-y-5" data-testid="switches-view">
    <PageHeader kicker="Switches & Mechanisms · 开关与机制" title="7.0 开关与机制"
      intro={<>EP 7.0 每个机制的开关：当前值、默认值、所属机制、回退办法。本页只读，不提供在线修改（改配置涉及重启与回退，请用“复制启用命令”到终端执行）。含 KEY、TOKEN、URL 字样的项和连接串一律不显示值。</>}
      onReload={() => void state.reload()} />
    <Gate state={state}>{(data: Json) => <>
      <div className="grid gap-3 md:grid-cols-6">
        <Stat label="登记的开关" value={data.counts.total} hint="每个机制各一行" />
        <Stat label="环境变量类" value={data.counts.env ?? 0} />
        <Stat label="配置文件类" value={data.counts.config ?? 0} />
        <Stat label="代码常量 / 未接线" value={`${data.counts.code ?? 0} / ${data.counts.none ?? 0}`} />
        <Stat label="已显式设置" value={data.counts.set} hint="其余走默认值" />
        <Stat label="翻了无效" value={(data.rows as SwitchRow[]).filter(isIneffectiveSwitch).length} hint="登记表标为没有读取方的开关" tone={(data.rows as SwitchRow[]).some(isIneffectiveSwitch) ? "warn" : undefined} />
      </div>
      <Section id="gates" title="数据门进度" hint="需要攒够样本才有意义的机制，默认关闭，样本到门槛后才建议开启。无数据文件表示该机制还没产生过样本。">
        {(data.data_gates as DataGate[]).length ? <div className="grid gap-4 md:grid-cols-2">{(data.data_gates as DataGate[]).map((gate) => <GateRow key={gate.id} gate={gate} />)}</div> : <Empty>没有读到效用配置，数据门进度不可用</Empty>}
      </Section>
      <Section id="switch-table" title="开关一览" hint="点一行展开看做什么、补的短板、启用与回退命令。“未设置”表示在 API 环境文件、LaunchAgent 环境和部署的配置文件里都没有显式写，行为取默认值。">
        <SwitchTable rows={data.rows as SwitchRow[]} />
        <p className="mt-3 text-[11px] text-muted-foreground">{data.note}（已检查：{(data.sources_checked as string[]).slice(0, 2).join("、")} 等 {(data.sources_checked as string[]).length} 处）</p>
      </Section>
    </>}</Gate>
  </div>;
}
