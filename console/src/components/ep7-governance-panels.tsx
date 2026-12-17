"use client";

import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { useEffect, useState } from "react";
import { useBank } from "@/lib/bank-context";
import { useEp7 } from "@/lib/use-ep7";
import { pct, type Json } from "@/lib/ep7";
import { MethodQualityCards } from "@/components/utility-panels";
import { Badge, BarList, Empty, Gate, Loading, Section, Stat, Unavailable, readOnlyNote } from "@/components/ep7-ui";

const ROLE_LABELS: Record<string, string> = { user: "用户原话", assistant: "助手转述", inferred_projection: "推断投影", "(无)": "未标注来源角色" };
const SIGNAL_LABELS: Record<string, string> = {
  correction: "纠正", suspected_correction: "疑似纠正", reask: "重问", explicit_positive: "明确肯定", edit_churn: "反复改写",
  test_failed: "测试失败", test_recovered: "测试恢复", lint_failed: "lint 失败", build_failed: "构建失败", build_recovered: "构建恢复",
  change_discarded: "改动被丢弃", commit_reverted: "提交被回滚",
};

// ---------------------------------------------------------------- 记忆页：取代链、来源权威、结果信号

/** 被衍生层过滤隐藏的观察数：默认视图与 include_superseded=true 的总数之差。 */
function VisibilitySection() {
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
  return <Section id="visibility" title="API 可见性对照" hint="同一个观察列表，默认视图与带 include_superseded=true 各取一次总数。API 的衍生层过滤打开后，不带这个参数的页面看不到已退役或被取代的观察；差值就是被隐藏的条数。">
    {!state ? <Loading /> : state.available === false ? <Unavailable reason={state.reason} /> : <div className="grid gap-3 md:grid-cols-3" data-testid="visibility-counts">
      <Stat label="默认视图的观察" value={state.current.toLocaleString()} />
      <Stat label="含已取代的观察" value={state.with_superseded.toLocaleString()} hint="include_superseded=true" />
      <Stat label="被过滤隐藏" value={state.hidden.toLocaleString()} hint={state.hidden ? "只在带参数的页面可见" : "衍生层过滤未开，或没有已退役的观察"} tone={state.hidden ? "warn" : undefined} />
    </div>}
  </Section>;
}

