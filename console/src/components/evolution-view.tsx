"use client";

import { Fragment, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { useEp7, type Ep7State } from "@/lib/use-ep7";
import { daysUntil, filterMechanisms, type Json, type Mechanism, type MechanismFilter } from "@/lib/ep7";
import { Badge, BarList, Empty, FilterChip, Gate, PageHeader, ReadOnlyNote, Section, Stat, TABLE_CLASS, TONE_TEXT } from "@/components/ep7-ui";
import { formatCount, useTx, type Tx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

const filters = (tx: Tx): Array<{ key: MechanismFilter; label: string }> => [
  { key: "all", label: tx("全部", "All") }, { key: "补偿类", label: tx("补偿类", "Compensating") }, { key: "不变类", label: tx("不变类", "Invariant") },
  { key: "expiring", label: tx("30 天内到期 / 已到期", "Expiring ≤30 days / expired") }, { key: "advice", label: tx("有休眠建议 / 已休眠", "Sunset advice / dormant") },
];
const kindLabel = (tx: Tx, kind: string) => ({ model_workaround: tx("补模型短板", "Model workaround"), safety_invariant: tx("安全不变量", "Safety invariant"), resource_limit: tx("资源上限", "Resource limit"), data_contract: tx("数据契约", "Data contract"), product_feature: tx("产品功能", "Product feature") } as Record<string, string>)[kind] ?? kind;
const tierLabel = (tx: Tx, tier: string) => ({ strong: tx("强", "Strong"), medium: tx("中", "Medium"), weak: tx("弱", "Weak") } as Record<string, string>)[tier] ?? tier;
const classLabel = (tx: Tx, value: string) => value === "补偿类" ? tx("补偿类", "Compensating") : value === "不变类" ? tx("不变类", "Invariant") : value;
const TIER_TONE: Record<string, "ok" | "info" | "warn"> = { strong: "ok", medium: "info", weak: "warn" };

function ExpiryCell({ row }: { row: Mechanism }) {
  const tx = useTx();
  if (row.dormant) return <Badge>{tx("已休眠", "Dormant")}</Badge>;
  if (!row.expires) return <span className="text-muted-foreground">{tx("不适用", "N/A")}</span>;
  const left = daysUntil(row.expires);
  const tone = row.expired ? "bad" : left != null && left <= 30 ? "warn" : undefined;
  return <span className="tabular-nums"><span className="whitespace-nowrap">{row.expires}</span>{" "}<Badge tone={tone}>{row.expired ? tx(`已过期 ${Math.abs(left ?? 0)} 天`, `Expired ${Math.abs(left ?? 0)} d ago`) : tx(`剩 ${left ?? "—"} 天`, `${left ?? "—"} d left`)}</Badge></span>;
}

function MechanismTable({ rows }: { rows: Mechanism[] }) {
  const tx = useTx();
  const [filter, setFilter] = useState<MechanismFilter>("all");
  const [open, setOpen] = useState<string | null>(null);
  const shown = filterMechanisms(rows, filter);
  return <div className="space-y-3">
    <div className="flex flex-wrap gap-1.5" data-guide="evolution-filters" role="tablist" aria-label={tx("机制筛选", "Mechanism filters")}>
      {filters(tx).map(({ key, label }) => <FilterChip key={key} testId={`mech-filter-${key}`} active={filter === key} onClick={() => setFilter(key)}>
        {label} <span className="tabular-nums opacity-75">{filterMechanisms(rows, key).length}</span></FilterChip>)}
    </div>
    {shown.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[900px]")} data-testid="mechanism-table">
      <thead><tr><th className="w-5" /><th>{tx("机制", "Mechanism")}</th><th>{tx("类", "Class")}</th><th>{tx("补的短板", "Compensates for")}</th><th>{tx("开关", "Switch")}</th><th className="whitespace-nowrap">{tx("生效档", "Tiers")}</th><th className="whitespace-nowrap">{tx("上次续验", "Last verified")}</th><th>{tx("到期", "Expires")}</th><th className="whitespace-nowrap">{tx("休眠建议", "Sunset advice")}</th></tr></thead>
      <tbody>{shown.map((row) => {
        const expanded = open === row.id;
        return <Fragment key={row.id}>
          <tr className={cn("cursor-pointer align-top transition-colors hover:bg-accent/40 focus-visible:bg-accent/40 focus-visible:outline-none", expanded && "bg-accent/30")} tabIndex={0} aria-expanded={expanded}
            onClick={() => setOpen(expanded ? null : row.id)} onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); setOpen(expanded ? null : row.id); } }}>
            <td className="py-2 text-muted-foreground">{expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}</td>
            <td className="py-2"><div className="font-medium">{row.name}</div><div className="font-mono text-[10px] text-muted-foreground">{row.id} · {row.category}</div></td>
            <td className="whitespace-nowrap py-2"><Badge tone={row.class === "补偿类" ? "warn" : "info"}>{classLabel(tx, row.class)}</Badge><div className="mt-0.5 whitespace-nowrap text-[10px] text-muted-foreground">{kindLabel(tx, row.kind)}</div></td>
            <td className="max-w-[18rem] py-2 text-xs">{row.compensates ?? <span className="text-muted-foreground">{tx("不替模型做判断", "Does not judge for the model")}</span>}</td>
            <td className="py-2 text-xs">{row.switch.type && row.switch.type !== "none" ? <><div>{row.switch.type}</div><div className="break-all font-mono text-[10px] text-muted-foreground">{row.switch.key ?? ""}</div></> : <span className="text-muted-foreground">{tx("无开关", "No switch")}</span>}</td>
            <td className="whitespace-nowrap py-2 text-xs">{row.default_on_tiers.length ? row.default_on_tiers.map((tier) => tierLabel(tx, tier)).join(" / ") : <span className="text-muted-foreground">{tx("按配置", "Per config")}</span>}</td>
            <td className="whitespace-nowrap py-2 text-xs tabular-nums">{row.last_verified ?? "—"}</td>
            <td className="py-2 text-xs"><ExpiryCell row={row} /></td>
            <td className="max-w-[16rem] py-2 text-xs">{row.sunset_advice ? <><Badge tone={row.sunset_advice.action === "dormant" ? "bad" : "ok"}>{row.sunset_advice.action === "dormant" ? tx("建议休眠", "Suggest dormant") : tx("建议续验", "Suggest re-verify")}</Badge><div className="mt-0.5 text-muted-foreground">{row.sunset_advice.reason}</div></> : <span className="text-muted-foreground">—</span>}</td>
          </tr>
          {expanded && <tr className="bg-muted/40"><td /><td colSpan={8} className="px-3 py-3 text-xs leading-relaxed"><div><b>{tx("做什么：", "What it does: ")}</b>{row.does ?? "—"}</div>{row.verified_basis && <div className="mt-1"><b>{tx("续验依据：", "Verification basis: ")}</b>{row.verified_basis}</div>}</td></tr>}
        </Fragment>;
      })}</tbody>
    </table></div> : <Empty>{tx("这个筛选下没有机制", "No mechanisms in this filter")}</Empty>}
  </div>;
}

