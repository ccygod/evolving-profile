"use client";

import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useEffect, useState, type ReactNode } from "react";
import { useBank } from "@/lib/bank-context";
import { useEp7 } from "@/lib/use-ep7";
import { pct, type Json } from "@/lib/ep7";
import { MethodQualityCards } from "@/components/utility-panels";
import { Badge, BarList, Empty, Gate, Loading, ReadOnlyNote, Section, Stat, SURFACE_CLASS, TABLE_CLASS, TONE_TEXT, Unavailable } from "@/components/ep7-ui";
import { formatCount, formatDateTime, useTx, type Tx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

const roleLabel = (tx: Tx, key: string) => ({ user: tx("用户原话", "User's own words"), assistant: tx("助手转述", "Assistant paraphrase"), inferred_projection: tx("推断投影", "Inferred projection"), "(无)": tx("未标注来源角色", "No source role") } as Record<string, string>)[key] ?? key;
const signalLabel = (tx: Tx, key: string) => ({
  correction: tx("纠正", "Correction"), suspected_correction: tx("疑似纠正", "Suspected correction"), reask: tx("重问", "Re-ask"), explicit_positive: tx("明确肯定", "Explicit approval"), edit_churn: tx("反复改写", "Edit churn"),
  test_failed: tx("测试失败", "Test failed"), test_recovered: tx("测试恢复", "Test recovered"), lint_failed: tx("lint 失败", "Lint failed"), lint_recovered: tx("lint 恢复", "Lint recovered"), build_failed: tx("构建失败", "Build failed"), build_recovered: tx("构建恢复", "Build recovered"),
  change_discarded: tx("改动被丢弃", "Change discarded"), commit_reverted: tx("提交被回滚", "Commit reverted"),
} as Record<string, string>)[key] ?? key;

/** 图表在明暗两套配色下都可读：网格、坐标轴和提示框走语义色。 */
const CHART_GRID = { strokeDasharray: "3 3", stroke: "var(--border)" };
const CHART_TOOLTIP = { background: "var(--popover)", border: "1px solid var(--border)", borderRadius: 8, fontSize: 12, color: "var(--popover-foreground)" };

function SubTitle({ children }: { children: ReactNode }) {
  return <div className="mb-2 text-xs font-medium">{children}</div>;
}

// ---------------------------------------------------------------- 记忆页：取代链、来源权威、结果信号

/** 被衍生层过滤隐藏的观察数：默认视图与 include_superseded=true 的总数之差。 */
function VisibilitySection() {
  const tx = useTx();
  const { currentBank } = useBank();
  const [state, setState] = useState<Json | null>(null);
  useEffect(() => {
    if (!currentBank) return;
    let alive = true;
    fetch(`/api/evolving-profile/superseded-visibility?bank_id=${encodeURIComponent(currentBank)}`, { cache: "no-store" })
      .then((response) => response.json()).then((body) => { if (alive) setState(body); })
      .catch((error) => { if (alive) setState({ available: false, reason: String(error) }); });
    return () => { alive = false; };
  }, [currentBank]);
  return <Section id="visibility" title={tx("API 可见性对照", "API visibility check")} hint={tx("同一个观察列表，默认视图与带 include_superseded=true 各取一次总数。API 的衍生层过滤打开后，不带这个参数的页面看不到已退役或被取代的观察；差值就是被隐藏的条数。", "The same observation list counted twice: default view and include_superseded=true. With the derived-layer filter on, pages without the flag cannot see retired or superseded observations; the difference is how many are hidden.")}>
    {!state ? <Loading /> : state.available === false ? <Unavailable reason={state.reason} /> : <div className="grid gap-3 md:grid-cols-3" data-testid="visibility-counts">
      <Stat label={tx("默认视图的观察", "Observations, default view")} value={state.current} />
      <Stat label={tx("含已取代的观察", "Including superseded")} value={state.with_superseded} hint="include_superseded=true" />
      <Stat label={tx("被过滤隐藏", "Hidden by filter")} value={state.hidden} hint={state.hidden ? tx("只在带参数的页面可见", "Visible only with the flag") : tx("衍生层过滤未开，或没有已退役的观察", "Filter is off, or nothing is retired")} tone={state.hidden ? "warn" : undefined} />
    </div>}
  </Section>;
}

export function LifecyclePanel() {
  const tx = useTx();
  const supersession = useEp7("supersession");
  const outcome = useEp7("outcome-signals");
  return <div className="space-y-4" data-testid="lifecycle-panel">
    <p className="text-sm text-muted-foreground">{tx("记忆写入后的生命周期：被取代的旧值只打标记、不删除、不改原文；结果信号是事后从对话和代码里抽取的纠正、重问、回滚等线索。", "What happens after a memory is written: superseded values are only marked, never deleted or edited; outcome signals are corrections, re-asks, rollbacks and similar cues extracted afterwards from chats and code.")}<ReadOnlyNote /></p>
    <Section id="supersession" title={tx("取代链统计", "Supersession")} hint={tx("按取代范围（scope）计数。重复＝文本完全相同、保留一条；数值取代＝同一属性的新值取代旧值；冲突与待复核＝模型或规则拿不准、留给之后处理的条目。", "Counted by scope. Duplicate = identical text, one kept; value = a newer value of the same attribute replaces the old; conflicts and needs-review = undecided items left for later.")}>
      <Gate state={supersession}>{(data: Json) => {
        const scope = (name: string) => (data.by_scope as Json[]).find((row) => row.scope === name)?.count ?? 0;
        const other = (data.by_scope as Json[]).filter((row) => !["(现行)", "duplicate", "value"].includes(row.scope));
        return <div className="space-y-5">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
            <Stat label={tx("记忆总数", "Memories")} value={data.total} hint={tx(`现行 ${formatCount(data.active)}`, `${formatCount(data.active)} active`)} />
            <Stat label={tx("重复", "Duplicates")} value={scope("duplicate")} />
            <Stat label={tx("数值取代", "Value supersessions")} value={scope("value")} hint={scope("value") ? undefined : tx("回填尚未执行", "Backfill not run yet")} />
            <Stat label={tx("冲突", "Conflicts")} value={data.conflicts} tone={data.conflicts ? "warn" : undefined} />
            <Stat label={tx("待复核", "Needs review")} value={data.needs_review} tone={data.needs_review ? "warn" : undefined} />
            <Stat label={tx("其他取代", "Other")} value={other.reduce((sum, row) => sum + row.count, 0)} hint={other.map((row) => `${row.label} ${formatCount(row.count)}`).join(" · ") || tx("观察合并 / 撤回", "Observation merges / withdrawals")} />
          </div>
          <div className="grid gap-5 xl:grid-cols-2">
            <div><SubTitle>{tx("最近的取代记录（只显示 id 前缀）", "Recent supersessions (id prefixes only)")}</SubTitle>
              {(data.recent_supersessions as Json[]).length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "text-xs")}><thead><tr><th>id</th><th>{tx("范围", "Scope")}</th><th>{tx("记录时间", "Recorded")}</th><th>{tx("批次", "Batch")}</th></tr></thead>
                <tbody>{(data.recent_supersessions as Json[]).map((row) => <tr key={`${row.id}${row.recorded_at}`}><td className="py-1.5 font-mono">{row.id}</td><td>{row.scope}</td><td className="whitespace-nowrap tabular-nums">{formatDateTime(row.recorded_at, true)}</td><td className="font-mono text-[10px]">{row.batch}</td></tr>)}</tbody></table></div> : <Empty>{tx("还没有取代记录", "No supersessions yet")}</Empty>}</div>
            <div><SubTitle>{tx("最近的冲突与待复核原因", "Recent conflicts and review reasons")}</SubTitle>
              {(data.recent_conflicts as Json[]).length ? <table className={cn(TABLE_CLASS, "mb-3 text-xs")}><tbody>{(data.recent_conflicts as Json[]).map((row) => <tr key={row.id}><td className="py-1.5 font-mono">{row.id}</td><td className="font-mono">↔ {row.with}</td><td className="text-muted-foreground">{row.reason ?? ""}</td></tr>)}</tbody></table> : <div className="mb-3 text-xs text-muted-foreground">{tx("没有记录在案的冲突。", "No recorded conflicts.")}</div>}
              {(data.review_reasons as Json[]).length > 0 && <BarList rows={(data.review_reasons as Json[]).map((row) => ({ label: row.reason ?? tx("（文字已关闭）", "(text disabled)"), value: row.count }))} color="#f59e0b" />}
            </div>
          </div>
        </div>;
      }}</Gate>
    </Section>

    <VisibilitySection />

    <Section id="authority" title={tx("来源权威分布", "Source authority")} hint={tx("现行记忆按来源角色分；观察（派生）按有没有独立的用户原话来源分——只有助手转述或自我复述的来源不算用户证言。", "Active memories by source role; derived observations by whether they have an independent source in the user's own words. Assistant paraphrase or self-restatement does not count as user testimony.")}>
      <Gate state={supersession}>{(data: Json) => <div className="grid gap-5 xl:grid-cols-2">
        <div><SubTitle>{tx("现行记忆的来源角色", "Source roles of active memories")}</SubTitle>
          <BarList rows={Object.entries(data.source_roles as Record<string, number>).map(([key, value]) => ({ label: roleLabel(tx, key), value }))} color="#10b981" /></div>
        <div><SubTitle>{tx("观察的来源权威", "Observation source authority")}</SubTitle>
          {Object.keys(data.observation_authority).length ? <BarList rows={Object.entries(data.observation_authority as Record<string, number>).map(([label, value]) => ({ label, value }))} color="#8b5cf6" /> : <Empty>{tx("没有带来源权威标记的观察", "No observations carry an authority mark")}</Empty>}</div>
      </div>}</Gate>
    </Section>

    <Section id="outcome" title={tx("结果信号（近 30 天）", "Outcome signals (30 days)")} hint={tx("从对话和编码会话事后抽取，绑定到回执 id 的才能反推到当时注入了什么。根因标签沿用四分法：规则对但没照做、规则有错、没有规则、不是规则的问题。", "Extracted afterwards from chat and coding sessions; only signals bound to a receipt id can be traced back to what was injected. Root causes use four labels: rule right but not followed, rule wrong, no rule, not a rule problem.")}>
      <Gate state={outcome}>{(data: Json) => {
        const causes = data.root_causes as Record<string, number>;
        return <div className="space-y-5">
          <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
            <Stat label={tx("近 30 天信号", "Signals, 30 days")} value={data.window_total} hint={tx(`累计 ${formatCount(data.total_all_time)}`, `${formatCount(data.total_all_time)} all time`)} />
            <Stat label={tx("已绑定回执", "Bound to receipts")} value={data.with_check_id} hint={tx(`占累计 ${pct(data.total_all_time ? data.with_check_id / data.total_all_time : null, 0)}`, `${pct(data.total_all_time ? data.with_check_id / data.total_all_time : null, 0)} of all time`)} />
            <Stat label={tx("最近一条", "Latest")} value={<span className="text-xl">{data.last_signal_at ? formatDateTime(data.last_signal_at) : "—"}</span>} />
            <Stat label={tx("已标根因", "Root cause labelled")} value={Object.entries(causes).filter(([key]) => key !== "未标注").reduce((sum, [, value]) => sum + value, 0)} hint={tx(`未标注 ${formatCount(causes["未标注"] ?? 0)}`, `${formatCount(causes["未标注"] ?? 0)} unlabelled`)} />
          </div>
          <div className="grid gap-5 xl:grid-cols-2">
            <div><SubTitle>{tx("按类型分布", "By type")}</SubTitle>
              <BarList rows={(data.by_type as Json[]).map((row) => ({ label: `${signalLabel(tx, row.type)}（${row.category === "dialog" ? tx("对话", "chat") : tx("编码", "code")}）`, value: row.n }))} color="#2563eb" /></div>
            <div><SubTitle>{tx("每日信号数", "Signals per day")}</SubTitle>
              {(data.per_day as Json[]).length ? <div className="h-44"><ResponsiveContainer width="100%" height="100%"><BarChart data={data.per_day}>
                <CartesianGrid {...CHART_GRID} /><XAxis dataKey="day" stroke="var(--muted-foreground)" tick={{ fontSize: 10 }} tickFormatter={(value) => String(value).slice(5)} /><YAxis stroke="var(--muted-foreground)" tick={{ fontSize: 11 }} allowDecimals={false} /><Tooltip contentStyle={CHART_TOOLTIP} cursor={{ fill: "var(--accent)" }} />
                <Bar isAnimationActive={false} dataKey="n" name={tx("信号数", "Signals")} fill="#2563eb" radius={[3, 3, 0, 0]} /></BarChart></ResponsiveContainer></div> : <Empty>{tx("窗口内没有信号", "No signals in this window")}</Empty>}</div>
          </div>
          <div><SubTitle>{tx("按宿主", "By host")}</SubTitle><BarList rows={Object.entries(data.by_host as Record<string, number>).map(([label, value]) => ({ label, value }))} color="#06b6d4" /></div>
        </div>;
      }}</Gate>
    </Section>
  </div>;
}

