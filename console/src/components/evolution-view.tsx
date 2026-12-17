"use client";

import { Fragment, useState } from "react";
import { useEp7, type Ep7State } from "@/lib/use-ep7";
import { daysUntil, filterMechanisms, type Json, type Mechanism, type MechanismFilter } from "@/lib/ep7";
import { Badge, BarList, Empty, Gate, PageHeader, Section, Stat, readOnlyNote } from "@/components/ep7-ui";

const FILTERS: Array<{ key: MechanismFilter; label: string }> = [
  { key: "all", label: "全部" }, { key: "补偿类", label: "补偿类" }, { key: "不变类", label: "不变类" },
  { key: "expiring", label: "30 天内到期 / 已到期" }, { key: "advice", label: "有休眠建议 / 已休眠" },
];
const KIND_LABELS: Record<string, string> = { model_workaround: "补模型短板", safety_invariant: "安全不变量", resource_limit: "资源上限", data_contract: "数据契约", product_feature: "产品功能" };
const TIER_LABELS: Record<string, string> = { strong: "强", medium: "中", weak: "弱" };
const TIER_TONE: Record<string, "ok" | "info" | "warn"> = { strong: "ok", medium: "info", weak: "warn" };

function ExpiryCell({ row }: { row: Mechanism }) {
  if (row.dormant) return <Badge>已休眠</Badge>;
  if (!row.expires) return <span className="text-muted-foreground">不适用</span>;
  const left = daysUntil(row.expires);
  const tone = row.expired ? "bad" : left != null && left <= 30 ? "warn" : undefined;
  return <span className="tabular-nums">{row.expires}{" "}<Badge tone={tone}>{row.expired ? `已过期 ${Math.abs(left ?? 0)} 天` : `剩 ${left ?? "—"} 天`}</Badge></span>;
}

function MechanismTable({ rows }: { rows: Mechanism[] }) {
  const [filter, setFilter] = useState<MechanismFilter>("all");
  const [open, setOpen] = useState<string | null>(null);
  const shown = filterMechanisms(rows, filter);
  return <div className="space-y-3">
    <div className="flex flex-wrap gap-1.5" role="tablist" aria-label="机制筛选">
      {FILTERS.map(({ key, label }) => <button key={key} type="button" data-testid={`mech-filter-${key}`} onClick={() => setFilter(key)}
        className={`rounded-lg border px-2.5 py-1 text-xs font-medium ${filter === key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-accent"}`}>
        {label}（{filterMechanisms(rows, key).length}）</button>)}
    </div>
    {shown.length ? <div className="overflow-x-auto"><table className="w-full text-sm" data-testid="mechanism-table">
      <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">机制</th><th>类</th><th>补的短板</th><th>开关</th><th>生效档</th><th>上次续验</th><th>到期</th><th>休眠建议</th></tr></thead>
      <tbody>{shown.map((row) => <Fragment key={row.id}>
        <tr className="cursor-pointer border-t align-top hover:bg-accent/40" onClick={() => setOpen(open === row.id ? null : row.id)}>
          <td className="py-1.5"><div className="font-medium">{row.name}</div><div className="font-mono text-[10px] text-muted-foreground">{row.id} · {row.category}</div></td>
          <td className="whitespace-nowrap"><Badge tone={row.class === "补偿类" ? "warn" : "info"}>{row.class}</Badge><div className="mt-0.5 whitespace-nowrap text-[10px] text-muted-foreground">{KIND_LABELS[row.kind] ?? row.kind}</div></td>
          <td className="max-w-[18rem] text-xs">{row.compensates ?? <span className="text-muted-foreground">不替模型做判断</span>}</td>
          <td className="text-xs">{row.switch.type && row.switch.type !== "none" ? <><div>{row.switch.type}</div><div className="font-mono text-[10px] text-muted-foreground">{row.switch.key ?? ""}</div></> : <span className="text-muted-foreground">无开关</span>}</td>
          <td className="text-xs">{row.default_on_tiers.length ? row.default_on_tiers.map((tier) => TIER_LABELS[tier] ?? tier).join(" / ") : <span className="text-muted-foreground">按配置</span>}</td>
          <td className="text-xs tabular-nums">{row.last_verified ?? "—"}</td>
          <td className="text-xs"><ExpiryCell row={row} /></td>
          <td className="max-w-[16rem] text-xs">{row.sunset_advice ? <><Badge tone={row.sunset_advice.action === "dormant" ? "bad" : "ok"}>{row.sunset_advice.action === "dormant" ? "建议休眠" : "建议续验"}</Badge><div className="mt-0.5 text-muted-foreground">{row.sunset_advice.reason}</div></> : <span className="text-muted-foreground">—</span>}</td>
        </tr>
        {open === row.id && <tr className="bg-muted/40"><td colSpan={8} className="px-3 py-2 text-xs"><div><b>做什么：</b>{row.does ?? "—"}</div>{row.verified_basis && <div className="mt-1"><b>续验依据：</b>{row.verified_basis}</div>}</td></tr>}
      </Fragment>)}</tbody>
    </table></div> : <Empty>这个筛选下没有机制</Empty>}
  </div>;
}