function MechanismSection({ state }: { state: Ep7State }) {
  const tx = useTx();
  return <Section guide="evolution-registry" id="registry" title={tx("机制登记表", "Mechanism registry")} hint={tx("EP 里“替模型做判断或限制它怎么做”的机制逐个登记补的是哪个模型短板（补偿类，换模型要做有无对照、到期未续验建议休眠）；给模型它不可能自己知道的东西的不变类长期保留。休眠建议只列清单，不会自动关闭。", "Every mechanism that judges for the model or constrains it records which model weakness it compensates for (compensating: A/B on model change, sunset if not re-verified). Invariants that give the model facts it cannot know stay. Sunset advice is a list only; nothing is switched off automatically.")}>
    <Gate state={state}>{(data: Json) => <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
        <Stat label={tx("登记机制", "Registered")} value={data.counts.total} />
        <Stat label={tx("补偿类", "Compensating")} value={data.counts.compensating} hint={tx("补模型短板，会随模型变强下线", "Model workarounds; retired as models improve")} tone="warn" />
        <Stat label={tx("不变类", "Invariant")} value={data.counts.total - data.counts.compensating} hint={tx("安全、资源、数据契约、产品功能", "Safety, resources, data contracts, product features")} />
        <Stat label={tx("已到期", "Expired")} value={data.counts.expired} tone={data.counts.expired ? "bad" : "ok"} />
        <Stat label={tx("休眠建议 / 已休眠", "Sunset advice / dormant")} value={`${data.counts.sunset_advice} / ${data.counts.dormant}`} hint={tx(`补偿类 ${data.sunset.review_days} 天未续验即到期；自动休眠${data.sunset.auto_dormant ? "已开" : "关闭"}`, `Compensating mechanisms expire after ${data.sunset.review_days} days without re-verification; auto-dormant ${data.sunset.auto_dormant ? "on" : "off"}`)} />
      </div>
      <MechanismTable rows={data.mechanisms as Mechanism[]} />
    </div>}</Gate>
  </Section>;
}

