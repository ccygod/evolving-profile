"use client";

import type { ReactNode } from "react";
import { AlertTriangle, RefreshCw } from "lucide-react";
import type { Ep7State } from "@/lib/use-ep7";

// EP 7.0 页面共用的小件：外观沿用知识库页（Section / Stat / Badge），页面全部只读。
export function Section({ title, hint, actions, children, id }: { title: ReactNode; hint?: ReactNode; actions?: ReactNode; children: ReactNode; id?: string }) {
  return <section id={id} className="scroll-mt-4 rounded-xl border bg-card p-4" data-testid={id ? `ep7-section-${id}` : undefined}>
    <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
      <div><h2 className="text-sm font-semibold">{title}</h2>{hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}</div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
    {children}
  </section>;
}

export function Stat({ label, value, hint, tone }: { label: string; value: ReactNode; hint?: ReactNode; tone?: "ok" | "warn" | "bad" }) {
  const color = tone === "bad" ? "text-red-600" : tone === "warn" ? "text-amber-600" : "";
  return <div className="rounded-xl border bg-card p-4">
    <div className="text-xs text-muted-foreground">{label}</div>
    <div className={`mt-2 text-2xl font-semibold ${color}`}>{value}</div>
    {hint && <div className="mt-1 text-xs text-muted-foreground">{hint}</div>}
  </div>;
}

export function Badge({ children, tone }: { children: ReactNode; tone?: "ok" | "warn" | "bad" | "info" }) {
  const cls = tone === "ok" ? "bg-emerald-50 text-emerald-700 border-emerald-200" : tone === "warn" ? "bg-amber-50 text-amber-700 border-amber-200"
    : tone === "bad" ? "bg-red-50 text-red-700 border-red-200" : tone === "info" ? "bg-blue-50 text-blue-700 border-blue-200" : "bg-muted text-muted-foreground";
  return <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[11px] font-medium ${cls}`}>{children}</span>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="rounded-lg border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">{children}</div>;
}

export function Loading() {
  return <div className="flex items-center gap-2 py-6 text-sm text-muted-foreground"><RefreshCw className="h-4 w-4 animate-spin" /> 加载中…</div>;
}

export function Unavailable({ reason }: { reason?: string | null }) {
  return <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800" data-testid="ep7-unavailable">
    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
    <div><div className="font-medium">暂无数据</div><div className="text-xs">{reason || "数据源不可读"}</div></div>
  </div>;
}

/** 统一处理加载、请求失败与 available:false；有数据才渲染 children。 */
export function Gate<T extends { available?: boolean; reason?: string }>({ state, children }: { state: Ep7State<T>; children: (data: T) => ReactNode }) {
  if (state.loading && !state.data) return <Loading />;
  if (state.error && !state.data) return <Unavailable reason={`请求失败：${state.error}`} />;
  if (!state.data) return <Loading />;
  if (state.data.available === false) return <Unavailable reason={state.data.reason} />;
  return <>{children(state.data)}</>;
}

export function PageHeader({ kicker, title, intro, onReload }: { kicker: string; title: string; intro: ReactNode; onReload?: () => void }) {
  return <header className="flex flex-col gap-3 rounded-2xl border bg-card p-6 shadow-sm md:flex-row md:items-start md:justify-between">
    <div>
      <div className="mb-2 text-xs font-bold uppercase tracking-[0.18em] text-primary">{kicker}</div>
      <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
      <p className="mt-2 max-w-3xl text-sm text-muted-foreground">{intro}</p>
    </div>
    {onReload && <button type="button" onClick={onReload} className="inline-flex items-center gap-2 self-start rounded-lg border px-3 py-2 text-xs font-medium hover:bg-accent"><RefreshCw className="h-3.5 w-3.5" /> 刷新</button>}
  </header>;
}

export function BarRow({ label, value, max, suffix, color = "#2563eb" }: { label: string; value: number; max: number; suffix?: string; color?: string }) {
  const width = max > 0 ? Math.max(2, Math.round((value / max) * 100)) : 0;
  return <div className="flex items-center gap-3 text-xs">
    <div className="w-32 shrink-0 truncate text-muted-foreground" title={label}>{label}</div>
    <div className="h-2 flex-1 overflow-hidden rounded-full bg-muted"><div className="h-full rounded-full" style={{ width: `${width}%`, background: color }} /></div>
    <div className="w-20 shrink-0 text-right tabular-nums">{value.toLocaleString()}{suffix}</div>
  </div>;
}

export function BarList({ rows, color, suffix }: { rows: Array<{ label: string; value: number }>; color?: string; suffix?: string }) {
  const max = Math.max(0, ...rows.map((row) => row.value));
  if (!rows.length) return <Empty>没有数据</Empty>;
  return <div className="space-y-1.5">{rows.map((row) => <BarRow key={row.label} label={row.label} value={row.value} max={max} color={color} suffix={suffix} />)}</div>;
}

export const readOnlyNote = "本页只读：不提供任何会修改数据的按钮。";
