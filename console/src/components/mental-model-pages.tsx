"use client";

import { freshnessRemark, type MentalModelFreshness } from "@/lib/mental-model-freshness";
import { useCallback, useEffect, useState } from "react";
import { ChevronLeft, ChevronRight, Loader2 } from "lucide-react";
import { CompactMarkdown } from "@/components/compact-markdown";
import { bankApi } from "@/lib/bank-url";
import { useBank } from "@/lib/bank-context";
import type { Json } from "@/lib/ep7";
import type { MentalModelPagesResponse } from "@evolving-profile/client";

/** 一页至多 10000 字：先看目录，再逐页读；整篇读取仍在“内容”页签。只读。 */
export function MentalModelPagesTab({ bankId, mentalModelId }: { bankId: string; mentalModelId: string }) {
  const [toc, setToc] = useState<MentalModelPagesResponse | null>(null);
  const [page, setPage] = useState<number | null>(null);
  const [pageData, setPageData] = useState<MentalModelPagesResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const read = useCallback(async (target: number | null) => {
    setLoading(true);
    setError(null);
    try {
      const response = await fetch(bankApi(bankId, `/mental-models/${encodeURIComponent(mentalModelId)}/pages${target ? `?page=${target}` : ""}`), { cache: "no-store" });
      const body = await response.json();
      if (!response.ok) throw new Error(body?.error ?? `HTTP ${response.status}`);
      if (target === null) setToc(body); else setPageData(body);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setLoading(false);
    }
  }, [bankId, mentalModelId]);

  useEffect(() => { setToc(null); setPage(null); setPageData(null); void read(null); }, [read]);
  useEffect(() => { if (page) void read(page); }, [page, read]);

  if (error && !toc) return <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800" data-testid="mm-pages-error">无法按页读取：{error}</div>;
  if (!toc) return <div className="flex items-center gap-2 py-8 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" /> 加载目录…</div>;

  const total = Number(toc.total_pages ?? 0);
  return <div className="space-y-4" data-testid="mm-pages">
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
      <span>共 {total} 页 · {Number(toc.total_chars ?? 0).toLocaleString()} 字</span>
      {toc.entries && <span>{toc.entries.sections} 节 · {toc.entries.entries} 条目 · 带来源 {toc.entries.with_sources} · 待复核 {toc.entries.needs_review}</span>}
    </div>
    <div>
      <div className="mb-1.5 text-xs font-semibold">目录</div>
      <div className="space-y-1" data-testid="mm-toc">{(toc.toc as Json[]).map((entry) => <button key={entry.page} type="button" onClick={() => setPage(entry.page)}
        className={`flex w-full items-start gap-3 rounded-md border px-3 py-1.5 text-left text-xs hover:bg-accent ${page === entry.page ? "border-primary bg-accent" : ""}`}>
        <span className="w-10 shrink-0 font-mono">p.{entry.page}</span>
        <span className="flex-1">{(entry.sections as Json[]).map((section) => section.heading || "（开头）").join("；")}{entry.continued ? "（接上页）" : ""}</span>
        <span className="shrink-0 tabular-nums text-muted-foreground">{Number(entry.chars).toLocaleString()} 字</span></button>)}</div>
    </div>
    {page === null ? <div className="rounded-lg border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">点目录里的一页开始读</div> : <div className="space-y-3">
      <div className="flex items-center justify-between">
        <button type="button" disabled={page <= 1 || loading} onClick={() => setPage(page - 1)} className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs disabled:opacity-40"><ChevronLeft className="h-3 w-3" />上一页</button>
        <span className="text-xs text-muted-foreground">第 {page} / {total} 页 {loading && <Loader2 className="inline h-3 w-3 animate-spin" />}</span>
        <button type="button" disabled={page >= total || loading} onClick={() => setPage(page + 1)} className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs disabled:opacity-40">下一页<ChevronRight className="h-3 w-3" /></button>
      </div>
      {error && <div className="text-xs text-red-600">{error}</div>}
      {pageData?.page === page && <>
        <div className="rounded-lg border bg-muted/30"><CompactMarkdown className="p-4">{pageData.markdown ?? ""}</CompactMarkdown></div>
        {(pageData.page_entries as Json[]).length > 0 && <div>
          <div className="mb-1.5 text-xs font-semibold">本页条目（{(pageData.page_entries as Json[]).length}）</div>
          <div className="overflow-x-auto"><table className="w-full text-xs"><thead><tr className="text-left text-muted-foreground"><th className="py-1">条目</th><th>所在节</th><th>来源</th><th>确认时间</th><th>复核</th></tr></thead>
            <tbody>{(pageData.page_entries as Json[]).map((entry, index) => <tr key={`${entry.id}-${index}`} className="border-t align-top">
              <td className="py-1 font-mono">{entry.id}</td><td className="font-mono">{entry.section_id}</td>
              <td className="max-w-[16rem] break-all font-mono text-[10px]">{Array.isArray(entry.sources) && entry.sources.length ? entry.sources.map((source: Json) => typeof source === "string" ? source : source?.id ?? JSON.stringify(source)).join("、") : <span className="text-muted-foreground">无来源</span>}</td>
              <td className="tabular-nums">{entry.confirmed_at ? String(entry.confirmed_at).slice(0, 16).replace("T", " ") : "—"}</td>
              <td>{entry.review ? <span className="rounded bg-amber-100 px-1.5 py-0.5 text-amber-800">{typeof entry.review === "string" ? entry.review : "待复核"}</span> : "—"}</td></tr>)}</tbody></table></div>
        </div>}
      </>}
    </div>}
  </div>;
}