function MechanismSection({ state }: { state: Ep7State }) {
  return <Section id="registry" title="机制登记表" hint="EP 里“替模型做判断或限制它怎么做”的机制逐个登记补的是哪个模型短板（补偿类，换模型要做有无对照、到期未续验建议休眠）；给模型它不可能自己知道的东西的不变类长期保留。休眠建议只列清单，不会自动关闭。">
    <Gate state={state}>{(data: Json) => <div className="space-y-3">
      <div className="grid gap-3 md:grid-cols-5">
        <Stat label="登记机制" value={data.counts.total} />
        <Stat label="补偿类" value={data.counts.compensating} hint="补模型短板，会随模型变强下线" tone="warn" />
        <Stat label="不变类" value={data.counts.total - data.counts.compensating} hint="安全、资源、数据契约、产品功能" />
        <Stat label="已到期" value={data.counts.expired} tone={data.counts.expired ? "bad" : "ok"} />
        <Stat label="休眠建议 / 已休眠" value={`${data.counts.sunset_advice} / ${data.counts.dormant}`} hint={`补偿类 ${data.sunset.review_days} 天未续验即到期；自动休眠${data.sunset.auto_dormant ? "已开" : "关闭"}`} />
      </div>
      <MechanismTable rows={data.mechanisms as Mechanism[]} />
    </div>}</Gate>
  </Section>;
}

function TierSection({ state }: { state: Ep7State }) {
  return <Section id="tiers" title="各模型当前能力档与依据" hint="强模型多给原料、少下结论；弱模型保留更多引导。裁决以 EP 自己的对照为准，榜单只给新模型初始档。依据列是该档的来源（对照/手工/家族判断/榜单/默认）。">
    <Gate state={state}>{(data: Json) => <div className="space-y-4">
      <div className="overflow-x-auto"><table className="w-full text-sm" data-testid="tier-rules"><thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">模型标识匹配</th><th>档</th><th>投递方式</th><th>来源层</th><th>定档日</th><th>依据</th></tr></thead>
        <tbody>{(data.tier_rules as Json[]).map((row, index) => <tr key={`${row.match}-${index}`} className="border-t align-top">
          <td className="py-1.5 font-mono text-xs">{row.match}</td><td><Badge tone={TIER_TONE[row.tier] ?? "info"}>{TIER_LABELS[row.tier] ?? row.tier}</Badge></td>
          <td className="text-xs">{row.mode}</td><td className="text-xs">{row.layer}</td><td className="text-xs tabular-nums">{row.decided_at ?? "—"}</td><td className="max-w-[28rem] text-xs text-muted-foreground">{row.basis}</td></tr>)}</tbody></table></div>
      <div>
        <div className="mb-2 text-xs font-medium">近期实际出现的模型（来自回执轨迹；样本 {data.tier_sample.turn_traces ?? "—"} 轮、结果信号 {data.tier_sample.signals_total ?? "—"} 条）</div>
        {(data.observed_models as Json[]).length ? <table className="w-full text-sm"><thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">模型标识</th><th>轮数</th><th>当前档</th><th>来源层</th><th>各投递臂（轮数 / 负向信号率）</th></tr></thead>
          <tbody>{(data.observed_models as Json[]).map((row) => <tr key={row.model} className="border-t align-top"><td className="py-1.5 font-mono text-xs">{row.model}</td><td className="tabular-nums">{row.turns}</td>
            <td>{row.tier ? <Badge tone={TIER_TONE[row.tier] ?? "info"}>{TIER_LABELS[row.tier] ?? row.tier}</Badge> : "—"}</td><td className="text-xs">{row.layer ?? "—"}</td>
            <td className="text-xs">{Object.entries(row.arms as Record<string, Json>).map(([arm, cell]) => <span key={arm} className="mr-3">{arm}：{cell.turns} / {cell.bad_rate ?? "—"}</span>)}</td></tr>)}</tbody></table> : <Empty>窗口内没有可归档的模型回执</Empty>}
      </div>
    </div>}</Gate>
  </Section>;
}