// ---------------------------------------------------------------- 偏好页：层级、作用域、硬谓词、评审队列

const tierName = (tx: Tx, key: string) => ({ stable: tx("稳定偏好", "Stable"), situational: tx("情境偏好", "Situational") } as Record<string, string>)[key] ?? key;
const kindName = (tx: Tx, key: string) => ({ user_preference: tx("普通偏好", "Preference"), hard_predicate: tx("硬谓词", "Hard predicate"), assistant_compensation: tx("助手补偿规则", "Assistant compensation") } as Record<string, string>)[key] ?? key;
const queueName = (tx: Tx, key: string) => ({ passed: tx("通过", "Passed"), not_passed: tx("未通过", "Not passed"), unreviewed: tx("未评审（可重试）", "Unreviewed (retryable)") } as Record<string, string>)[key] ?? key;

export function PreferenceGovernancePanel() {
  const tx = useTx();
  const state = useEp7("preference-governance");
  return <Section id="preference-governance" title={tx("偏好治理", "Preference governance")} hint={tx("层级与作用域覆盖率、硬谓词清单、评审队列。偏好陈述只显示截断的一句；状态服务可用 EP_STATUS_PROJECTION_TEXT=off 关闭文字。", "Tier and scope coverage, hard predicates, and the review queue. Statements are truncated to one sentence; set EP_STATUS_PROJECTION_TEXT=off on the status service to hide text.")}>
    <Gate state={state}>{(data: Json) => {
      const cov = data.coverage as Record<string, Json>;
      const review = data.review as Json;
      return <div className="space-y-5" data-testid="preference-governance">
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
          <Stat label={tx("现行偏好", "Active preferences")} value={data.units} hint={tx(`通过线 ${review.pass_line ?? "—"}`, `Pass line ${review.pass_line ?? "—"}`)} />
          {Object.entries(data.tiers as Record<string, number>).map(([key, value]) => <Stat key={key} label={tierName(tx, key)} value={value} />)}
          <Stat label={tx("硬谓词", "Hard predicates")} value={data.hard_predicate_count} />
          <Stat label={tx("未评审候选", "Unreviewed candidates")} value={review.unreviewed_candidates ?? "—"} tone={review.unreviewed_candidates ? "warn" : undefined} hint={tx("待语义评审的合并候选", "Merge candidates awaiting semantic review")} />
        </div>
        <div className="grid gap-5 xl:grid-cols-3">
          <div><SubTitle>{tx("作用域覆盖率", "Scope coverage")}</SubTitle>
            <BarList rows={[[tx("领域", "Domains"), cov.domains], [tx("媒介", "Media"), cov.media], [tx("项目", "Projects"), cov.projects], [tx("适用条件", "Applies when"), cov.applies_when], [tx("例外", "Exceptions"), cov.exceptions]].map(([label, value]) => ({ label: label as string, value: Math.round(((value as Json).rate ?? 0) * 100) }))} suffix="%" color="#2563eb" /></div>
          <div><SubTitle>{tx("偏好类型与证据强度", "Kinds and evidence strength")}</SubTitle>
            <BarList rows={[...Object.entries(data.kinds as Record<string, number>).map(([key, value]) => ({ label: kindName(tx, key), value })), ...Object.entries(data.evidence_strength as Record<string, number>).map(([key, value]) => ({ label: `${tx("证据", "Evidence")} ${key}`, value }))]} color="#8b5cf6" /></div>
          <div><SubTitle>{tx("七维分布", "Seven dimensions")}</SubTitle>
            <BarList rows={Object.entries(data.dimensions as Record<string, number>).map(([label, value]) => ({ label, value }))} color="#10b981" /></div>
        </div>
        <div>
          <SubTitle>{tx("评审队列（通过 / 未评审 / 可复审）", "Review queue (passed / unreviewed / re-reviewable)")}</SubTitle>
          <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
            <Stat label={tx("已通过并发布", "Passed and published")} value={review.published} />
            <Stat label={tx("未评审候选", "Unreviewed candidates")} value={review.unreviewed_candidates ?? "—"} hint={review.candidates_at ? tx(`截至 ${formatDateTime(review.candidates_at)}`, `As of ${formatDateTime(review.candidates_at)}`) : undefined} />
            <Stat label={tx("可复审队列", "Re-review queue")} value={review.queue_available ? review.queue_total : tx("未生成", "Not generated")} hint={review.queue_available ? tx(`其中可重试 ${formatCount(review.retryable)}`, `${formatCount(review.retryable)} retryable`) : tx("队列文件在首次评审批处理后生成", "Created after the first review batch")} />
            <div className={cn("p-4 text-xs", SURFACE_CLASS)}><div className="mb-1.5 font-medium text-muted-foreground">{tx("队列状态", "Queue status")}</div>
              {review.queue_available ? Object.entries(review.queue_status as Record<string, number>).map(([key, value]) => <div key={key} className="flex justify-between gap-2"><span>{queueName(tx, key)}</span><span className="tabular-nums">{formatCount(value)}</span></div>) : <span className="text-muted-foreground">{tx("暂无", "None")}</span>}</div>
          </div>
        </div>
        <div>
          <SubTitle>{tx("硬谓词（用户明确定下的禁令与“忘掉某事”）", "Hard predicates (explicit bans and “forget this”)")}</SubTitle>
          {(data.hard_predicates as Json[]).length ? <div className="max-h-72 overflow-auto"><table className={cn(TABLE_CLASS, "min-w-[720px] text-xs")} data-testid="hard-predicates"><thead className="sticky top-0 bg-card"><tr><th>id</th><th>{tx("类型", "Type")}</th><th className="whitespace-nowrap">{tx("层级", "Tier")}</th><th>{tx("领域", "Domains")}</th><th>{tx("陈述（截断）", "Statement (truncated)")}</th></tr></thead>
            <tbody>{(data.hard_predicates as Json[]).map((row, index) => <tr key={`${row.id}${index}`} className="align-top"><td className="max-w-[12rem] truncate py-1.5 font-mono" title={row.id}>{row.id}</td><td>{row.type}<div className="text-[10px] text-muted-foreground">{row.basis}</div></td><td className="whitespace-nowrap">{tierName(tx, row.tier)}</td><td>{(row.domains as string[]).join(tx("、", ", ")) || "—"}</td><td className="max-w-[24rem] text-muted-foreground">{row.statement ?? tx("（文字已关闭）", "(text disabled)")}</td></tr>)}</tbody></table></div> : <Empty>{tx("没有硬谓词", "No hard predicates")}</Empty>}
        </div>
      </div>;
    }}</Gate>
  </Section>;
}