type MentalModelItem = { id: string; name: string; last_refreshed_at?: string | null; is_stale?: boolean | null; freshness?: MentalModelFreshness | null; tags?: string[] };

/** 记忆页的“心智模型”子标签：左边选一篇，右边按页读。整篇很长（有的超过十万字），所以只给分页读法。 */
export function MentalModelReader() {
  const { currentBank } = useBank();
  const [items, setItems] = useState<MentalModelItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);

  useEffect(() => {
    if (!currentBank) return;
    let alive = true;
    fetch(bankApi(currentBank, "/mental-models?detail=metadata"), { cache: "no-store" })
      .then(async (response) => { const body = await response.json(); if (!response.ok) throw new Error(body?.error ?? `HTTP ${response.status}`); return body; })
      .then((body) => { if (alive) { setItems(body.items ?? []); setError(null); } })
      .catch((reason) => { if (alive) setError(reason instanceof Error ? reason.message : String(reason)); });
    return () => { alive = false; };
  }, [currentBank]);

  if (!currentBank) return null;
  return <div className="space-y-4" data-testid="mm-reader">
    <p className="text-sm text-muted-foreground">心智模型是长期维护的活文档，一页至多 10000 字：先看目录，再逐页读，每页附条目的来源与确认时间。本页只读，不提供刷新、编辑或清空。</p>
    {error && <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">暂无数据：{error}</div>}
    {!items && !error && <div className="flex items-center gap-2 py-6 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" /> 加载中…</div>}
    {items && (items.length === 0 ? <div className="rounded-lg border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">这个库还没有心智模型</div>
      : <div className="grid gap-4 lg:grid-cols-[18rem_1fr]">
        <div className="max-h-[70vh] space-y-1 overflow-y-auto" data-testid="mm-list">{items.map((item) => <button key={item.id} type="button" onClick={() => setSelected(item.id)}
          className={`block w-full rounded-md border px-3 py-2 text-left text-xs hover:bg-accent ${selected === item.id ? "border-primary bg-accent" : ""}`}>
          <div className="font-medium">{item.name}</div>
          <div className="mt-0.5 font-mono text-[10px] text-muted-foreground">{item.id}</div>
          <div className="mt-0.5 text-[10px] text-muted-foreground">{item.last_refreshed_at ? `刷新于 ${String(item.last_refreshed_at).slice(0, 16).replace("T", " ")}` : "尚未刷新"}{freshnessRemark(item) && ` · ${freshnessRemark(item)}`}</div>
        </button>)}</div>
        <div>{selected ? <MentalModelPagesTab key={selected} bankId={currentBank} mentalModelId={selected} /> : <div className="rounded-lg border border-dashed px-4 py-10 text-center text-sm text-muted-foreground">从左边选一篇心智模型</div>}</div>
      </div>)}
  </div>;
}