export function LifecyclePanel() {
  const supersession = useEp7("supersession");
  const outcome = useEp7("outcome-signals");
  return <div className="space-y-4" data-testid="lifecycle-panel">
    <p className="text-sm text-muted-foreground">记忆写入后的生命周期：被取代的旧值只打标记、不删除、不改原文；结果信号是事后从对话和代码里抽取的纠正、重问、回滚等线索。{readOnlyNote}</p>
    <Section id="supersession" title="取代链统计" hint="按取代范围（scope）计数。重复＝文本完全相同、保留一条；数值取代＝同一属性的新值取代旧值；冲突与待复核＝模型或规则拿不准、留给之后处理的条目。">
      <Gate state={supersession}>{(data: Json) => {
        const scope = (name: string) => (data.by_scope as Json[]).find((row) => row.scope === name)?.count ?? 0;
        const other = (data.by_scope as Json[]).filter((row) => !["(现行)", "duplicate", "value"].includes(row.scope));
        return <div className="space-y-4">
          <div className="grid gap-3 md:grid-cols-3 xl:grid-cols-6">
            <Stat label="记忆总数" value={data.total.toLocaleString()} hint={`现行 ${data.active.toLocaleString()}`} />
            <Stat label="重复" value={scope("duplicate").toLocaleString()} />
            <Stat label="数值取代" value={scope("value").toLocaleString()} hint={scope("value") ? undefined : "回填尚未执行"} />
            <Stat label="冲突" value={data.conflicts.toLocaleString()} tone={data.conflicts ? "warn" : undefined} />
            <Stat label="待复核" value={data.needs_review.toLocaleString()} tone={data.needs_review ? "warn" : undefined} />
            <Stat label="其他取代" value={other.reduce((sum, row) => sum + row.count, 0).toLocaleString()} hint={other.map((row) => `${row.label} ${row.count}`).join(" · ") || "观察合并 / 撤回"} />
          </div>
          <div className="grid gap-4 xl:grid-cols-2">
            <div><div className="mb-2 text-xs font-medium">最近的取代记录（只显示 id 前缀）</div>
              {(data.recent_supersessions as Json[]).length ? <table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">id</th><th>范围</th><th>记录时间</th><th>批次</th></tr></thead>
                <tbody>{(data.recent_supersessions as Json[]).map((row) => <tr key={`${row.id}${row.recorded_at}`} className="border-t"><td className="py-1 font-mono">{row.id}</td><td>{row.scope}</td><td className="tabular-nums">{String(row.recorded_at ?? "").slice(5, 19).replace("T", " ")}</td><td className="font-mono text-[10px]">{row.batch}</td></tr>)}</tbody></table> : <Empty>还没有取代记录</Empty>}</div>
            <div><div className="mb-2 text-xs font-medium">最近的冲突与待复核原因</div>
              {(data.recent_conflicts as Json[]).length ? <table className="mb-3 w-full text-xs"><tbody>{(data.recent_conflicts as Json[]).map((row) => <tr key={row.id} className="border-t"><td className="py-1 font-mono">{row.id}</td><td className="font-mono">↔ {row.with}</td><td className="text-muted-foreground">{row.reason ?? ""}</td></tr>)}</tbody></table> : <div className="mb-3 text-xs text-muted-foreground">没有记录在案的冲突。</div>}
              {(data.review_reasons as Json[]).length > 0 && <BarList rows={(data.review_reasons as Json[]).map((row) => ({ label: row.reason ?? "（文字已关闭）", value: row.count }))} color="#f59e0b" />}
            </div>
          </div>
        </div>;
      }}</Gate>
    </Section>

    <VisibilitySection />

    <Section id="authority" title="来源权威分布" hint="现行记忆按来源角色分；观察（派生）按有没有独立的用户原话来源分——只有助手转述或自我复述的来源不算用户证言。">
      <Gate state={supersession}>{(data: Json) => <div className="grid gap-4 xl:grid-cols-2">
        <div><div className="mb-2 text-xs font-medium">现行记忆的来源角色</div>
          <BarList rows={Object.entries(data.source_roles as Record<string, number>).map(([key, value]) => ({ label: ROLE_LABELS[key] ?? key, value }))} color="#10b981" /></div>
        <div><div className="mb-2 text-xs font-medium">观察的来源权威</div>
          {Object.keys(data.observation_authority).length ? <BarList rows={Object.entries(data.observation_authority as Record<string, number>).map(([label, value]) => ({ label, value }))} color="#8b5cf6" /> : <Empty>没有带来源权威标记的观察</Empty>}</div>
      </div>}</Gate>
    </Section>

    <Section id="outcome" title="结果信号（近 30 天）" hint="从对话和编码会话事后抽取，绑定到回执 id 的才能反推到当时注入了什么。根因标签沿用四分法：规则对但没照做、规则有错、没有规则、不是规则的问题。">
      <Gate state={outcome}>{(data: Json) => <div className="space-y-4">
        <div className="grid gap-3 md:grid-cols-4">
          <Stat label="近 30 天信号" value={data.window_total} hint={`累计 ${data.total_all_time}`} />
          <Stat label="已绑定回执" value={data.with_check_id} hint={`占累计 ${pct(data.total_all_time ? data.with_check_id / data.total_all_time : null, 0)}`} />
          <Stat label="最近一条" value={String(data.last_signal_at ?? "—").slice(5, 16).replace("T", " ")} />
          <Stat label="已标根因" value={Object.entries(data.root_causes as Record<string, number>).filter(([key]) => key !== "未标注").reduce((sum, [, value]) => sum + value, 0)} hint={`未标注 ${(data.root_causes as Record<string, number>)["未标注"] ?? 0}`} />
        </div>
        <div className="grid gap-4 xl:grid-cols-2">
          <div><div className="mb-2 text-xs font-medium">按类型分布</div>
            <BarList rows={(data.by_type as Json[]).map((row) => ({ label: `${SIGNAL_LABELS[row.type] ?? row.type}（${row.category === "dialog" ? "对话" : "编码"}）`, value: row.n }))} color="#2563eb" /></div>
          <div><div className="mb-2 text-xs font-medium">每日信号数</div>
            {(data.per_day as Json[]).length ? <div className="h-44"><ResponsiveContainer width="100%" height="100%"><BarChart data={data.per_day}>
              <CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="day" tick={{ fontSize: 10 }} tickFormatter={(value) => String(value).slice(5)} /><YAxis tick={{ fontSize: 11 }} allowDecimals={false} /><Tooltip />
              <Bar isAnimationActive={false} dataKey="n" name="信号数" fill="#2563eb" /></BarChart></ResponsiveContainer></div> : <Empty>窗口内没有信号</Empty>}</div>
        </div>
        <div><div className="mb-2 text-xs font-medium">按宿主</div><BarList rows={Object.entries(data.by_host as Record<string, number>).map(([label, value]) => ({ label, value }))} color="#06b6d4" /></div>
      </div>}</Gate>
    </Section>
  </div>;
}