function RuleLedgerSection() {
  const state = useEp7("kb-governance");
  return <Section id="rules" title="规则台账概况" hint="元认知文档里每条规则的类别（domain_invariant 不随模型变；model_workaround 换模型时成组对照）、有益/有害累计与回放核验。只显示规则编号。">
    <Gate state={state}>{(data: Json) => {
      const ledger = data.rule_ledger;
      if (!ledger) return <Empty>规则台账暂无数据</Empty>;
      return <div className="space-y-3">
        <div className="grid gap-3 md:grid-cols-4">
          <Stat label="规则条数" value={ledger.rules} hint={`统计窗口 ${ledger.window_days} 天`} />
          {Object.entries((ledger.counts ?? {}) as Record<string, number>).map(([key, value]) => <Stat key={key} label={key} value={value} />)}
          <Stat label="可退役候选" value={(ledger.retire_candidates ?? []).length} hint="回放显示去掉也不再出错" tone={(ledger.retire_candidates ?? []).length ? "warn" : undefined} />
        </div>
        {(ledger.top_harmful ?? []).length > 0 && <table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">规则</th><th>文档</th><th>类别</th><th>有害</th><th>有益</th><th>回放</th></tr></thead>
          <tbody>{(ledger.top_harmful as Json[]).map((row) => <tr key={row.rule} className="border-t"><td className="py-1 font-mono">{row.rule}</td><td className="font-mono">{row.doc}</td><td>{row.kind}</td><td className="tabular-nums text-red-600">{row.harmful}</td><td className="tabular-nums">{row.helpful}</td><td className="tabular-nums">{row.replay_verified}/{row.replay_cases}</td></tr>)}</tbody></table>}
        {ledger.budget && <div className="text-xs text-muted-foreground">条目上限：{JSON.stringify(ledger.budget.live ?? ledger.budget)}</div>}
      </div>;
    }}</Gate>
  </Section>;
}

function BudgetSection() {
  const state = useEp7("budget");
  return <Section id="budget" title="预算与离账用量" hint="离账（不走统一预算闸门）的模型调用，按调用方汇总；新增的消耗方必须先登记子预算。">
    <Gate state={state}>{(data: Json) => <div className="space-y-3">
      <div className="grid gap-3 md:grid-cols-4">
        <Stat label={`近 ${data.window_days} 天调用`} value={data.calls.toLocaleString()} hint={`失败 ${data.failed}`} tone={data.failed ? "warn" : undefined} />
        <Stat label="Token 合计" value={data.tokens.toLocaleString()} />
        <Stat label="今日账本" value={(data.today_ledger.tokens ?? 0).toLocaleString()} hint={data.today_ledger.day ?? ""} />
        <Stat label="调用方数" value={data.by_caller.length} />
      </div>
      <BarList rows={(data.by_caller as Json[]).map((row) => ({ label: row.caller, value: row.tokens }))} color="#f59e0b" suffix=" tok" />
    </div>}</Gate>
  </Section>;
}

function EpisodeSection() {
  const state = useEp7("episodes");
  return <Section id="episodes" title="纪要与交接卡" hint="情景纪要按层的篇数与长度；交接卡由会话现场生成，字数上限由配置决定。">
    <Gate state={state}>{(data: Json) => <div className="space-y-3">
      <div className="grid gap-3 md:grid-cols-4">
        {Object.entries(data.levels as Record<string, Json>).map(([level, row]) => <Stat key={level} label={`${level} 层纪要`} value={row.docs} hint={`字符 p50 ${row.chars_p50} · 最大 ${row.chars_max}`} />)}
        <Stat label="交接卡字数上限" value={data.handoff_card_max_chars ?? "—"} />
      </div>
      <div className="rounded-lg border bg-muted/30 p-3 text-xs text-muted-foreground" data-testid="handoff-card-columns">
        <div className="mb-1 font-medium text-foreground">交接卡栏目（会话现场生成，不存档）</div>
        当前目标 · 不许做 · <b className="text-foreground">约束</b> · 已做决定 · 进行到哪 · 下一步 · 已否决。
        “约束”是数量或范围上的限制（如“别超过 6 个”“最多 3 次”），单独成栏、不并进“不许做”；没有纪要、只能从原始事件规则匹配时，禁令与约束只是线索，以用户原话为准。
        字数超限时先砍已否决、已做决定、约束、进行到哪、下一步，禁令最后才砍。
      </div>
      {data.session_mapping && <div className="text-xs text-muted-foreground">旧格式纪要映射六栏：{Object.entries(data.session_mapping as Record<string, number>).map(([key, value]) => `${key} ${value}`).join(" · ")}</div>}
    </div>}</Gate>
  </Section>;
}

export function EvolutionView() {
  const state = useEp7("evolution");
  return <div className="space-y-5" data-testid="evolution-view">
    <PageHeader kicker="Evolution & Constraints · 进化与约束" title="进化与约束" intro={<>机制登记、模型分档、规则台账、预算用量与纪要。这里回答三个问题：哪些机制是在替当前这代模型兜底、它们什么时候该下线、每个模型现在被当作哪一档。{readOnlyNote}</>} onReload={() => void state.reload()} />
    <MechanismSection state={state} />
    <TierSection state={state} />
    <RuleLedgerSection />
    <BudgetSection />
    <EpisodeSection />
  </div>;
}