// ---------------------------------------------------------------- 知识库页：治理

export function KbGovernancePanel() {
  const tx = useTx();
  const state = useEp7("kb-governance");
  return <div className="space-y-4" data-testid="kb-governance">
    <p className="text-sm text-muted-foreground">{tx("知识库治理的只读视图：漂移项（已退役的说法还被现行文档当现在时用）、待复核、零结果分流、合并账本与方法论质量五项。合并撤销只能通过 kb_ledger 工具完成，本页不提供写操作。", "Read-only knowledge-base governance: drift (retired terms still used in the present tense), pending review, zero-result triage, the merge ledger and five method-quality checks. Merges can only be undone with the kb_ledger tool; this page writes nothing.")}</p>
    <Gate state={state}>{(data: Json) => <>
      <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
        <Stat label={tx("漂移项", "Drift")} value={data.drift?.count ?? "—"} tone={data.drift?.count ? "warn" : "ok"} hint={tx(`已退役 ${formatCount(data.drift?.retired)} · 共 ${formatCount(data.drift?.docs)} 篇`, `${formatCount(data.drift?.retired)} retired · ${formatCount(data.drift?.docs)} docs`)} />
        <Stat label={tx("待复核（级联）", "Pending review (cascade)")} value={data.pending_review?.count ?? "—"} hint={tx(`依赖边 ${formatCount(data.pending_review?.edges)}`, `${formatCount(data.pending_review?.edges)} dependency edges`)} />
        <Stat label={tx("零结果分流", "Zero-result triage")} value={Object.values((data.zero_triage?.counts ?? {}) as Record<string, number>).reduce((a, b) => a + b, 0)} hint={tx("缺别名 / 缺内容 / 软零结果", "Missing alias / missing content / soft zero")} />
        <Stat label={tx("合并账本", "Merge ledger")} value={Object.values((data.merge_ledger?.counts ?? {}) as Record<string, number>).reduce((a, b) => a + b, 0)} hint={tx(`已撤销 ${formatCount(data.merge_ledger?.undone ?? 0)} · 待落账 ${formatCount(data.merge_ledger?.pending_routes ?? 0)}`, `${formatCount(data.merge_ledger?.undone ?? 0)} undone · ${formatCount(data.merge_ledger?.pending_routes ?? 0)} pending`)} />
      </div>
      <Section id="drift" title={tx("漂移项", "Drift")} hint={tx("已退役或被取代的说法仍被现行文档当作现在时提到。只给文档路径、行号与被提到的退役对象。", "Retired or superseded terms still referred to in the present tense by live docs. Only path, line and the retired term are shown.")}>
        {data.drift?.items?.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "text-xs")}><thead><tr><th>{tx("文档", "Doc")}</th><th>{tx("行", "Line")}</th><th>{tx("退役对象", "Retired term")}</th><th>{tx("类型", "Kind")}</th><th>{tx("取代者", "Replaced by")}</th></tr></thead>
          <tbody>{(data.drift.items as Json[]).map((row, index) => <tr key={`${row.path}${row.line_no}${index}`}><td className="break-all py-1.5">{row.path}</td><td className="tabular-nums">{row.line_no}</td><td className="font-mono">{row.token}</td><td>{row.kind}</td><td className="break-all">{row.superseded_by ?? "—"}</td></tr>)}</tbody></table></div> : <Empty>{tx("没有漂移项", "No drift")}</Empty>}
      </Section>
      <div className="grid gap-4 xl:grid-cols-2">
        <Section id="pending" title={tx("待复核", "Pending review")} hint={tx("上游文档变更后，声明了依赖的下游文档被标到这里。", "Downstream docs that declare a dependency land here after their upstream changes.")}>
          {data.pending_review?.items?.length ? <ul className="divide-y divide-border/70 text-xs">{(data.pending_review.items as Json[]).map((row, index) => <li key={index} className="break-all py-1.5">{row.path ?? row.doc}<span className="ml-2 text-muted-foreground">{row.reason}</span></li>)}</ul> : <Empty>{tx("没有待复核文档", "No docs pending review")}</Empty>}
        </Section>
        <Section id="zero" title={tx("零结果分流", "Zero-result triage")} hint={tx("缺别名的补别名、缺内容的生成补写建议；“最相近的也离题”记为软零结果。", "Missing aliases get alias suggestions, missing content gets write-up suggestions; “even the closest hit is off-topic” counts as a soft zero.")}>
          {["missing_alias", "missing_content", "soft_zero"].map((key) => <div key={key} className="mb-3">
            <div className="mb-1 text-xs font-medium">{key === "missing_alias" ? tx("缺别名", "Missing alias") : key === "missing_content" ? tx("缺内容", "Missing content") : tx("软零结果", "Soft zero")} <span className="tabular-nums text-muted-foreground">{formatCount(data.zero_triage?.counts?.[key] ?? 0)}</span></div>
            {(data.zero_triage?.[key] as Json[] | undefined)?.length ? <ul className="divide-y divide-border/70 text-xs">{(data.zero_triage[key] as Json[]).map((row, index) => <li key={index} className="py-1.5"><span className="text-muted-foreground">{formatDateTime(row.at)} · {row.host} · {row.how}</span><div>{row.query ?? tx("（查询文字已关闭）", "(query text disabled)")}</div>{row.target && <div className="break-all text-muted-foreground">{tx("建议别名落点：", "Suggested alias target: ")}{row.target}</div>}</li>)}</ul> : <div className="text-xs text-muted-foreground">{tx("无", "None")}</div>}
          </div>)}
        </Section>
      </div>
      <Section id="ledger" title={tx("合并账本", "Merge ledger")} hint={data.merge_ledger?.undo_note}>
        {data.merge_ledger?.items?.length ? <div className="overflow-x-auto"><table className={cn(TABLE_CLASS, "text-xs")}><thead><tr><th>{tx("账本 id", "Ledger id")}</th><th>{tx("时间", "Time")}</th><th>{tx("路由", "Route")}</th><th>{tx("宿主", "Host")}</th><th>{tx("已撤销", "Undone")}</th></tr></thead>
          <tbody>{(data.merge_ledger.items as Json[]).map((row) => <tr key={row.id}><td className="py-1.5 font-mono">{row.id}</td><td className="whitespace-nowrap">{formatDateTime(row.at)}</td><td><Badge>{row.route ?? row.branch ?? "—"}</Badge></td><td>{row.host}</td><td className={row.undone ? TONE_TEXT.warn : undefined}>{row.undone ? tx("是", "Yes") : tx("否", "No")}</td></tr>)}</tbody></table></div> : <Empty>{tx("账本里还没有四分支路由的记录（新建 / 并列 / 融合 / 取代都会在这里落账）", "No four-way routing records yet (new / parallel / merge / supersede all land here)")}</Empty>}
      </Section>
      <Section id="method-quality" title={tx("方法论质量五项（I11）", "Method quality (I11)")} hint={tx("有它没它的差值、跨项目复用率、不误伤邻近题、规则密度、可追溯。n 是样本量，样本小时只作趋势参考。", "With-vs-without delta, cross-project reuse, no collateral damage, rule density and traceability. n is the sample size; small samples only show a trend.")}>
        {data.method_quality ? <MethodQualityCards data={data.method_quality as Json} /> : <Empty>{tx("方法论质量暂无数据（取数失败或知识库未就绪）", "No method-quality data (fetch failed or knowledge base not ready)")}</Empty>}
      </Section>
    </>}</Gate>
  </div>;
}
