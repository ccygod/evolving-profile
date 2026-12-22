"use client";

import { epLocaleString } from "@/lib/time-zone";
import { useEffect, useState } from "react";
import { BookOpen, ExternalLink } from "lucide-react";
import { inlineUiText } from "@/lib/inline-i18n";

// 链路页「D · 知识平面」节点详情：本轮 Prompt 的 kb_* 调用 + 当前挂载的知识库路径。
// 数据来自知识平面自己的审计日志（每次 kb 调用都记录），按 check_id 精确归属；
// 没带 check_id 的同时间窗调用单独列出，只作线索。

type Mount = { id: string; name: string; path: string; role: string; enabled: boolean; available: boolean; docs: number; vectors: number; chunks: number };
type Row = { at?: string; kind?: string; action?: string; host?: string; query?: string | null; returned?: number; latency_ms?: number; path?: string; mount?: string; kb_id?: string | null; section?: string | null; docs?: Array<{ doc: string; rank: number }> };
type Activity = { bound: Row[]; window: Row[]; mounts: Mount[]; until?: string | null; boundary: string };

function useActivity(checkId: string | null, at: string | undefined, until: string | undefined) {
  const [data, setData] = useState<Activity | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const abort = new AbortController();
    const args = JSON.stringify({ check_id: checkId || undefined, at, until, minutes: 30 });
    setData(null); setError(null);
    fetch(`/api/evolving-profile/knowledge?action=prompt_activity&args=${encodeURIComponent(args)}`, { cache: "no-store", signal: abort.signal })
      .then((r) => r.json()).then((d) => { if (d?.ok === false) setError(d.error || "error"); else setData(d); })
      .catch((e) => { if (!abort.signal.aborted) setError(String(e)); });
    return () => abort.abort();
  }, [checkId, at, until]);
  return { data, error };
}

const shortPath = (p: string) => p.replace(/^\/Users\/[^/]+/, "~");

function rowSummary(r: Row) {
  if (r.action === "kb_search") return `${r.query ?? inlineUiText("（查询原文未记录）")} → ${r.returned ?? 0} 条${r.latency_ms != null ? ` · ${r.latency_ms} ms` : ""}`;
  if (r.action === "kb_read") return `${r.mount ? `${r.mount}:` : ""}${r.path ?? ""}${r.section ? ` § ${r.section}` : ""}`;
  return r.action ?? "";
}

export function KnowledgeLaneDetail({ checkId, at, until, bankHref }: { checkId: string | null; at?: string; until?: string; bankHref?: string }) {
  const { data, error } = useActivity(checkId, at, until);
  if (error) return <p className="text-sm text-red-600">{inlineUiText("知识平面不可用：")}{error}</p>;
  if (!data) return <p className="text-sm text-muted-foreground">{inlineUiText("加载中…")}</p>;
  const Table = ({ rows, bound }: { rows: Row[]; bound: boolean }) => rows.length ? (
    <ul className="space-y-2">{rows.map((r, i) => (
      <li key={`${r.at}-${i}`} className={`rounded-lg border p-2.5 text-xs ${bound ? "" : "border-dashed"}`}>
        <div className="flex flex-wrap gap-x-2 text-muted-foreground"><span className="font-medium text-foreground">{r.action}</span><span>{r.host}</span><span>{r.at ? epLocaleString(r.at) : ""}</span></div>
        <div className="mt-1 break-words">{rowSummary(r)}</div>
        {!!r.docs?.length && <div className="mt-1 text-muted-foreground">{r.docs.map((d) => `#${d.rank} ${d.doc}`).join(" · ")}</div>}
      </li>))}</ul>
  ) : null;
  return (
    <div className="space-y-4 text-sm">
      <section>
        <h4 className="mb-2 text-xs font-semibold uppercase tracking-[0.12em] text-muted-foreground">{inlineUiText("本轮调用（同一 check_id）")}</h4>
        {data.bound.length ? <Table rows={data.bound} bound /> : <p className="text-muted-foreground">{checkId ? inlineUiText("这条 Prompt 没有带 check_id 的 kb_* 调用。") : inlineUiText("这条 Prompt 没有 check_id，无法精确归属。")}</p>}
      </section>
      <section>
        <h4 className="mb-2 text-xs font-semibold uppercase tracking-[0.12em] text-muted-foreground">{inlineUiText("本轮时间窗内未带 check_id 的调用")}</h4>
        {data.window.length ? <Table rows={data.window} bound={false} /> : <p className="text-muted-foreground">{inlineUiText("无")}</p>}
        <p className="mt-2 text-xs text-muted-foreground">{data.boundary}</p>
      </section>
      <section>
        <h4 className="mb-2 text-xs font-semibold uppercase tracking-[0.12em] text-muted-foreground">{inlineUiText("当前挂载的知识库")}</h4>
        <div className="overflow-x-auto"><table className="w-full min-w-[520px] text-xs">
          <thead><tr className="text-left text-muted-foreground"><th className="py-1">{inlineUiText("名称")}</th><th>{inlineUiText("角色")}</th><th>{inlineUiText("路径")}</th><th>{inlineUiText("文档")}</th><th>{inlineUiText("向量")}</th><th>{inlineUiText("状态")}</th></tr></thead>
          <tbody>{data.mounts.map((m) => (
            <tr key={m.id} className="border-t"><td className="py-1.5 font-medium">{m.name}</td><td>{m.role === "primary" ? inlineUiText("主库") : inlineUiText("只读参考")}</td>
              <td className="break-all font-mono">{shortPath(m.path)}</td><td>{m.docs}</td><td>{m.chunks ? `${Math.round((100 * m.vectors) / m.chunks)}%` : "—"}</td>
              <td>{!m.enabled ? inlineUiText("已停用") : m.available ? inlineUiText("可用") : inlineUiText("路径不可用")}</td></tr>))}</tbody>
        </table></div>
      </section>
      {bankHref && (
        <div className="flex flex-wrap gap-2">
          <a className="inline-flex items-center gap-1 rounded-lg border px-3 py-1.5 text-xs hover:bg-accent" href={`${bankHref}?view=knowledge&kbTab=logs`}><BookOpen className="h-3.5 w-3.5" />{inlineUiText("知识库日志")}</a>
          <a className="inline-flex items-center gap-1 rounded-lg border px-3 py-1.5 text-xs hover:bg-accent" href={`${bankHref}?view=knowledge&kbTab=settings`}><ExternalLink className="h-3.5 w-3.5" />{inlineUiText("挂载设置")}</a>
        </div>
      )}
    </div>
  );
}
