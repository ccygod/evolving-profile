"use client";

import { useEp7 } from "@/lib/use-ep7";
import { sampleGateCount, sampleGateWhen, sampleGateWidth, sortSampleGates, type Json, type SampleGate } from "@/lib/ep7";
import { Badge, Empty, Gate, Section, Stat, type Tone } from "@/components/ep7-ui";
import { useTx, type Tx } from "@/lib/ui-text";

const stateTone: Record<SampleGate["state"], Tone | undefined> = { reached: "ok", collecting: "info", blocked: "warn", unknown: undefined };
const stateLabel = (tx: Tx, state: SampleGate["state"]) => ({
  reached: tx("已到线", "Reached"), collecting: tx("在攒", "Collecting"), blocked: tx("卡住了", "Stuck"), unknown: tx("只统计", "Counting only"),
} as Record<string, string>)[state] ?? state;

function GateLine({ gate }: { gate: SampleGate }) {
  const tx = useTx();
  const width = sampleGateWidth(gate);
  return <div className="space-y-1.5 rounded-lg border border-border p-3" data-testid={`sample-gate-${gate.id}`}>
    <div className="flex flex-wrap items-baseline justify-between gap-2 text-sm">
      <span className="font-medium"><span className="mr-1.5 font-mono text-[11px] text-muted-foreground">{gate.prd}</span>{gate.title}</span>
      <span className="flex items-center gap-1.5 text-xs tabular-nums">{sampleGateCount(gate, tx)} <Badge tone={stateTone[gate.state]}>{stateLabel(tx, gate.state)}</Badge></span>
    </div>
    {width != null && <div className="h-2 overflow-hidden rounded-full bg-muted"><div className={gate.state === "reached" ? "h-full rounded-full bg-emerald-500" : gate.state === "blocked" ? "h-full rounded-full bg-amber-500" : "h-full rounded-full bg-sky-500"} style={{ width: `${width}%` }} /></div>}
    <div className="text-xs" data-testid="sample-gate-when">{sampleGateWhen(gate, tx)}</div>
    {gate.detail && <div className="text-[11px] text-muted-foreground">{gate.detail}</div>}
    <div className="text-[11px] text-muted-foreground"><b>{tx("到线后：", "Once reached: ")}</b>{gate.what_it_unlocks}。{gate.next_step}</div>
  </div>;
}

/** 样本门槛进度：每道门一行。到线后由系统自己处理，这里只看进度。 */
export function SampleGatesList({ data }: { data: Json }) {
  const tx = useTx();
  const gates = sortSampleGates((data?.gates as SampleGate[]) ?? []);
  const summary = data?.summary ?? {};
  if (!gates.length) return <Empty>{tx("还没有样本门槛数据", "No sample gate data yet")}</Empty>;
  return <div className="space-y-4" data-testid="sample-gates">
    <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
      <Stat label={tx("等样本的功能", "Features waiting for samples")} value={summary.total ?? gates.length} />
      <Stat label={tx("已到线", "Reached")} value={summary.reached ?? 0} tone={summary.reached ? "ok" : undefined} />
      <Stat label={tx("卡住了", "Stuck")} value={summary.blocked ?? 0} tone={summary.blocked ? "warn" : undefined} hint={tx("近 7 天没增长或上游没在跑", "No growth in 7 days or upstream not running")} />
      <Stat label={tx("最近一道预计到线", "Next expected")} value={<span className="text-lg">{summary.next_eta?.eta_date ?? "—"}</span>} hint={summary.next_eta ? `${summary.next_eta.prd} ${summary.next_eta.title}` : tx("按现在的速度还没有能算出日期的", "None can be dated at the current pace")} />
    </div>
    <div className="grid gap-3 lg:grid-cols-2">{gates.map((gate) => <GateLine key={gate.id} gate={gate} />)}</div>
  </div>;
}

export function SampleGatesSection() {
  const tx = useTx();
  const state = useEp7("gates");
  return <Section guide="eval-sample-gates" id="sample-gates" title={tx("样本门槛进度", "Sample gate progress")} hint={tx("有些功能要等样本攒够才有意义。这里每天自动记一次进度，按近 7 天的速度估计哪天到线；第一次到线或连续 7 天不动时会发本机通知。到线后由系统自己处理，你只需要在不想要时撤销。", "Some features only make sense once enough samples exist. Progress is recorded daily and the date is estimated from the last 7 days; a local notification is sent when a gate is first reached or has not moved for 7 days. Once reached the system handles it; you can always undo.")}>
    <Gate state={state}>{(data: Json) => <SampleGatesList data={data} />}</Gate>
  </Section>;
}
