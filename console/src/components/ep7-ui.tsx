"use client";

import type { ReactNode } from "react";
import { AlertTriangle, Info, RefreshCw } from "lucide-react";
import type { Ep7State } from "@/lib/use-ep7";
import { cn } from "@/lib/utils";
import { formatCount, useTx } from "@/lib/ui-text";

// EP 7.0 页面与其他页面共用的小件：页头、分区卡、数字卡、标签、空/加载/出错/截断提示。
// 外观与 components/ui/card 一致（细描边 + 轻阴影），明暗两套配色都走语义色，页面全部只读。

/** 与 ui/card 同一套表面：细描边、轻阴影，暗色下加深阴影。 */
export const SURFACE_CLASS = "rounded-xl bg-card text-card-foreground ring-1 ring-border/60 shadow-[0_1px_2px_rgba(0,0,0,0.04),0_2px_8px_-2px_rgba(0,0,0,0.06)] dark:ring-border/40 dark:shadow-[0_1px_2px_rgba(0,0,0,0.4),0_4px_16px_-4px_rgba(0,0,0,0.5)]";

export type Tone = "ok" | "warn" | "bad" | "info";

/** 语义色：标签底色与文字，明暗两套。 */
export const TONE_BADGE: Record<Tone | "neutral", string> = {
  ok: "border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300",
  warn: "border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300",
  bad: "border-red-200 bg-red-50 text-red-700 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-300",
  info: "border-sky-200 bg-sky-50 text-sky-700 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-300",
  neutral: "border-border bg-muted text-muted-foreground",
};

/** 语义色：数值文字。 */
export const TONE_TEXT: Record<Tone, string> = {
  ok: "text-emerald-600 dark:text-emerald-400",
  warn: "text-amber-600 dark:text-amber-400",
  bad: "text-red-600 dark:text-red-400",
  info: "text-sky-600 dark:text-sky-400",
};

/** 语义色：整块提示框。 */
export const TONE_CALLOUT: Record<Tone, string> = {
  ok: "border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-200",
  warn: "border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-200",
  bad: "border-red-200 bg-red-50 text-red-800 dark:border-red-500/30 dark:bg-red-500/10 dark:text-red-200",
  info: "border-sky-200 bg-sky-50 text-sky-800 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-200",
};

/** 表格统一密度：表头小字灰色、行间细线、单元格右侧留白。 */
export const TABLE_CLASS = "w-full text-sm [&_th]:pb-1.5 [&_th]:pr-3 [&_th]:text-left [&_th]:align-bottom [&_th]:text-xs [&_th]:font-medium [&_th]:whitespace-nowrap [&_th]:text-muted-foreground [&_td]:pr-3 [&_tbody>tr]:border-t [&_tbody>tr]:border-border/70";

/** 筛选用的胶囊按钮（开关页、机制表、工具用量口径切换共用）。 */
export function FilterChip({ active, onClick, children, testId }: { active: boolean; onClick: () => void; children: ReactNode; testId?: string }) {
  return <button type="button" role="tab" aria-selected={active} data-testid={testId} onClick={onClick}
    className={cn("rounded-full border px-3 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
      active ? "border-primary bg-primary text-primary-foreground" : "border-border bg-card text-muted-foreground hover:bg-accent hover:text-foreground")}>
    {children}
  </button>;
}

export function Section({ title, hint, actions, children, id, guide }: { title: ReactNode; hint?: ReactNode; actions?: ReactNode; children: ReactNode; id?: string; guide?: string }) {
  return <section id={id} data-guide={guide} className={cn("scroll-mt-4 p-4 sm:p-5", SURFACE_CLASS)} data-testid={id ? `ep7-section-${id}` : undefined}>
    <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0"><h2 className="text-base font-semibold">{title}</h2>{hint && <p className="mt-1 max-w-4xl text-xs leading-relaxed text-muted-foreground">{hint}</p>}</div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
    {children}
  </section>;
}

export function Stat({ label, value, hint, tone }: { label: string; value: ReactNode; hint?: ReactNode; tone?: Tone }) {
  const shown = typeof value === "number" ? formatCount(value) : value;
  return <div className={cn("min-w-0 p-4", SURFACE_CLASS)} data-testid="ep7-stat">
    <div className="truncate text-xs font-medium text-muted-foreground" title={label}>{label}</div>
    <div className={cn("mt-1.5 break-words text-2xl font-semibold tabular-nums tracking-tight", tone && TONE_TEXT[tone])}>{shown}</div>
    {hint && <div className="mt-1 text-xs leading-snug text-muted-foreground">{hint}</div>}
  </div>;
}

export function Badge({ children, tone }: { children: ReactNode; tone?: Tone }) {
  return <span className={cn("inline-flex items-center whitespace-nowrap rounded-md border px-1.5 py-0.5 text-[11px] font-medium", TONE_BADGE[tone ?? "neutral"])}>{children}</span>;
}

/** 空状态：说明为什么是空的。 */
export function Empty({ children }: { children: ReactNode }) {
  return <div className="rounded-lg border border-dashed border-border px-4 py-6 text-center text-sm text-muted-foreground" data-testid="ep7-empty">{children}</div>;
}

/** 加载骨架：一行状态加几条灰条，和实际内容占位相近，避免页面跳动。 */
export function Loading({ rows = 3 }: { rows?: number }) {
  const tx = useTx();
  return <div className="space-y-2 py-2" role="status" aria-live="polite" data-testid="ep7-loading">
    <div className="flex items-center gap-2 text-xs text-muted-foreground"><RefreshCw className="h-3.5 w-3.5 animate-spin" />{tx("加载中…", "Loading…")}</div>
    {Array.from({ length: rows }, (_, index) => <div key={index} className="h-3 animate-pulse rounded bg-muted" style={{ width: `${92 - index * 14}%` }} />)}
  </div>;
}