function TierSection({ state }: { state: Ep7State }) {
  const tx = useTx();
  return <Section guide="evolution-tiers" id="tiers" title={tx("各模型当前能力档与依据", "Model tiers and basis")} hint={tx("强模型多给原料、少下结论；弱模型保留更多引导。裁决以 EP 自己的对照为准，榜单只给新模型初始档。依据列是该档的来源（对照/手工/家族判断/榜单/默认）。", "Strong models get more raw material and fewer conclusions; weak models keep more guidance. EP's own A/B decides; leaderboards only seed new models. Basis shows where the tier came from (A/B, manual, family, leaderboard, default).")}>
    <Gate state={state}>{(data: Json) => <div className="space-y-5">
      <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[720px]")} data-testid="tier-rules"><thead><tr><th>{tx("模型标识匹配", "Model match")}</th><th>{tx("档", "Tier")}</th><th>{tx("投递方式", "Delivery")}</th><th>{tx("来源层", "Layer")}</th><th>{tx("定档日", "Decided")}</th><th>{tx("依据", "Basis")}</th></tr></thead>
        <tbody>{(data.tier_rules as Json[]).map((row, index) => <tr key={`${row.match}-${index}`} className="align-top">
          <td className="py-2 font-mono text-xs">{row.match}</td><td className="py-2"><Badge tone={TIER_TONE[row.tier] ?? "info"}>{tierLabel(tx, row.tier)}</Badge></td>
          <td className="py-2 text-xs">{row.mode}</td><td className="py-2 text-xs">{row.layer}</td><td className="whitespace-nowrap py-2 text-xs tabular-nums">{row.decided_at ?? "—"}</td><td className="max-w-[28rem] py-2 text-xs text-muted-foreground">{row.basis}</td></tr>)}</tbody></table></div>
      <div>
        <div className="mb-2 text-xs font-medium">{tx(`近期实际出现的模型（来自回执轨迹；样本 ${formatCount(data.tier_sample.turn_traces)} 轮、结果信号 ${formatCount(data.tier_sample.signals_total)} 条）`, `Models seen recently (from turn receipts; ${formatCount(data.tier_sample.turn_traces)} turns, ${formatCount(data.tier_sample.signals_total)} outcome signals)`)}</div>
        {(data.observed_models as Json[]).length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "min-w-[640px]")}><thead><tr><th>{tx("模型标识", "Model")}</th><th>{tx("轮数", "Turns")}</th><th>{tx("当前档", "Tier")}</th><th>{tx("来源层", "Layer")}</th><th>{tx("各投递臂（轮数 / 负向信号率）", "Arms (turns / negative-signal rate)")}</th></tr></thead>
          <tbody>{(data.observed_models as Json[]).map((row) => <tr key={row.model} className="align-top"><td className="py-2 font-mono text-xs">{row.model}</td><td className="py-2 tabular-nums">{formatCount(row.turns)}</td>
            <td className="py-2">{row.tier ? <Badge tone={TIER_TONE[row.tier] ?? "info"}>{tierLabel(tx, row.tier)}</Badge> : "—"}</td><td className="py-2 text-xs">{row.layer ?? "—"}</td>
            <td className="py-2 text-xs">{Object.entries(row.arms as Record<string, Json>).map(([arm, cell]) => <span key={arm} className="mr-3 inline-block whitespace-nowrap">{arm}：{formatCount(cell.turns)} / {cell.bad_rate ?? "—"}</span>)}</td></tr>)}</tbody></table></div> : <Empty>{tx("窗口内没有可归档的模型回执", "No model receipts to classify in this window")}</Empty>}
      </div>
    </div>}</Gate>
  </Section>;
}