// ---------------------------------------------------------------- 偏好页：层级、作用域、硬谓词、评审队列

const TIER_NAMES: Record<string, string> = { stable: "稳定偏好", situational: "情境偏好" };
const KIND_NAMES: Record<string, string> = { user_preference: "普通偏好", hard_predicate: "硬谓词", assistant_compensation: "助手补偿规则" };
const QUEUE_NAMES: Record<string, string> = { passed: "通过", not_passed: "未通过", unreviewed: "未评审（可重试）" };

export function PreferenceGovernancePanel() {
  const state = useEp7("preference-governance");
  return <Section id="preference-governance" title="偏好治理（7.0）" hint="层级与作用域覆盖率、硬谓词清单、评审队列。偏好陈述只显示截断的一句；状态服务可用 EP_STATUS_PROJECTION_TEXT=off 关闭文字。">
    <Gate state={state}>{(data: Json) => {
      const cov = data.coverage as Record<string, Json>;
      const review = data.review as Json;
      return <div className="space-y-4" data-testid="preference-governance">
        <div className="grid gap-3 md:grid-cols-4 xl:grid-cols-6">
          <Stat label="现行偏好" value={data.units} hint={`通过线 ${review.pass_line ?? "—"}`} />
          {Object.entries(data.tiers as Record<string, number>).map(([key, value]) => <Stat key={key} label={TIER_NAMES[key] ?? key} value={value} />)}
          <Stat label="硬谓词" value={data.hard_predicate_count} />
          <Stat label="未评审候选" value={review.unreviewed_candidates ?? "—"} tone={review.unreviewed_candidates ? "warn" : undefined} hint="待语义评审的合并候选" />
        </div>
        <div className="grid gap-4 xl:grid-cols-3">
          <div><div className="mb-2 text-xs font-medium">作用域覆盖率</div>
            <BarList rows={[["领域", cov.domains], ["媒介", cov.media], ["项目", cov.projects], ["适用条件", cov.applies_when], ["例外", cov.exceptions]].map(([label, value]) => ({ label: label as string, value: Math.round(((value as Json).rate ?? 0) * 100) }))} suffix="%" color="#2563eb" /></div>
          <div><div className="mb-2 text-xs font-medium">偏好类型与证据强度</div>
            <BarList rows={[...Object.entries(data.kinds as Record<string, number>).map(([key, value]) => ({ label: KIND_NAMES[key] ?? key, value })), ...Object.entries(data.evidence_strength as Record<string, number>).map(([key, value]) => ({ label: `证据 ${key}`, value }))]} color="#8b5cf6" /></div>
          <div><div className="mb-2 text-xs font-medium">七维分布</div>
            <BarList rows={Object.entries(data.dimensions as Record<string, number>).map(([label, value]) => ({ label, value }))} color="#10b981" /></div>
        </div>
        <div>
          <div className="mb-2 text-xs font-medium">评审队列（通过 / 未评审 / 可复审）</div>
          <div className="grid gap-3 md:grid-cols-4">
            <Stat label="已通过并发布" value={review.published} />
            <Stat label="未评审候选" value={review.unreviewed_candidates ?? "—"} hint={review.candidates_at ? `截至 ${String(review.candidates_at).slice(5, 16).replace("T", " ")}` : undefined} />
            <Stat label="可复审队列" value={review.queue_available ? review.queue_total : "未生成"} hint={review.queue_available ? `其中可重试 ${review.retryable}` : "队列文件在首次评审批处理后生成"} />
            <div className="rounded-xl border bg-card p-4 text-xs"><div className="mb-1 text-muted-foreground">队列状态</div>
              {review.queue_available ? Object.entries(review.queue_status as Record<string, number>).map(([key, value]) => <div key={key}>{QUEUE_NAMES[key] ?? key}：{value}</div>) : <span className="text-muted-foreground">暂无</span>}</div>
          </div>
        </div>
        <div>
          <div className="mb-2 text-xs font-medium">硬谓词（用户明确定下的禁令与“忘掉某事”）</div>
          {(data.hard_predicates as Json[]).length ? <div className="max-h-72 overflow-auto"><table className="w-full text-xs" data-testid="hard-predicates"><thead><tr className="text-left text-muted-foreground"><th className="py-1">id</th><th>类型</th><th>层级</th><th>领域</th><th>陈述（截断）</th></tr></thead>
            <tbody>{(data.hard_predicates as Json[]).map((row, index) => <tr key={`${row.id}${index}`} className="border-t align-top"><td className="py-1 font-mono">{row.id}</td><td>{row.type}<div className="text-[10px] text-muted-foreground">{row.basis}</div></td><td>{TIER_NAMES[row.tier] ?? row.tier}</td><td>{(row.domains as string[]).join("、") || "—"}</td><td className="max-w-[22rem] text-muted-foreground">{row.statement ?? "（文字已关闭）"}</td></tr>)}</tbody></table></div> : <Empty>没有硬谓词</Empty>}
        </div>
      </div>;
    }}</Gate>
  </Section>;
}