/** 数据源不可读或请求失败：讲清楚原因，可选重试。 */
export function Unavailable({ reason, onRetry, title }: { reason?: string | null; onRetry?: () => void; title?: string }) {
  const tx = useTx();
  return <div className={cn("flex items-start gap-2 rounded-lg border p-3 text-sm", TONE_CALLOUT.warn)} role="alert" data-testid="ep7-unavailable">
    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
    <div className="min-w-0 flex-1"><div className="font-medium">{title ?? tx("暂无数据", "No data")}</div><div className="break-words text-xs opacity-90">{reason || tx("数据源不可读", "The data source could not be read")}</div></div>
    {onRetry && <button type="button" onClick={onRetry} className="shrink-0 rounded-md border border-current/30 px-2 py-1 text-xs font-medium hover:bg-black/5 dark:hover:bg-white/10">{tx("重试", "Retry")}</button>}
  </div>;
}

/** 接口带 truncated 时的提示：页面只显示了一部分。 */
export function TruncatedNotice({ shown, total }: { shown?: number | null; total?: number | null }) {
  const tx = useTx();
  const counts = shown != null && total != null && total > shown ? tx(`（显示 ${formatCount(shown)} / 共 ${formatCount(total)}）`, ` (showing ${formatCount(shown)} of ${formatCount(total)})`) : "";
  return <div className={cn("flex items-start gap-2 rounded-lg border px-3 py-2 text-xs", TONE_CALLOUT.info)} role="note" data-testid="ep7-truncated">
    <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
    <span>{tx("数据超过单次返回的体积上限，仅显示部分", "The response exceeded its size limit; only part of the data is shown")}{counts}{tx("。完整数据请到状态服务或命令行查看。", ". Use the status service or CLI for the full data.")}</span>
  </div>;
}

/** 统一处理加载、请求失败、available:false 与 truncated；有数据才渲染 children。 */
export function Gate<T extends { available?: boolean; reason?: string; truncated?: boolean }>({ state, children, hideTruncated }: { state: Ep7State<T>; children: (data: T) => ReactNode; hideTruncated?: boolean }) {
  const tx = useTx();
  if (state.loading && !state.data) return <Loading />;
  if (state.error && !state.data) return <Unavailable title={tx("请求失败", "Request failed")} reason={state.error} onRetry={() => void state.reload()} />;
  if (!state.data) return <Loading />;
  if (state.data.available === false) return <Unavailable reason={state.data.reason} onRetry={() => void state.reload()} />;
  return <>{state.data.truncated && !hideTruncated && <div className="mb-3"><TruncatedNotice /></div>}{children(state.data)}</>;
}

/** 页头：与“用户记忆”“智能体记忆”等页同一层级（大标题 + 说明），英文眉题作小号灰字。 */
export function PageHeader({ kicker, title, intro, onReload, loading }: { kicker?: string; title: string; intro: ReactNode; onReload?: () => void; loading?: boolean }) {
  const tx = useTx();
  return <header className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between" data-testid="page-header">
    <div className="min-w-0">
      {kicker && <div className="mb-1 text-[11px] font-semibold uppercase tracking-[0.16em] text-muted-foreground">{kicker}</div>}
      <h1 className="text-2xl font-bold tracking-tight text-foreground sm:text-3xl">{title}</h1>
      <p className="mt-2 max-w-4xl text-sm leading-relaxed text-muted-foreground">{intro}</p>
    </div>
    {onReload && <button type="button" onClick={onReload} disabled={loading}
      className="inline-flex shrink-0 items-center gap-2 self-start rounded-lg border border-border bg-card px-3 py-2 text-xs font-medium shadow-xs transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60">
      <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} /> {tx("刷新", "Refresh")}
    </button>}
  </header>;
}

export function BarRow({ label, value, max, suffix, color = "var(--chart-1)" }: { label: string; value: number; max: number; suffix?: string; color?: string }) {
  const width = max > 0 ? Math.max(2, Math.round((value / max) * 100)) : 0;
  return <div className="flex items-center gap-3 text-xs">
    <div className="w-32 shrink-0 truncate text-muted-foreground" title={label}>{label}</div>
    <div className="h-2 flex-1 overflow-hidden rounded-full bg-muted"><div className="h-full rounded-full" style={{ width: `${width}%`, background: color }} /></div>
    <div className="w-20 shrink-0 text-right tabular-nums">{formatCount(value)}{suffix}</div>
  </div>;
}

export function BarList({ rows, color, suffix }: { rows: Array<{ label: string; value: number }>; color?: string; suffix?: string }) {
  const tx = useTx();
  const max = Math.max(0, ...rows.map((row) => row.value));
  if (!rows.length) return <Empty>{tx("没有数据", "No data")}</Empty>;
  return <div className="space-y-1.5">{rows.map((row) => <BarRow key={row.label} label={row.label} value={row.value} max={max} color={color} suffix={suffix} />)}</div>;
}

/** 只读说明（页头里接在介绍文字后面）。 */
export function ReadOnlyNote() {
  const tx = useTx();
  return <>{tx("本页只读：不提供任何会修改数据的按钮。", " This page is read-only: it has no buttons that change data.")}</>;
}