function RuleLedgerSection() {
  const tx = useTx();
  const state = useEp7("kb-governance");
  return <Section guide="evolution-rules" id="rules" title={tx("规则台账概况", "Rule ledger")} hint={tx("元认知文档里每条规则的类别（domain_invariant 不随模型变；model_workaround 换模型时成组对照）、有益/有害累计与回放核验。只显示规则编号。", "Category of each rule in the metacognition docs (domain_invariant stays; model_workaround is A/B-tested on model change), helpful / harmful counts and replay checks. Only rule ids are shown.")}>
    <Gate state={state}>{(data: Json) => {
      const ledger = data.rule_ledger;
      if (!ledger) return <Empty>{tx("规则台账暂无数据", "No rule ledger data yet")}</Empty>;
      return <div className="space-y-4">
        <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
          <Stat label={tx("规则条数", "Rules")} value={ledger.rules} hint={tx(`统计窗口 ${ledger.window_days} 天`, `${ledger.window_days}-day window`)} />
          {Object.entries((ledger.counts ?? {}) as Record<string, number>).map(([key, value]) => <Stat key={key} label={key} value={value} />)}
          <Stat label={tx("可退役候选", "Retire candidates")} value={(ledger.retire_candidates ?? []).length} hint={tx("回放显示去掉也不再出错", "Replay shows no errors without them")} tone={(ledger.retire_candidates ?? []).length ? "warn" : undefined} />
        </div>
        {(ledger.top_harmful ?? []).length > 0 && <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "text-xs")}><thead><tr><th>{tx("规则", "Rule")}</th><th>{tx("文档", "Doc")}</th><th>{tx("类别", "Kind")}</th><th className="text-right">{tx("有害", "Harmful")}</th><th className="text-right">{tx("有益", "Helpful")}</th><th className="text-right">{tx("回放", "Replay")}</th></tr></thead>
          <tbody>{(ledger.top_harmful as Json[]).map((row) => <tr key={row.rule}><td className="py-1.5 font-mono">{row.rule}</td><td className="font-mono">{row.doc}</td><td>{row.kind}</td><td className={cn("text-right tabular-nums", TONE_TEXT.bad)}>{formatCount(row.harmful)}</td><td className="text-right tabular-nums">{formatCount(row.helpful)}</td><td className="text-right tabular-nums">{row.replay_verified}/{row.replay_cases}</td></tr>)}</tbody></table></div>}
        {ledger.budget && <div className="text-xs text-muted-foreground">{tx("条目上限：", "Entry limits: ")}<span className="font-mono">{JSON.stringify(ledger.budget.live ?? ledger.budget)}</span></div>}
      </div>;
    }}</Gate>
  </Section>;
}

function BudgetSection() {
  const tx = useTx();
  const state = useEp7("budget");
  return <Section guide="evolution-budget" id="budget" title={tx("预算与离账用量", "Budget and off-ledger usage")} hint={tx("离账（不走统一预算闸门）的模型调用，按调用方汇总；新增的消耗方必须先登记子预算。", "Model calls that bypass the unified budget gate, grouped by caller. New consumers must register a sub-budget first.")}>
    <Gate state={state}>{(data: Json) => <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <Stat label={tx(`近 ${data.window_days} 天调用`, `Calls, last ${data.window_days} days`)} value={data.calls} hint={tx(`失败 ${formatCount(data.failed)}`, `${formatCount(data.failed)} failed`)} tone={data.failed ? "warn" : undefined} />
        <Stat label={tx("离账 Token 合计", "Off-ledger tokens")} value={data.tokens} hint={data.per_day?.[0]?.day ? tx(`记录自 ${data.per_day[0].day} 起；不含记忆提炼与整理，全部用量见“主供应商与备用供应商”`, `Recorded since ${data.per_day[0].day}; excludes extraction and consolidation. Full usage is under Providers and fallback`) : undefined} />
        <Stat label={tx("今日账本", "Today's ledger")} value={data.today_ledger.tokens ?? 0} hint={data.today_ledger.day ?? ""} />
        <Stat label={tx("调用方数", "Callers")} value={data.by_caller.length} />
      </div>
      <BarList rows={(data.by_caller as Json[]).map((row) => ({ label: row.caller, value: row.tokens }))} color="#f59e0b" suffix=" tok" />
    </div>}</Gate>
  </Section>;
}