// ---------------------------------------------------------------- 知识库页：治理

export function KbGovernancePanel() {
  const state = useEp7("kb-governance");
  return <div className="space-y-4" data-testid="kb-governance">
    <p className="text-sm text-muted-foreground">知识库治理的只读视图：漂移项（已退役的说法还被现行文档当现在时用）、待复核、零结果分流、合并账本与方法论质量五项。合并撤销只能通过 kb_ledger 工具完成，本页不提供写操作。</p>
    <Gate state={state}>{(data: Json) => <>
      <div className="grid gap-3 md:grid-cols-4">
        <Stat label="漂移项" value={data.drift?.count ?? "—"} tone={data.drift?.count ? "warn" : "ok"} hint={`已退役 ${data.drift?.retired ?? "—"} · 共 ${data.drift?.docs ?? "—"} 篇`} />
        <Stat label="待复核（级联）" value={data.pending_review?.count ?? "—"} hint={`依赖边 ${data.pending_review?.edges ?? "—"}`} />
        <Stat label="零结果分流" value={Object.values((data.zero_triage?.counts ?? {}) as Record<string, number>).reduce((a, b) => a + b, 0)} hint="缺别名 / 缺内容 / 软零结果" />
        <Stat label="合并账本" value={Object.values((data.merge_ledger?.counts ?? {}) as Record<string, number>).reduce((a, b) => a + b, 0)} hint={`已撤销 ${data.merge_ledger?.undone ?? 0} · 待落账 ${data.merge_ledger?.pending_routes ?? 0}`} />
      </div>
      <Section id="drift" title="漂移项" hint="已退役或被取代的说法仍被现行文档当作现在时提到。只给文档路径、行号与被提到的退役对象。">
        {data.drift?.items?.length ? <table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">文档</th><th>行</th><th>退役对象</th><th>类型</th><th>取代者</th></tr></thead>
          <tbody>{(data.drift.items as Json[]).map((row, index) => <tr key={`${row.path}${row.line_no}${index}`} className="border-t"><td className="py-1 break-all">{row.path}</td><td className="tabular-nums">{row.line_no}</td><td className="font-mono">{row.token}</td><td>{row.kind}</td><td className="break-all">{row.superseded_by ?? "—"}</td></tr>)}</tbody></table> : <Empty>没有漂移项</Empty>}
      </Section>
      <div className="grid gap-4 xl:grid-cols-2">
        <Section id="pending" title="待复核" hint="上游文档变更后，声明了依赖的下游文档被标到这里。">
          {data.pending_review?.items?.length ? <ul className="space-y-1 text-xs">{(data.pending_review.items as Json[]).map((row, index) => <li key={index} className="break-all border-t pt-1">{row.path ?? row.doc}<span className="ml-2 text-muted-foreground">{row.reason}</span></li>)}</ul> : <Empty>没有待复核文档</Empty>}
        </Section>
        <Section id="zero" title="零结果分流" hint="缺别名的补别名、缺内容的生成补写建议；“最相近的也离题”记为软零结果。">
          {["missing_alias", "missing_content", "soft_zero"].map((key) => <div key={key} className="mb-3">
            <div className="mb-1 text-xs font-medium">{key === "missing_alias" ? "缺别名" : key === "missing_content" ? "缺内容" : "软零结果"}（{data.zero_triage?.counts?.[key] ?? 0}）</div>
            {(data.zero_triage?.[key] as Json[] | undefined)?.length ? <ul className="space-y-1 text-xs">{(data.zero_triage[key] as Json[]).map((row, index) => <li key={index} className="border-t pt-1"><span className="text-muted-foreground">{String(row.at ?? "").slice(5, 16).replace("T", " ")} · {row.host} · {row.how}</span><div>{row.query ?? "（查询文字已关闭）"}</div>{row.target && <div className="break-all text-muted-foreground">建议别名落点：{row.target}</div>}</li>)}</ul> : <div className="text-xs text-muted-foreground">无</div>}
          </div>)}
        </Section>
      </div>
      <Section id="ledger" title="合并账本" hint={data.merge_ledger?.undo_note}>
        {data.merge_ledger?.items?.length ? <table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">账本 id</th><th>时间</th><th>路由</th><th>宿主</th><th>已撤销</th></tr></thead>
          <tbody>{(data.merge_ledger.items as Json[]).map((row) => <tr key={row.id} className="border-t"><td className="py-1 font-mono">{row.id}</td><td>{String(row.at ?? "").slice(5, 16).replace("T", " ")}</td><td><Badge>{row.route ?? row.branch ?? "—"}</Badge></td><td>{row.host}</td><td>{row.undone ? "是" : "否"}</td></tr>)}</tbody></table> : <Empty>账本里还没有四分支路由的记录（新建 / 并列 / 融合 / 取代都会在这里落账）</Empty>}
      </Section>
      {<Section id="method-quality" title="方法论质量五项（I11）" hint="有它没它的差值、跨项目复用率、不误伤邻近题、规则密度、可追溯。n 是样本量，样本小时只作趋势参考。">
        {data.method_quality ? <MethodQualityCards data={data.method_quality as Json} /> : <Empty>方法论质量暂无数据（取数失败或知识库未就绪）</Empty>}
      </Section>}
    </>}</Gate>
  </div>;
}