function EpisodeSection() {
  const tx = useTx();
  const state = useEp7("episodes");
  return <Section guide="evolution-episodes" id="episodes" title={tx("纪要与交接卡", "Episodes and handoff cards")} hint={tx("情景纪要按层的篇数与长度；交接卡由会话现场生成，字数上限由配置决定。", "Episode summaries per level with counts and lengths; handoff cards are generated live per session, with a configured character limit.")}>
    <Gate state={state}>{(data: Json) => <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        {Object.entries(data.levels as Record<string, Json>).map(([level, row]) => <Stat key={level} label={tx(`${level} 层纪要`, `${level} episodes`)} value={row.docs} hint={tx(`字符 p50 ${formatCount(row.chars_p50)} · 最大 ${formatCount(row.chars_max)}`, `Chars p50 ${formatCount(row.chars_p50)} · max ${formatCount(row.chars_max)}`)} />)}
        <Stat label={tx("交接卡字数上限", "Handoff card char limit")} value={data.handoff_card_max_chars ?? "—"} />
      </div>
      <div className="rounded-lg border border-border bg-muted/30 p-3 text-xs leading-relaxed text-muted-foreground" data-testid="handoff-card-columns">
        <div className="mb-1 font-medium text-foreground">{tx("交接卡栏目（会话现场生成，不存档）", "Handoff card columns (generated live, not archived)")}</div>
        {tx("当前目标 · 不许做 · ", "Goal · Don't · ")}<b className="text-foreground">{tx("约束", "Constraints")}</b>{tx(" · 已做决定 · 进行到哪 · 下一步 · 已否决。", " · Decisions · Progress · Next · Rejected.")}
        {tx("“约束”是数量或范围上的限制（如“别超过 6 个”“最多 3 次”），单独成栏、不并进“不许做”；没有纪要、只能从原始事件规则匹配时，禁令与约束只是线索，以用户原话为准。字数超限时先砍已否决、已做决定、约束、进行到哪、下一步，禁令最后才砍。",
          " “Constraints” are limits on quantity or scope (e.g. “no more than 6”, “at most 3 times”) and have their own column apart from “Don't”. Without an episode summary, rule-matched bans and constraints are only hints; the user's own words win. When over the limit, Rejected, Decisions, Constraints, Progress and Next are cut first; bans go last.")}
      </div>
      {data.session_mapping && <div className="text-xs text-muted-foreground">{tx("旧格式纪要映射六栏：", "Legacy episodes mapped to six columns: ")}{Object.entries(data.session_mapping as Record<string, number>).map(([key, value]) => `${key} ${formatCount(value)}`).join(" · ")}</div>}
    </div>}</Gate>
  </Section>;
}

export function EvolutionView() {
  const tx = useTx();
  const state = useEp7("evolution");
  return <div className="space-y-5" data-testid="evolution-view">
    <PageHeader kicker="Evolution & Constraints" title={tx("进化与约束", "Evolution & constraints")} loading={state.loading} intro={<>{tx("机制登记、模型分档、规则台账、预算用量与纪要。这里回答三个问题：哪些机制是在替当前这代模型兜底、它们什么时候该下线、每个模型现在被当作哪一档。", "Mechanism registry, model tiers, rule ledger, budget usage and episodes. It answers three questions: which mechanisms backstop the current model generation, when they should retire, and which tier each model is treated as.")}<ReadOnlyNote /></>} onReload={() => void state.reload()} />
    <MechanismSection state={state} />
    <TierSection state={state} />
    <RuleLedgerSection />
    <BudgetSection />
    <EpisodeSection />
  </div>;
}
