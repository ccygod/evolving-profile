"use client";

import { useKbPending, notifyKbPendingChanged, KB_PENDING_INTERVAL_MS } from "@/lib/use-kb-pending";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import { epLocaleString, epLocaleTimeString } from "@/lib/time-zone";
import remarkGfm from "remark-gfm";
import { toast } from "sonner";
import {
  Activity, AlertTriangle, BookOpen, CheckCircle2, Clock, Flame, Database, FileText, FolderOpen, GitBranch, HeartPulse,
  Inbox, Link2, ListChecks, Map as MapIcon, Network, RefreshCw, Repeat, Search, Settings, ShieldCheck, Trash2, XCircle,
} from "lucide-react";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { ActionButton } from "@/components/ui/action-button";
import { KnowledgeGraph } from "@/components/knowledge-graph";
import { KbGovernancePanel } from "@/components/ep7-governance-panels";
import { KnowledgeStructure } from "@/components/knowledge-structure";

// ---------------------------------------------------------------- data access

type Json = any;
const API = "/api/evolving-profile/knowledge";

async function kpGet(action: string, args: Record<string, unknown> = {}): Promise<Json> {
  const response = await fetch(`${API}?action=${action}&args=${encodeURIComponent(JSON.stringify(args))}`, { cache: "no-store" });
  const value = await response.json();
  if (!response.ok || value?.ok === false) throw new Error(value?.error || `HTTP ${response.status}`);
  return value;
}

async function kpPost(action: string, args: Record<string, unknown> = {}): Promise<Json> {
  const response = await fetch(API, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ action, args }) });
  const value = await response.json();
  if (!response.ok || value?.ok === false) {
    const detail = value?.errors ? value.errors.join("；") : value?.log ? `${value.error}\n${value.log}` : value?.error;
    throw new Error(detail || `HTTP ${response.status}`);
  }
  return value;
}

function useKp<T = Json>(action: string, args: Record<string, unknown> = {}, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const key = JSON.stringify(args);
  const reload = useCallback(async () => {
    setLoading(true);
    try { setData(await kpGet(action, JSON.parse(key))); setError(null); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setLoading(false); }
  }, [action, key]);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { void reload(); }, [reload, ...deps]);
  return { data, error, loading, reload, setData };
}

// ---------------------------------------------------------------- small UI kit (matches quality engine styling)

const fmtTime = (v?: string | number | null) => {
  if (v === null || v === undefined || v === "") return "—";
  const d = typeof v === "number" ? new Date(v * 1000) : new Date(v);
  return Number.isNaN(d.getTime()) ? String(v) : epLocaleString(d, "zh-CN", { hour12: false });
};

function Section({ title, hint, actions, children, testId, guide }: { title: ReactNode; hint?: ReactNode; actions?: ReactNode; children: ReactNode; testId?: string; guide?: string }) {
  return <section className="scroll-mt-4 rounded-xl border bg-card p-4" data-testid={testId} data-guide={guide} id={testId}>
    <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
      <div><h2 className="text-sm font-semibold">{title}</h2>{hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}</div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
    {children}
  </section>;
}

function Stat({ label, value, hint, tone, onClick, action }: { label: string; value: ReactNode; hint?: ReactNode; tone?: "ok" | "warn" | "bad"; onClick?: () => void; action?: string }) {
  const color = tone === "bad" ? "text-red-600" : tone === "warn" ? "text-amber-600" : "";
  const body = <>
    <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground"><span>{label}</span>{onClick && <span className="text-primary opacity-60 group-hover:opacity-100">{action || "查看"} →</span>}</div>
    <div className={`mt-2 text-2xl font-semibold ${color}`}>{value}</div>
    {hint && <div className="mt-1 text-xs text-muted-foreground">{hint}</div>}
  </>;
  return onClick ? <button type="button" onClick={onClick} className="group rounded-xl border bg-card p-4 text-left transition hover:border-primary/50 hover:bg-accent/40 hover:shadow-sm">{body}</button>
    : <div className="rounded-xl border bg-card p-4">{body}</div>;
}

function Light({ light }: { light: string }) {
  const cls = light === "green" ? "bg-emerald-500" : light === "orange" ? "bg-amber-500" : light === "red" ? "bg-red-500" : "bg-slate-400";
  return <span className={`inline-block h-2.5 w-2.5 shrink-0 rounded-full ${cls}`} />;
}

function Check({ ok }: { ok: boolean | null | undefined }) {
  if (ok === null || ok === undefined) return <span className="text-xs text-muted-foreground">—</span>;
  return ok ? <CheckCircle2 className="h-4 w-4 text-emerald-600" /> : <XCircle className="h-4 w-4 text-red-600" />;
}

function Badge({ children, tone }: { children: ReactNode; tone?: "ok" | "warn" | "bad" | "info" }) {
  const cls = tone === "ok" ? "bg-emerald-50 text-emerald-700 border-emerald-200" : tone === "warn" ? "bg-amber-50 text-amber-700 border-amber-200"
    : tone === "bad" ? "bg-red-50 text-red-700 border-red-200" : tone === "info" ? "bg-blue-50 text-blue-700 border-blue-200" : "bg-muted text-muted-foreground";
  return <span className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[11px] font-medium ${cls}`}>{children}</span>;
}

function Empty({ children }: { children: ReactNode }) {
  return <div className="rounded-lg border border-dashed px-4 py-8 text-center text-sm text-muted-foreground">{children}</div>;
}

function ErrorBox({ error, retry }: { error: string; retry?: () => void }) {
  return <div className="flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
    <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
    <div className="min-w-0 flex-1 whitespace-pre-wrap break-words">{error}</div>
    {retry && <button type="button" className="rounded border border-red-300 px-2 py-0.5 text-xs" onClick={retry}>重试</button>}
  </div>;
}

function Loading() {
  return <div className="flex items-center gap-2 py-8 text-sm text-muted-foreground"><RefreshCw className="h-4 w-4 animate-spin" /> 加载中…</div>;
}

const inputCls = "w-full rounded-lg border bg-background px-3 py-2 text-sm outline-none focus:ring-2 focus:ring-primary/30";
const btnCls = "rounded-lg border px-3 py-2 text-xs font-medium hover:bg-accent disabled:opacity-50";

function Modal({ title, onClose, children, wide }: { title: ReactNode; onClose: () => void; children: ReactNode; wide?: boolean }) {
  return <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4" onClick={onClose}>
    <div className={`max-h-[85vh] w-full ${wide ? "max-w-5xl" : "max-w-xl"} overflow-y-auto rounded-2xl border bg-card p-6 shadow-2xl`} onClick={(e) => e.stopPropagation()}>
      <div className="mb-4 flex items-start justify-between gap-4"><h3 className="text-base font-semibold">{title}</h3>
        <button type="button" onClick={onClose} className="rounded-md px-2 text-muted-foreground hover:bg-accent">✕</button></div>
      {children}
    </div>
  </div>;
}

// ---------------------------------------------------------------- navigation: every path, kb_id and commit on the page is clickable

export type BrowseSeed = { mount?: string; path?: string; type?: string; status?: string; q?: string; nonce?: number };
type LogsSeed = { kind?: string; host?: string; q?: string; nonce?: number };
type DocRef = { mount: string; path: string };
type KbNav = {
  peek: (mount: string, path: string) => void;          // slide-out preview, keeps the current tab
  read: (mount: string, path: string) => void;          // full reader in 浏览与阅读
  commit: (mount: string, commit: string) => void;      // commit detail dialog
  goTab: (t: KbTab) => void;
  goSearch: (q: string) => void;
  browse: (seed: BrowseSeed) => void;
  logs: (seed: LogsSeed) => void;
  locate: (mount: string, path: string) => void;        // knowledge graph centred on one document
  index: { nodes: Map<string, Json>; byStem: Map<string, string>; byKb: Map<string, string>; mounts: Json[]; data: Json | null };
};
const KbNavCtx = createContext<KbNav | null>(null);
const useNav = () => { const nav = useContext(KbNavCtx); if (!nav) throw new Error("KbNav missing"); return nav; };

function buildIndex(graph: Json | null): KbNav["index"] {
  const nodes = new Map<string, Json>(); const byStem = new Map<string, string>(); const byKb = new Map<string, string>();
  for (const n of graph?.nodes || []) {
    nodes.set(n.id, n);
    const stem = String(n.path).split("/").pop()!.replace(/\.md$/, "");
    if (!byStem.has(`${n.mount}:${stem}`)) byStem.set(`${n.mount}:${stem}`, n.id);
    if (!byStem.has(stem)) byStem.set(stem, n.id);
    if (n.kb_id && !byKb.has(n.kb_id)) byKb.set(n.kb_id, n.id);
  }
  return { nodes, byStem, byKb, mounts: graph?.mounts || [], data: graph };
}
const primaryMountOf = (nav: KbNav) => (nav.index.mounts.find((m: Json) => m.role === "primary") || nav.index.mounts[0])?.id || ""; // 没有任何挂载库时返回空串，调用方自己处理
const splitId = (id: string): DocRef => { const i = id.indexOf(":"); return { mount: id.slice(0, i), path: id.slice(i + 1) }; };

/** A document reference that opens the preview drawer. `id` may be "mount:path"; otherwise give mount + path. */
function DocLink({ mount, path, title, className, mono }: { mount: string; path: string; title?: ReactNode; className?: string; mono?: boolean }) {
  const nav = useNav();
  const node = nav.index.nodes.get(`${mount}:${path}`);
  return <button type="button" onClick={(e) => { e.stopPropagation(); nav.peek(mount, path); }} title={`${path} · 点击预览`}
    className={`max-w-full truncate text-left text-primary underline decoration-primary/30 underline-offset-2 hover:decoration-primary ${mono ? "font-mono text-[11px]" : ""} ${className || ""}`}>{title ?? node?.title ?? path}</button>;
}

function CommitLink({ mount, commit }: { mount: string; commit: string }) {
  const nav = useNav();
  return <button type="button" onClick={(e) => { e.stopPropagation(); nav.commit(mount, commit); }} title="查看这次提交改了什么"
    className="rounded bg-muted px-1 font-mono text-xs text-primary hover:bg-primary/10">{commit}</button>;
}

/** kb-… ids inside free text become links when they belong to a known document. */
function KbText({ text }: { text: string }) {
  const nav = useNav();
  const parts = String(text || "").split(/(kb-[A-Za-z0-9_-]+)/g);
  return <>{parts.map((p, i) => { const id = i % 2 ? nav.index.byKb.get(p) : undefined; if (!id) return <span key={i}>{p}</span>;
    const ref = splitId(id); return <DocLink key={i} mount={ref.mount} path={ref.path} title={p} mono />; })}</>;
}

const CHANGE_LABEL: Record<string, [string, "ok" | "warn" | "bad" | "info" | undefined]> = { A: ["新增", "ok"], M: ["修改", "info"], D: ["删除", "bad"], R: ["改名", "warn"], C: ["复制", undefined] };

function DiffView({ diff }: { diff: string }) {
  return <pre className="max-h-[50vh] overflow-auto rounded-lg border bg-muted/40 p-3 text-[11px] leading-5">{diff.split("\n").map((line, i) => <div key={i}
    className={line.startsWith("+++") || line.startsWith("---") ? "font-semibold text-slate-500" : line.startsWith("+") ? "bg-emerald-50 text-emerald-800" : line.startsWith("-") ? "bg-red-50 text-red-800" : line.startsWith("@@") ? "text-sky-700" : line.startsWith("diff ") ? "mt-2 border-t pt-2 font-semibold" : ""}>{line || " "}</div>)}</pre>;
}

function CommitDialog({ mount, commit, onClose }: { mount: string; commit: string; onClose: () => void }) {
  const { data, error, loading } = useKp("commit_detail", { commit, mount_id: mount }, [commit, mount]);
  const nav = useNav();
  const mountName = nav.index.mounts.find((m: Json) => m.id === mount)?.name || mount;
  return <Modal wide title={<span>提交 <code>{commit}</code> · {mountName}</span>} onClose={onClose}>
    {loading && !data ? <Loading /> : error ? <ErrorBox error={error} /> : data.status !== "ok" ? <Empty>这个库里找不到这次提交</Empty> : <div className="space-y-4" data-testid="kb-commit-dialog">
      <div><div className="text-base font-medium">{data.message}</div><div className="mt-1 text-xs text-muted-foreground">{data.at} · {data.author} · {data.files.length} 个文件</div>
        {data.body && <pre className="mt-2 whitespace-pre-wrap rounded-lg bg-muted/50 p-2 text-xs">{data.body}</pre>}</div>
      <div><h4 className="mb-2 text-xs font-semibold text-muted-foreground">改了哪些文件（点 .md 文件预览当前内容）</h4>
        <ul className="space-y-1 text-sm">{data.files.map((f: Json) => { const [label, tone] = CHANGE_LABEL[f.change] || [f.change, undefined]; const md = f.path.endsWith(".md") && f.change !== "D";
          return <li key={f.path} className="flex items-center gap-2"><Badge tone={tone}>{label}</Badge>
            {md ? <DocLink mount={mount} path={f.path} title={f.path} mono /> : <span className="truncate font-mono text-[11px] text-muted-foreground">{f.path}</span>}
            <span className="ml-auto shrink-0 font-mono text-[11px]">{f.added != null && <span className="text-emerald-700">+{f.added}</span>} {f.deleted != null && <span className="text-red-700">−{f.deleted}</span>}</span></li>; })}</ul></div>
      <details><summary className="cursor-pointer text-xs font-semibold text-primary">逐行改动（绿色是新增，红色是删除）</summary><div className="mt-2"><DiffView diff={data.diff} /></div>
        {data.diff_truncated && <p className="mt-1 text-xs text-muted-foreground">改动太长，只显示前一部分。</p>}</details>
    </div>}
  </Modal>;
}

function DocPeek({ mount, path, onClose }: { mount: string; path: string; onClose: () => void }) {
  const nav = useNav();
  const { data, error, loading } = useKp("doc", { path, mount_id: mount }, [path, mount]);
  useEffect(() => { const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); }; window.addEventListener("keydown", onKey); return () => window.removeEventListener("keydown", onKey); }, [onClose]);
  const node = nav.index.nodes.get(`${mount}:${path}`);
  const mountName = nav.index.mounts.find((m: Json) => m.id === mount)?.name || mount;
  const resolve = (name: string) => { const stem = name.split("#")[0].split("|")[0].split("/").pop()!.replace(/\.md$/, ""); return nav.index.byStem.get(`${mount}:${stem}`) || nav.index.byStem.get(stem); };
  const fm = data?.frontmatter || {};
  const List = ({ title, ids, empty }: { title: string; ids: string[]; empty: string }) => <div>
    <div className="mb-1 text-xs font-semibold text-muted-foreground">{title}（{ids.length}）</div>
    {ids.length ? <ul className="space-y-0.5 text-xs">{ids.map((id) => { const r = splitId(id); return <li key={id} className="truncate"><DocLink mount={r.mount} path={r.path} />{r.mount !== mount && <span className="ml-1 text-[10px] text-muted-foreground">（{nav.index.mounts.find((m: Json) => m.id === r.mount)?.name || r.mount}）</span>}</li>; })}</ul>
      : <p className="text-xs text-muted-foreground">{empty}</p>}</div>;
  return <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/30" onClick={onClose} data-testid="kb-doc-peek">
    <aside className="flex h-full w-full max-w-2xl flex-col border-l bg-card shadow-2xl" onClick={(e) => e.stopPropagation()}>
      <div className="flex items-start gap-3 border-b p-4">
        <div className="min-w-0 flex-1">
          <div className="text-xs text-muted-foreground">{mountName}{node?.folder && node.folder !== "(根目录)" ? ` › ${node.folder}` : ""}</div>
          <h3 className="mt-0.5 text-lg font-semibold leading-snug">{node?.title || data?.title || path}</h3>
          <button type="button" className="mt-1 break-all text-left font-mono text-[11px] text-muted-foreground hover:text-primary" title="复制完整路径" onClick={() => data?.abs_path && copyText(data.abs_path, "已复制路径")}>{path}</button>
        </div>
        <button type="button" onClick={onClose} className="rounded-md px-2 py-1 text-muted-foreground hover:bg-accent" aria-label="关闭">✕</button>
      </div>
      <div className="flex flex-wrap gap-2 border-b px-4 py-2">
        <button type="button" className="rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground" onClick={() => { onClose(); nav.read(mount, path); }}>完整阅读</button>
        <button type="button" className={btnCls.replace("py-2", "py-1.5")} onClick={() => { onClose(); nav.locate(mount, path); }}>在知识图谱中定位</button>
        {data?.obsidian_uri && <a className={btnCls.replace("py-2", "py-1.5")} href={data.obsidian_uri}>在 Obsidian 中打开</a>}
        {data?.abs_path && <button type="button" className={btnCls.replace("py-2", "py-1.5")} onClick={() => copyText(data.abs_path, "已复制路径")}>复制路径</button>}
      </div>
      <div className="flex-1 space-y-4 overflow-y-auto p-4">
        {loading && !data ? <Loading /> : error || data?.status !== "ok" ? <ErrorBox error={error || String(data?.status)} /> : <>
          <div className="flex flex-wrap gap-1.5 text-xs">
            {fm.id && <Badge>kb_id {fm.id}</Badge>}{fm.type && <Badge tone="info">{fm.type}</Badge>}{fm.status && <Badge tone={fm.status === "active" ? "ok" : fm.status === "draft" ? "warn" : undefined}>{fm.status}</Badge>}
            {data.readonly && <Badge tone="warn">只读原文</Badge>}{data.commit && <span className="inline-flex items-center gap-1 text-muted-foreground">当前版本 <CommitLink mount={mount} commit={data.commit} /></span>}
          </div>
          <div className="grid gap-3 rounded-xl border bg-muted/20 p-3 sm:grid-cols-3">
            <List title="它链接到" ids={[...new Set((data.outlinks || []).map((o: string) => resolve(o)).filter(Boolean) as string[])]} empty="没有链接别的文档" />
            <List title="链接到它" ids={(data.backlinks || []).map((b: string) => `${mount}:${b}`)} empty="还没有文档链接到这里" />
            <List title="用 kb_id 引用它" ids={(data.kb_referenced_by_full || []).map((r: Json) => `${r.mount}:${r.path}`)} empty="无" />
          </div>
          {(data.outlinks || []).some((o: string) => !resolve(o)) && <p className="text-xs text-red-600">断链：{(data.outlinks || []).filter((o: string) => !resolve(o)).join("、")}</p>}
          {data.history?.length > 0 && <div><div className="mb-1 text-xs font-semibold text-muted-foreground">改动历史（点提交号看改了什么）</div>
            <ul className="space-y-1 text-xs">{data.history.slice(0, 6).map((h: Json) => <li key={h.commit} className="flex items-baseline gap-2"><CommitLink mount={mount} commit={h.commit} /><span className="shrink-0 text-muted-foreground">{h.at}</span><span className="truncate">{h.message}</span></li>)}</ul></div>}
          <div className="rounded-xl border p-5"><Markdown text={data.body} onWikiLink={(name) => { const id = resolve(name); if (id) { const r = splitId(id); nav.peek(r.mount, r.path); } else toast.error(`找不到「${name}」，可能是断链`); }} /></div>
        </>}
      </div>
    </aside>
  </div>;
}

const WIKILINK_RE = /\[\[([^\]|#\n]+)(#[^\]|\n]*)?(?:\|([^\]\n]+))?\]\]/g;

// Obsidian-style [[name]] / [[name|alias]] become real links (kbwiki:name); without a handler they render as plain text.
function Markdown({ text, onWikiLink }: { text: string; onWikiLink?: (name: string) => void }) {
  // Leave code alone: `[[x]]` inside backticks or fences is an example, not a link.
  const source = (text || "").split(/(```[\s\S]*?```|`[^`\n]*`)/).map((part, i) => i % 2 ? part : part.replace(WIKILINK_RE,
    (_m, name: string, _anchor: string | undefined, alias: string | undefined) => `[${(alias || name).trim().replace(/[[\]]/g, "")}](kbwiki:${encodeURIComponent(name.trim())})`)).join("");
  return <div className="prose prose-sm max-w-none dark:prose-invert prose-headings:font-semibold prose-headings:tracking-tight prose-h1:text-2xl prose-h2:mt-8 prose-h2:border-b prose-h2:pb-1 prose-h2:text-xl prose-h3:text-base prose-a:text-primary prose-code:rounded prose-code:bg-muted prose-code:px-1 prose-code:py-0.5 prose-code:before:content-none prose-code:after:content-none prose-pre:whitespace-pre-wrap prose-table:text-xs prose-th:bg-muted/60 prose-th:px-2 prose-td:px-2 prose-blockquote:border-l-primary/40 prose-blockquote:not-italic prose-blockquote:text-muted-foreground">
    <ReactMarkdown remarkPlugins={[remarkGfm]} urlTransform={(url) => url}
      components={{ a: ({ href, children }) => {
        if (href?.startsWith("kbwiki:")) {
          const name = decodeURIComponent(href.slice(7));
          return onWikiLink ? <button type="button" className="font-medium text-primary underline decoration-primary/40 underline-offset-2 hover:decoration-primary" onClick={() => onWikiLink(name)} title={`打开 ${name}`}>{children}</button>
            : <span className="font-medium text-primary">{children}</span>;
        }
        const safe = href && /^(https?:|mailto:|#|\/)/.test(href) ? href : undefined;
        return <a href={safe} target={safe?.startsWith("http") ? "_blank" : undefined} rel="noreferrer">{children}</a>;
      } }}>{source}</ReactMarkdown>
  </div>;
}


function copyText(text: string, label = "已复制") {
  void navigator.clipboard.writeText(text).then(() => toast.success(label));
}

// ---------------------------------------------------------------- shell

export type KbTab = "overview" | "structure" | "graph" | "flywheel" | "hot" | "browse" | "search" | "review" | "health" | "index" | "quality" | "links" | "logs" | "settings" | "governance";
// 没有任何挂载库时仍保留的标签；其余收起
const EMPTY_TABS = new Set<KbTab>(["overview", "structure", "flywheel", "logs", "settings"]);
const TABS: { key: KbTab; label: string; icon: typeof Activity }[] = [
  { key: "overview", label: "概况", icon: Activity },
  { key: "structure", label: "结构与机制", icon: MapIcon },
  { key: "browse", label: "浏览与阅读", icon: FolderOpen },
  { key: "graph", label: "知识图谱", icon: Network },
  { key: "search", label: "搜索", icon: Search },
  { key: "hot", label: "热门文档", icon: Flame },
  { key: "review", label: "审核与撤销", icon: Inbox },
  { key: "flywheel", label: "飞轮与元认知", icon: Repeat },
  { key: "health", label: "健康", icon: HeartPulse },
  { key: "index", label: "索引", icon: Database },
  { key: "quality", label: "检索质量", icon: ListChecks },
  { key: "governance", label: "治理", icon: ShieldCheck },
  { key: "links", label: "EP 联动", icon: Link2 },
  { key: "logs", label: "日志", icon: FileText },
  { key: "settings", label: "设置", icon: Settings },
];

/** 没有任何挂载库时，只保留 EMPTY_TABS 里的标签。 */
export function visibleKbTabs(empty: boolean) { return empty ? TABS.filter((t) => EMPTY_TABS.has(t.key)) : TABS; }

export function KnowledgePlaneView() {
  const [tab, setTabState] = useState<KbTab>("overview");
  const [searchSeed, setSearchSeed] = useState("");
  const [browseSeed, setBrowseSeed] = useState<BrowseSeed | null>(null);
  const [logsSeed, setLogsSeed] = useState<LogsSeed | null>(null);
  const [graphFocus, setGraphFocus] = useState<string | null>(null);
  const [peek, setPeek] = useState<DocRef | null>(null);
  const [commitSel, setCommitSel] = useState<{ mount: string; commit: string } | null>(null);
  const status = useKp("status");
  const graph = useKp("graph");
  const empty = status.data?.empty === true;
  const visibleTabs = visibleKbTabs(empty);
  const index = useMemo(() => buildIndex(graph.data), [graph.data]);

  useEffect(() => {
    const fromUrl = new URLSearchParams(window.location.search).get("kbTab") as KbTab | null;
    if (fromUrl && TABS.some((t) => t.key === fromUrl)) setTabState(fromUrl);
  }, []);
  // 没有任何库时，隐藏的标签（含 URL 里带的 kbTab）一律落回概况
  const statusReady = !!status.data || !!status.error;
  const activeTab: KbTab = visibleTabs.some((t) => t.key === tab) && (statusReady || EMPTY_TABS.has(tab)) ? tab : "overview";
  const setTab = (next: KbTab) => {
    setTabState(next);
    const url = new URL(window.location.href);
    url.searchParams.set("kbTab", next);
    window.history.replaceState(null, "", url.toString());
  };
  const goSearch = (q: string) => { setSearchSeed(q); setTab("search"); };
  const read = (mount: string, path: string) => { setBrowseSeed({ mount, path, nonce: Date.now() }); setTab("browse"); };
  // Every list of documents on this page opens the preview drawer first; 「完整阅读」 inside it goes to the reader.
  const openDoc = (mount: string, path: string) => { setCommitSel(null); setPeek({ mount, path }); };
  const nav: KbNav = {
    peek: openDoc, read, goTab: setTab, goSearch, index,
    commit: (mount, commit) => setCommitSel({ mount, commit }),
    browse: (seed) => { setBrowseSeed({ ...seed, nonce: Date.now() }); setTab("browse"); },
    logs: (seed) => { setLogsSeed({ ...seed, nonce: Date.now() }); setTab("logs"); },
    locate: (mount, path) => { setGraphFocus(`${mount}:${path}`); setTab("graph"); },
  };
  const pendingPoll = useKbPending();
  const pending = pendingPoll.data?.count ?? status.data?.inbox_pending ?? 0;
  const friction = pendingPoll.data?.friction;

  return <KbNavCtx.Provider value={nav}><div className="space-y-5" data-testid="knowledge-plane">
    <header data-guide="kb-header" className="flex flex-col gap-4 rounded-2xl border bg-card p-6 shadow-sm md:flex-row md:items-start md:justify-between">
      <div>
        <div className="mb-2 flex items-center gap-2 text-xs font-bold uppercase tracking-[0.18em] text-primary"><BookOpen className="h-4 w-4" /> Knowledge Plane · 知识平面</div>
        <h1 className="text-2xl font-semibold tracking-tight">知识库</h1>
        <p className="mt-2 max-w-3xl text-sm text-muted-foreground">人工维护、Git 版本化的本地知识（方法论、领域长文、原子规则），与 EP 记忆平面完全隔离。Agent 用 kb_search / kb_read 查阅；需要沉淀时先读《沉淀与提炼说明书》判断，再用 kb_propose 提交——过安全检查后自动生效，24 小时内可在「审核与撤销」里一键撤销。</p>
        <div className="mt-3 flex flex-wrap gap-2">
          {!empty && (status.data?.mounts || []).map((m: Json) => <button type="button" key={m.id} onClick={() => nav.browse({ mount: m.id })} title={`浏览${m.name}的全部文档`}
            className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-1 text-xs hover:border-primary/50 hover:bg-accent">
            <Light light={!m.enabled ? "off" : !m.available ? "red" : m.chunks && m.vectors < m.chunks ? "orange" : "green"} />{m.name}<span className="text-muted-foreground">{m.docs} 篇 →</span></button>)}
        </div>
      </div>
      <ActionButton variant="outline" type="button" onAction={async () => { await status.reload(); }} className="inline-flex items-center gap-2"><RefreshCw className="h-4 w-4" /> 刷新</ActionButton>
    </header>
    <nav data-guide="kb-sections" className="flex gap-1 overflow-x-auto rounded-xl border bg-card p-1.5 pt-2" aria-label="知识库分区">
      {visibleTabs.map(({ key, label, icon: Icon }) => <button key={key} type="button" onClick={() => setTab(key)} data-testid={`kb-tab-${key}`}
        className={`relative inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg px-3 py-2 text-xs font-medium ${activeTab === key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-accent hover:text-foreground"}`}>
        <Icon className="h-3.5 w-3.5" />{label}{key === "review" && pending > 0 && <span data-testid="kb-review-badge" title={`${pending} 条提案被安全检查拦下，未生效`}
          className="absolute -right-1 -top-1 grid h-[18px] min-w-[18px] place-items-center rounded-full bg-red-500 px-1 text-[10px] font-semibold leading-none text-white shadow ring-2 ring-card">{pending}</span>}
        {key === "flywheel" && friction?.ripe && <span data-testid="kb-friction-badge" title={`攒了 ${friction.count} 条没处理的摩擦信号。${(pendingPoll.data as Json)?.auto_reflect?.text ?? "系统会自动复盘，不需要你操作。"}`}
          className="absolute -right-1 -top-1 grid h-[18px] min-w-[18px] place-items-center rounded-full bg-amber-500 px-1 text-[10px] font-semibold leading-none text-white shadow ring-2 ring-card">{friction.count}</span>}
      </button>)}
    </nav>
    {status.error && <ErrorBox error={`知识平面后端不可用：${status.error}`} retry={status.reload} />}
    {activeTab === "overview" && (empty ? <KbOnboarding onboarding={status.data?.onboarding} onDone={() => { void status.reload(); void graph.reload(); }} /> : !status.data && !status.error ? <Loading /> : <OverviewTab goTab={setTab} goSearch={goSearch} openDoc={openDoc} mounts={status.data?.mounts || []} ownership={status.data?.ownership || []} pending={pending} />)}
    {activeTab === "flywheel" && (empty ? <FlywheelEmpty /> : !status.data && !status.error ? <Loading /> : <FlywheelTab goSearch={goSearch} openDoc={openDoc} />)}
    {activeTab === "hot" && <HotDocsTab goSearch={goSearch} openDoc={openDoc} />}
    {activeTab === "structure" && (graph.data ? <KnowledgeStructure graph={graph.data} status={status.data} nav={{ peek: openDoc, browse: nav.browse, goTab: (t) => setTab(t as KbTab), logs: nav.logs, locate: nav.locate }} /> : graph.error ? <ErrorBox error={graph.error} retry={graph.reload} /> : <Loading />)}
    {activeTab === "browse" && <BrowseTab key={browseSeed?.nonce} seed={browseSeed} />}
    {activeTab === "graph" && (graph.data ? <KnowledgeGraph key={graphFocus || "all"} data={graph.data} openDoc={openDoc} focus={graphFocus} defaultMount={(status.data?.mounts || []).find((m: Json) => m.role === "primary")?.id} /> : <Loading />)}
    {activeTab === "search" && <SearchTab seed={searchSeed} openDoc={openDoc} />}
    {activeTab === "review" && <ReviewTab onChanged={status.reload} />}
    {activeTab === "health" && <HealthTab />}
    {activeTab === "index" && <IndexTab />}
    {activeTab === "quality" && <QualityTab goSearch={goSearch} />}
    {activeTab === "governance" && <KbGovernancePanel />}
    {activeTab === "links" && <LinksTab openDoc={openDoc} />}
    {activeTab === "logs" && <LogsTab key={logsSeed?.nonce} seed={logsSeed} />}
    {activeTab === "settings" && <SettingsTab onSaved={status.reload} />}
    {peek && <DocPeek key={`${peek.mount}:${peek.path}`} mount={peek.mount} path={peek.path} onClose={() => setPeek(null)} />}
    {commitSel && <CommitDialog mount={commitSel.mount} commit={commitSel.commit} onClose={() => setCommitSel(null)} />}
  </div></KbNavCtx.Provider>;
}

// ---------------------------------------------------------------- 空状态：还没有任何库

const FALLBACK_ONBOARDING = { what: "知识库是你自己维护的 Markdown 文件夹：方法论、规则、领域长文放在这里，AI 干活前来查，沉淀新知识时交提案，过检查后自动生效，你只保留撤销。", steps: [] as string[], init_command: "", init_command_alt: "", after: [] as string[] };

export function KbOnboarding({ onboarding, onDone }: { onboarding?: Json | null; onDone: () => void }) {
  const ob = { ...FALLBACK_ONBOARDING, ...(onboarding || {}) };
  const [path, setPath] = useState("");
  const [lang, setLang] = useState<"zh" | "en">("zh");
  const [result, setResult] = useState<Json | null>(null);
  const init = async () => {
    if (!path.trim()) throw new Error("请先填写目录路径");
    const r = await kpPost("init_starter", { path: path.trim(), lang });
    setResult(r);
    toast.success("已在这个目录初始化知识库");
    onDone();
  };
  return <div className="space-y-4" data-testid="kb-onboarding">
    <section className="rounded-2xl border bg-gradient-to-br from-sky-50 to-white p-5">
      <h2 className="text-base font-semibold">还没有知识库，从这里开始</h2>
      <p className="mt-2 max-w-4xl text-sm leading-6 text-slate-700">{ob.what}</p>
    </section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="三步开始">
        {ob.steps.length ? <ol className="list-inside list-decimal space-y-2 text-sm leading-6">{ob.steps.map((st: string, i: number) => <li key={i}>{st}</li>)}</ol> : <Empty>选一个目录初始化，或在「设置」里挂载已有的 Markdown 文件夹</Empty>}
        {ob.init_command && <div className="mt-4">
          <div className="text-xs font-semibold text-muted-foreground">初始化命令</div>
          <div className="mt-1 flex items-start gap-2"><pre className="min-w-0 flex-1 overflow-x-auto rounded-lg border bg-muted/40 p-2 text-xs" data-testid="kb-init-command">{ob.init_command}</pre>
            <button type="button" className={btnCls} onClick={() => copyText(ob.init_command, "命令已复制")}>复制</button></div>
          {ob.init_command_alt && <div className="mt-2"><div className="text-xs text-muted-foreground">备选</div>
            <div className="mt-1 flex items-start gap-2"><pre className="min-w-0 flex-1 overflow-x-auto rounded-lg border bg-muted/40 p-2 text-xs">{ob.init_command_alt}</pre>
              <button type="button" className={btnCls} onClick={() => copyText(ob.init_command_alt, "命令已复制")}>复制</button></div></div>}
        </div>}
      </Section>
      <Section title="之后会自动发生什么">
        {ob.after.length ? <ul className="list-inside list-disc space-y-2 text-sm leading-6">{ob.after.map((st: string, i: number) => <li key={i}>{st}</li>)}</ul> : <Empty>建好第一个库后，这里会显示它的运转情况</Empty>}
      </Section>
    </section>
    <Section title="在这个目录初始化" hint="填一个本机目录（不存在会新建），写入起步结构并自动挂载为主库。已有的文件不会被覆盖。">
      <div className="grid gap-2 md:grid-cols-[minmax(0,1fr)_9rem_auto] md:items-end">
        <label className="text-xs">目录路径<input className={inputCls} data-testid="kb-init-path" value={path} onChange={(e) => setPath(e.target.value)} placeholder="例如 ~/Documents/my-knowledge" /></label>
        <label className="text-xs">语言<select className={inputCls} data-testid="kb-init-lang" value={lang} onChange={(e) => setLang(e.target.value as "zh" | "en")}><option value="zh">中文</option><option value="en">English</option></select></label>
        <ActionButton onAction={init} successLabel="已初始化">在这个目录初始化</ActionButton>
      </div>
      {result && <div className="mt-3 space-y-1 text-xs" data-testid="kb-init-result">
        <div>已创建 {(result.created || []).length} 个文件，跳过已存在的 {(result.skipped || []).length} 个{result.config_changed ? "；已写入挂载配置" : ""}。</div>
        {(result.created || []).length > 0 && <ul className="max-h-40 overflow-y-auto rounded-lg border bg-muted/30 p-2 font-mono">{(result.created as string[]).map((f) => <li key={f}>+ {f}</li>)}</ul>}
        {(result.skipped || []).length > 0 && <ul className="max-h-24 overflow-y-auto rounded-lg border bg-muted/30 p-2 font-mono text-muted-foreground">{(result.skipped as string[]).map((f) => <li key={f}>已存在 {f}</li>)}</ul>}
        {(result.next || []).length > 0 && <ul className="list-inside list-disc text-muted-foreground">{(result.next as string[]).map((f) => <li key={f}>{f}</li>)}</ul>}
      </div>}
    </Section>
  </div>;
}

export function FlywheelEmpty() {
  return <div className="space-y-4" data-testid="kb-flywheel-empty">
    <section className="rounded-2xl border bg-card p-5">
      <h2 className="text-lg font-semibold">知识库怎么越用越好</h2>
      <p className="mt-2 max-w-3xl text-sm leading-6 text-muted-foreground">建好第一个库后，AI 记下的摩擦信号会在这里攒起来，自动复盘、按条修订说明书与防退化通则，你只保留撤销。</p>
    </section>
    <Section title="机制：防退化门禁" hint="没有人工逐条审核以后，质量靠这四段把关。">
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">{GATES.map((g) => <div key={g.when} className="rounded-xl border p-3">
        <div className="flex items-center gap-1.5 font-semibold"><ShieldCheck className="h-4 w-4 text-emerald-600" />{g.when}</div>
        <ul className="mt-2 space-y-1 text-xs leading-5">{g.items.map((x) => <li key={x} className="flex gap-1.5"><span className="text-emerald-600">✓</span><span>{x}</span></li>)}</ul>
      </div>)}</div>
    </Section>
  </div>;
}

export function RolesMissing({ roles }: { roles?: Json | null }) {
  const missing: Json[] = roles?.missing || [];
  if (!missing.length) return null;
  return <section className="rounded-xl border border-amber-300 bg-amber-50 p-4 text-sm" data-testid="kb-roles-missing">
    <div className="font-semibold text-amber-900">飞轮还缺这些角色，补上后才能自动复盘</div>
    <ul className="mt-2 space-y-1.5 text-xs leading-5 text-amber-900">{missing.map((m, i) => <li key={`${m.role}-${i}`}><b>{m.role}</b>：{m.why}<div className="text-amber-800">怎么补：{m.fix}</div></li>)}</ul>
  </section>;
}

// ---------------------------------------------------------------- 1 概况


// ---------------------------------------------------------------- 0 一张图看懂（按高吸收讲解协议：单母喻、≤3 个新概念、失效红线、判断标尺）

/** 按挂载库在 ownership 里的角色（主库 / 参考库）与写入方式生成说明，不依赖任何具体库名。 */
export function libraryRole(m: Json, ownership: Json[]): { what: string; who: string } {
  const o = ownership.find((x) => x.mount === m.id) || {};
  const role = o.role || m.role;
  if (role === "primary") return { what: "你的方法论、规则、领域长文（含给 AI 的说明书）", who: "AI 提案 → 自动生效，可撤销" };
  if (o.write_mode === "own_process" || !o.write_mode) return { what: "只读参考库，按它自己的结构组织", who: o.skill ? `由 ${o.skill} 按库内规范写回` : "按库内自己的流程写回" };
  return { what: "挂载的参考知识库", who: o.write_note || "按库内规范写入" };
}

const TAB_GUIDE: [string, string][] = [
  ["结构与机制", "一页看懂：有哪些书库和书架、每篇书是什么类型、一篇知识怎么进来被用再变好、谁能改什么"],
  ["飞轮与元认知", "图书馆的“规章制度”怎么越用越好：用 → 发现问题 → 改规章 → 抽考验证"],
  ["热门文档", "借阅排行：哪些书被 AI 查得最多、读得最多"],
  ["浏览与阅读 / 搜索", "自己逛书架、按路径看每篇书（排版后的正文、它链接谁、谁链接它）/ 查目录，看 AI 会查到什么"],
  ["知识图谱", "整座书库的关系网：哪些书互相引用、哪几本是枢纽"],
  ["审核与撤销", "上架审批台：要你决定的提案、最近上架的书（可撤销）"],
  ["健康", "查断链、缺字段、过期文档：书有没有破损、目录卡有没有写全"],
  ["索引", "目录卡片柜：新书要编进索引，AI 才查得到"],
  ["检索质量", "定期抽考：用固定的一套题考 AI 能不能找对书，改动后成绩不能掉"],
  ["EP 联动 / 日志 / 设置", "和记忆系统的连接、每次借阅与改动的流水、书库挂载与开关"],
];

function LibraryGuide({ mounts, ownership, pending, searches4w, goTab }: { mounts: Json[]; ownership: Json[]; pending: number; searches4w: number; goTab: (t: KbTab) => void }) {
  const nav = useNav();
  return <section className="rounded-2xl border bg-gradient-to-br from-sky-50 to-white p-5" data-testid="kb-library-guide" data-guide="kb-library-guide">
    <h2 className="text-base font-semibold">一句话：知识库是 AI 的<b>私人图书馆</b>——AI 干活前来借书，想补充时交提案并自动上架，你只保留撤销。</h2>
    <div className="mt-4 grid items-stretch gap-3 lg:grid-cols-[1.4fr_auto_1fr_auto_1fr]">
      <div className="rounded-xl border bg-white p-3">
        <div className="text-xs font-semibold text-sky-700">① {mounts.length} 座书库（放什么、谁来写）</div>
        <ul className="mt-2 space-y-2 text-xs leading-5">{mounts.map((m) => {
          const r = libraryRole(m, ownership);
          return <li key={m.id}><button type="button" onClick={() => nav.browse({ mount: m.id })} className="-mx-1 w-full rounded-md px-1 py-0.5 text-left hover:bg-sky-50">
            <span className="font-semibold text-primary">{m.name}</span><span className="ml-1 text-muted-foreground">{m.docs} 篇 · 进去看 →</span>
            <div className="text-slate-600">{r.what}</div><div className="text-muted-foreground">写入：{r.who}</div></button></li>;
        })}</ul>
      </div>
      <div className="hidden items-center text-2xl text-muted-foreground lg:flex">→</div>
      <div className="flex flex-col rounded-xl border bg-white p-3">
        <div className="text-xs font-semibold text-emerald-700">② AI 来借书（查、读）</div>
        <button type="button" onClick={() => nav.logs({ kind: "search" })} title="看每一次检索：谁查的、查了什么、查到几条" className="mt-2 text-left text-2xl font-semibold tabular-nums text-primary hover:underline">{searches4w}<span className="ml-1 text-xs font-normal text-muted-foreground">次 / 近 4 周 · 看明细 →</span></button>
        <p className="mt-1 text-xs leading-5 text-slate-600">你和任何 AI 对话时，钩子会提醒它“这件事库里有书”，它自己决定查不查、读哪篇。</p>
      </div>
      <div className="hidden items-center text-2xl text-muted-foreground lg:flex">→</div>
      <div className="flex flex-col rounded-xl border bg-white p-3">
        <div className="text-xs font-semibold text-amber-700">③ AI 交提案 → 上架</div>
        <p className="mt-2 text-xs leading-5 text-slate-600">所有提案过安全检查后<b>自动上架</b>，不需要你审核；被安全检查拦下的会留在这里并写明原因。</p>
        <button type="button" onClick={() => goTab("review")}
          className={`mt-auto rounded-lg px-3 py-2 text-left text-sm font-medium ${pending ? "bg-red-50 text-red-700 ring-1 ring-red-200 hover:bg-red-100" : "bg-emerald-50 text-emerald-700"}`}>
          {pending ? `有 ${pending} 条被安全检查拦下 →` : "没有被拦下的提案 ✓"}
        </button>
      </div>
    </div>
    <p className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-xs leading-5 text-amber-900">
      ⚠️ 这个比喻在这里会失效：真图书馆的书由作者写、馆员审；这里很多书是 <b>AI 自己写、自动上架</b>的。所以才多出两样图书馆没有的东西——「审核与撤销」（随时下架）和「检索质量」的抽考（防止越改越差）。
    </p>
    <div className="mt-3 flex flex-wrap items-center justify-between gap-2 text-xs">
      <button type="button" onClick={() => goTab("structure")} className="rounded-md border border-sky-200 bg-white px-2 py-1 font-medium text-sky-700 hover:bg-sky-50">看整体结构与运转机制 →</button>
      <span className="text-slate-700"><b>判断标尺</b>：看这页只看两件事——下面三盏灯是不是全绿，右上“被拦下的提案”是不是 0。其余数字是给排查用的。</span>
      <details className="group">
        <summary className="cursor-pointer select-none text-primary hover:underline">其他标签页分别是干什么的</summary>
        <ul className="mt-2 grid gap-1 rounded-lg border bg-white p-3 sm:grid-cols-2">{TAB_GUIDE.map(([k, v]) => <li key={k}><span className="font-medium">{k}</span>：<span className="text-muted-foreground">{v}</span></li>)}</ul>
      </details>
    </div>
  </section>;
}

/** Broken [[links]] and wiki docs missing required front-matter, each entry opening the preview. */
function ProblemList({ kind, onClose }: { kind: "broken" | "fields"; onClose: () => void }) {
  const nav = useNav();
  const primary = primaryMountOf(nav);
  const cfg = useKp("config_get");
  const primaryId = (cfg.data?.config?.mounts || []).find((m: Json) => m.role === "primary")?.id || primary;
  const browse = useKp("browse", { mount_id: primaryId }, [primaryId]);
  const broken: Json[] = (nav.index.data?.broken_links || []);
  const groups = useMemo(() => { const out = new Map<string, string[]>(); for (const b of broken) { if (!out.has(b.source)) out.set(b.source, []); out.get(b.source)!.push(b.link); } return [...out.entries()]; }, [broken]);
  const missing: Json[] = (browse.data?.docs || []).filter((d: Json) => d.path.startsWith("wiki/") && (!d.has_frontmatter || !d.kb_id || !d.type || !d.status));
  return <Modal wide title={kind === "broken" ? `断链：${broken.length} 个链接指向不存在的文档` : `wiki 里缺必填字段的文档：${missing.length} 篇`} onClose={onClose}>
    {kind === "broken" ? (groups.length ? <><p className="mb-3 text-xs text-muted-foreground">按“写了断链的文档”分组，所有挂载库都算。概况里的数字只统计主库，所以可能比这里少。点文档名打开预览，在里面改掉或补上目标文档。</p>
      <ul className="space-y-2 text-sm">{groups.map(([src, links]) => { const r = splitId(src); return <li key={src} className="rounded-lg border p-2">
        <div className="flex items-center gap-2"><Badge>{nav.index.mounts.find((m: Json) => m.id === r.mount)?.name || r.mount}</Badge><DocLink mount={r.mount} path={r.path} /></div>
        <div className="mt-1 flex flex-wrap gap-1">{[...new Set(links)].map((l) => <span key={l} className="rounded bg-red-50 px-1.5 py-0.5 font-mono text-[11px] text-red-700">[[{l}]]</span>)}</div></li>; })}</ul></> : <Empty>没有断链</Empty>)
      : browse.loading && !browse.data ? <Loading /> : missing.length ? <ul className="space-y-1 text-sm">{missing.map((d: Json) => <li key={d.path} className="flex items-center gap-2">
        <DocLink mount={primaryId} path={d.path} title={d.title || d.path} /><span className="ml-auto shrink-0 text-[11px] text-amber-700">缺 {[!d.kb_id && "id", !d.type && "type", !d.status && "status"].filter(Boolean).join(" / ") || "frontmatter"}</span></li>)}</ul>
      : <Empty>wiki 下的文档字段都齐全</Empty>}
  </Modal>;
}

function OverviewTab({ goTab, goSearch, openDoc, mounts, ownership, pending }: { goTab: (t: KbTab) => void; goSearch: (q: string) => void; openDoc: (m: string, p: string) => void; mounts: Json[]; ownership: Json[]; pending: number }) {
  const { data, error, loading, reload } = useKp("overview");
  const nav = useNav();
  const [problem, setProblem] = useState<"broken" | "fields" | null>(null);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const n = data.numbers;
  const primaryMount = mounts.find((m) => m.role === "primary")?.id || mounts[0]?.id || "";
  const coverage = n.chunks ? Math.round((100 * n.vectors) / n.chunks) : 0;
  const lastReviewDays = data.reminders.last_review_at ? Math.floor((Date.now() - new Date(data.reminders.last_review_at).getTime()) / 86400000) : null;
  const searches4w = (data.trend || []).slice(-4).reduce((a: number, w: Json) => a + (w.searches || 0), 0);
  const Q = ({ children }: { children: ReactNode }) => <h3 className="pt-2 text-sm font-semibold text-slate-700">{children}</h3>;
  return <div className="space-y-4">
    <LibraryGuide mounts={mounts} ownership={ownership} pending={pending} searches4w={searches4w} goTab={goTab} />
    <Q>书库现在能不能用（灯：绿=正常，橙=索引没跟上，红=打不开）</Q>
    <section data-guide="kb-lights" className="grid gap-3 md:grid-cols-3">
      {data.lights.map((l: Json) => <button key={l.id} type="button" onClick={() => goTab(l.light === "red" ? "settings" : l.light === "orange" ? "index" : "health")}
        className="flex items-center gap-3 rounded-xl border bg-card p-4 text-left hover:bg-accent/40">
        <Light light={l.light} /><div className="min-w-0"><div className="text-sm font-semibold">{l.name}</div><div className="truncate text-xs text-muted-foreground">{l.reason}</div></div>
      </button>)}
    </section>
    <CoverageMap openDoc={openDoc} goSearch={goSearch} />
    <Q>书库体检数字（正常是灰绿色，出问题会变黄或红）</Q>
    <section data-guide="kb-numbers" className="grid gap-3 md:grid-cols-4 xl:grid-cols-8">
      <Stat label="主库文档" value={n.docs} onClick={() => nav.browse({ mount: primaryMount })} action="浏览" hint={<span className="flex flex-wrap gap-x-2">{Object.entries(n.by_type).map(([k, v]) => <span key={k} role="link" tabIndex={0}
        className="cursor-pointer hover:text-primary hover:underline" onClick={(e) => { e.stopPropagation(); nav.browse({ mount: primaryMount, type: k === "(无)" ? "" : k }); }}>{k} {String(v)}</span>)}</span>} />
      <Stat label="本周改动文件" value={n.week_changed_files} onClick={() => document.getElementById("kb-recent-commits")?.scrollIntoView({ behavior: "smooth", block: "start" })} action="看提交" />
      <Stat label="被拦下的提案" value={n.inbox} tone={n.inbox ? "warn" : "ok"} onClick={() => goTab("review")} hint={n.inbox ? (n.inbox_aged ? `${n.inbox_aged} 篇超过 7 天未处理` : "在「审核与撤销」里查看原因") : "没有被拦下的"} />
      <Stat label="断链" value={n.broken_links} tone={n.broken_links ? "bad" : "ok"} onClick={() => setProblem("broken")} action="列出" hint="正文里的 [[链接]] 指向不存在的文档" />
      <Stat label="缺字段（wiki）" value={n.missing_frontmatter} tone={n.missing_frontmatter ? "warn" : "ok"} onClick={() => setProblem("fields")} action="列出" hint="缺 id / type / status / sources" />
      <Stat label="向量覆盖" value={`${coverage}%`} hint={`${n.vectors}/${n.chunks} 片段`} tone={coverage < 100 ? "warn" : "ok"} onClick={() => goTab("index")} />
      <Stat label="索引更新" value={<span className="text-sm">{fmtTime(n.last_indexed)}</span>} onClick={() => goTab("index")} />
      <Stat label="最近生效 / 撤销" value={lastReviewDays === null ? "—" : `${lastReviewDays} 天前`} onClick={() => goTab("review")} />
    </section>
    {problem && <ProblemList kind={problem} onClose={() => setProblem(null)} />}
    {data.reminders.milestones?.length > 0 && <Section title="提醒与里程碑">
      <ul className="space-y-2 text-sm">{data.reminders.milestones.map((m: Json) => <li key={m.name} className="flex items-center gap-2"><Clock className="h-4 w-4 text-muted-foreground" />{m.name}<Badge tone={m.days_left > 0 ? "info" : "ok"}>{m.days_left > 0 ? `还有 ${m.days_left} 天（${m.date}）` : `已到期（${m.date}）`}</Badge></li>)}
        {n.inbox_aged > 0 && <li className="flex items-center gap-2"><AlertTriangle className="h-4 w-4 text-amber-600" />有 {n.inbox_aged} 篇被拦下的提案超过 7 天没处理，<button type="button" className="text-primary underline" onClick={() => goTab("review")}>去看原因</button></li>}
      </ul>
    </Section>}
    <section className="grid gap-4 xl:grid-cols-[minmax(0,1.6fr)_minmax(18rem,.9fr)]">
      <Section title="近 12 周：书在变多吗、AI 在借吗" hint="文档数来自 Git 历史；检索、提案与生效来自知识平面审计日志（启用后才开始累积）。">
        <div className="h-64"><ResponsiveContainer width="100%" height="100%"><LineChart data={data.trend}>
          <CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="week" tick={{ fontSize: 11 }} tickFormatter={(v) => String(v).slice(5)} /><YAxis tick={{ fontSize: 11 }} allowDecimals={false} /><Tooltip /><Legend />
          <Line type="monotone" dataKey="docs" name="文档数" stroke="#2563eb" dot={false} />
          <Line type="monotone" dataKey="searches" name="检索次数" stroke="#10b981" dot={false} />
          <Line type="monotone" dataKey="inbox_in" name="提案进" stroke="#f59e0b" dot={false} />
          <Line type="monotone" dataKey="inbox_out" name="生效" stroke="#8b5cf6" dot={false} />
        </LineChart></ResponsiveContainer></div>
      </Section>
      <Section guide="kb-zero-hit" title="AI 想借却没借到的（该补什么书）" hint="近 7 天零结果查询。Agent 查了但没查到的问题，最直接的“该补什么知识”信号。">
        {data.zero_hit_queries.length ? <ul className="space-y-1.5 text-sm">{data.zero_hit_queries.map((z: Json) => <li key={z.query} className="flex items-center justify-between gap-2">
          <button type="button" className="truncate text-left text-primary hover:underline" onClick={() => goSearch(z.query)}>{z.query}</button><Badge>{z.count} 次</Badge></li>)}</ul>
          : <Empty>近 7 天没有零结果查询</Empty>}
      </Section>
    </section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="最近上架和改动" hint="主库最近 20 次 Git 提交；点提交号看改了哪些行，点文件名预览文档" testId="kb-recent-commits">
        <ul className="max-h-96 space-y-2 overflow-y-auto text-sm">{data.recent_commits.map((c: Json) => <li key={c.commit} className="rounded-lg border p-2">
          <div className="flex flex-wrap items-center gap-2"><CommitLink mount={primaryMount} commit={c.commit} /><span className="text-xs text-muted-foreground">{c.at} · {c.author}</span></div>
          <div className="mt-1">{c.message}</div>
          {c.files.length > 0 && <div className="mt-1 flex flex-wrap gap-x-2 gap-y-0.5 text-xs">{c.files.slice(0, 6).map((f: string) => f.endsWith(".md")
            ? <button key={f} type="button" className="max-w-full truncate text-left font-mono text-primary hover:underline" title="打开阅读" onClick={() => openDoc(primaryMount, f)}>{f}</button>
            : <span key={f} className="max-w-full truncate font-mono text-muted-foreground">{f}</span>)}{c.files.length > 6 && <span className="text-muted-foreground">等 {c.files.length} 个</span>}</div>}
        </li>)}</ul>
      </Section>
      <Section title="借阅排行 · 近 30 天" hint={data.hot_formula} actions={<button type="button" className={btnCls} onClick={() => goTab("hot")}>查看全部与明细 →</button>}>
        {data.hot_docs.length ? <ul className="space-y-2 text-sm">{data.hot_docs.slice(0, 6).map((h: Json, i: number) => <li key={`${h.mount}:${h.path}`}>
          <div className="flex items-center justify-between gap-2">
            <button type="button" className="min-w-0 truncate text-left text-primary hover:underline" onClick={() => openDoc(h.mount, h.path)}>{i + 1}. {h.title || h.path}</button>
            <span className="flex shrink-0 items-center gap-1"><Badge tone="info">{h.mount}</Badge><span className="w-8 text-right font-semibold tabular-nums">{h.score}</span></span>
          </div>
          <ScoreBar parts={h.parts} max={data.hot_docs[0]?.score || 1} />
        </li>)}</ul>
          : <Empty>近 30 天 Agent 还没有检索或读取知识库</Empty>}
      </Section>
    </section>
  </div>;
}

// ---------------------------------------------------------------- 1b 热门文档

const PART_STYLE: Record<string, { label: string; cls: string }> = {
  hit: { label: "检索命中", cls: "bg-sky-500" },
  top1: { label: "排第一", cls: "bg-indigo-500" },
  read: { label: "读取全文", cls: "bg-emerald-500" },
};

function ScoreBar({ parts, max }: { parts: Record<string, number>; max: number }) {
  const total = Object.values(parts || {}).reduce((a, b) => a + b, 0);
  return <div className="mt-1 flex h-1.5 overflow-hidden rounded bg-muted" style={{ width: `${Math.max(6, (100 * total) / (max || 1))}%` }}
    title={Object.entries(parts || {}).map(([k, v]) => `${PART_STYLE[k]?.label ?? k} ${v}`).join(" · ")}>
    {Object.entries(parts || {}).map(([k, v]) => v > 0 && <div key={k} className={PART_STYLE[k]?.cls ?? "bg-slate-400"} style={{ width: `${(100 * v) / (total || 1)}%` }} />)}
  </div>;
}

function Sparkline({ values }: { values: number[] }) {
  const max = Math.max(1, ...values);
  const w = 72, h = 20, step = values.length > 1 ? w / (values.length - 1) : w;
  const points = values.map((v, i) => `${(i * step).toFixed(1)},${(h - 2 - (v / max) * (h - 4)).toFixed(1)}`).join(" ");
  return <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} className="shrink-0 text-primary" aria-label="近 8 周热度">
    <polyline points={points} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" />
    {values.length > 0 && <circle cx={(values.length - 1) * step} cy={h - 2 - (values[values.length - 1] / max) * (h - 4)} r="2" fill="currentColor" />}
  </svg>;
}

function HotDocsTab({ goSearch, openDoc }: { goSearch: (q: string) => void; openDoc: (m: string, p: string) => void }) {
  const cfg = useKp("config_get");
  const mounts: Json[] = cfg.data?.config?.mounts || [];
  const [days, setDays] = useState<number | null>(30);
  const [mount, setMount] = useState("");
  const [includeConsole, setIncludeConsole] = useState(false);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [coldMount, setColdMount] = useState<string | null>(null);
  const args = { days, mount_id: mount || undefined, exclude_hosts: includeConsole ? ["test"] : undefined, limit: 200 };
  const { data, error, loading, reload } = useKp("usage", args, [days, mount, includeConsole]);
  if (error) return <ErrorBox error={error} retry={reload} />;
  if (!data) return <Loading />;
  const items: Json[] = data.items;
  const max = items[0]?.score || 1;
  const t = data.totals;
  return <div className="space-y-4" data-testid="kb-hot">
    <Section title="热门文档" hint={data.formula} actions={<>
      <select className="rounded-lg border bg-background px-2 py-1.5 text-xs" value={days ?? "all"} onChange={(e) => setDays(e.target.value === "all" ? null : Number(e.target.value))}>
        <option value={7}>近 7 天</option><option value={30}>近 30 天</option><option value={90}>近 90 天</option><option value="all">全部</option>
      </select>
      <select className="rounded-lg border bg-background px-2 py-1.5 text-xs" value={mount} onChange={(e) => setMount(e.target.value)}>
        <option value="">全部挂载点</option>{mounts.map((m) => <option key={m.id} value={m.id}>{m.name}</option>)}
      </select>
      <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={includeConsole} onChange={(e) => setIncludeConsole(e.target.checked)} />包含网页调试</label>
      <ActionButton variant="outline" size="sm" onAction={reload}>刷新</ActionButton>
    </>}>
      <div className="flex flex-wrap gap-3 text-[11px] text-muted-foreground">
        {Object.entries(PART_STYLE).map(([k, v]) => <span key={k} className="flex items-center gap-1"><span className={`inline-block h-2 w-3 rounded-sm ${v.cls}`} />{v.label} ×{data.weights[k]}</span>)}
        <span>· 统计来源：{Object.entries(data.hosts).map(([h, n]) => `${h} ${n}`).join("、") || "无"}（已排除 {data.excluded_hosts.join("、")}）</span>
      </div>
    </Section>
    <section className="grid gap-3 md:grid-cols-5">
      <Stat label="检索次数" value={t.searches} />
      <Stat label="读取全文次数" value={t.reads} />
      <Stat label="被用到的文档" value={`${t.used_docs} / ${t.indexed_docs}`} hint={t.coverage == null ? undefined : `覆盖率 ${Math.round(t.coverage * 100)}%`} />
      <Stat label="冷门文档（窗口内零使用）" value={t.indexed_docs - t.used_docs} tone={t.indexed_docs && t.used_docs / t.indexed_docs < 0.2 ? "warn" : undefined} />
      <Stat label="读取率" value={t.searches ? `${Math.round((100 * t.reads) / t.searches)}%` : "—"} hint="读取 ÷ 检索：检索结果是否值得点开" />
    </section>
    <section className="grid gap-3 md:grid-cols-3">
      {data.by_mount.map((m: Json) => <div key={m.id} className="rounded-xl border bg-card p-4">
        <div className="flex items-center justify-between text-sm font-semibold"><span>{m.name}</span><span className="tabular-nums">{m.score}</span></div>
        <div className="mt-1 text-xs text-muted-foreground">用到 {m.used} / {m.indexed} 篇 · 冷门 {m.cold} 篇</div>
        <div className="mt-2 h-1.5 overflow-hidden rounded bg-muted"><div className="h-full bg-primary" style={{ width: `${m.indexed ? (100 * m.used) / m.indexed : 0}%` }} /></div>
        {m.cold > 0 && <button type="button" className="mt-2 text-xs text-primary hover:underline" onClick={() => setColdMount(m.id)}>查看冷门文档</button>}
      </div>)}
    </section>
    <Section title={`排行（${data.total_items} 篇有使用记录）`} hint="点一行展开：触发它的查询、各宿主次数、首次 / 最近使用。">
      {loading && <div className="mb-2 text-xs text-muted-foreground">更新中…</div>}
      {items.length ? <div className="overflow-x-auto"><table className="w-full min-w-[860px] text-sm">
        <thead><tr className="text-left text-xs text-muted-foreground"><th className="w-10 py-1">#</th><th>文档</th><th className="w-48">热度构成</th><th>命中</th><th>首位</th><th>平均名次</th><th>读取</th><th>近 8 周</th><th>最近使用</th></tr></thead>
        <tbody>{items.map((it) => { const key = `${it.mount}:${it.path}`; const open = expanded === key; return [
          <tr key={key} className={`cursor-pointer border-t align-top hover:bg-accent/40 ${open ? "bg-accent/30" : ""}`} onClick={() => setExpanded(open ? null : key)}>
            <td className="py-2 font-semibold tabular-nums">{it.rank <= 3 ? ["🥇", "🥈", "🥉"][it.rank - 1] : it.rank}</td>
            <td className="max-w-[22rem] py-2"><div className="truncate font-medium">{it.title}</div>
              <div className="mt-0.5 flex flex-wrap items-center gap-1 text-[11px] text-muted-foreground"><Badge tone="info">{it.mount}</Badge>{it.type && <Badge>{it.type}</Badge>}{!it.indexed && <Badge tone="bad">已不在索引</Badge>}<span className="truncate">{it.path}</span></div></td>
            <td className="py-2"><div className="flex items-center gap-2"><span className="w-8 text-right font-semibold tabular-nums">{it.score}</span><div className="flex-1"><ScoreBar parts={it.parts} max={max} /></div></div></td>
            <td className="py-2 tabular-nums">{it.hits}</td><td className="py-2 tabular-nums">{it.top1}</td>
            <td className="py-2 tabular-nums">{it.avg_rank ?? "—"}</td><td className="py-2 tabular-nums">{it.reads}</td>
            <td className="py-2"><Sparkline values={it.weekly} /></td>
            <td className="whitespace-nowrap py-2 text-xs text-muted-foreground">{fmtTime(it.last_at)}</td>
          </tr>,
          open && <tr key={`${key}-detail`} className="border-t bg-muted/30"><td /><td colSpan={8} className="py-3">
            <div className="grid gap-4 md:grid-cols-3">
              <div><div className="mb-1 text-xs font-semibold text-muted-foreground">触发它的查询（{it.distinct_queries} 种）</div>
                {it.top_queries.length ? <ul className="space-y-1 text-xs">{it.top_queries.map((q: Json) => <li key={q.query} className="flex justify-between gap-2"><button type="button" className="truncate text-left text-primary hover:underline" onClick={(e) => { e.stopPropagation(); goSearch(q.query); }}>{q.query}</button><span>{q.count}</span></li>)}</ul> : <p className="text-xs text-muted-foreground">只有读取记录，或查询原文未记录</p>}</div>
              <div><div className="mb-1 text-xs font-semibold text-muted-foreground">按宿主</div>
                <div className="flex flex-wrap gap-1">{Object.entries(it.hosts).map(([h, n]) => <Badge key={h}>{h} {String(n)}</Badge>)}</div>
                <div className="mt-2 text-xs text-muted-foreground">读取率 {it.read_rate == null ? "—" : `${Math.round(it.read_rate * 100)}%`}（命中后被点开读全文的比例）</div></div>
              <div className="space-y-1 text-xs"><div className="font-semibold text-muted-foreground">时间</div>
                <div>首次 {fmtTime(it.first_at)}</div><div>最近 {fmtTime(it.last_at)}</div>
                <div className="flex flex-wrap gap-2 pt-1">
                  <button type="button" className={btnCls} onClick={(e) => { e.stopPropagation(); openDoc(it.mount, it.path); }}>打开文档</button>
                  {it.kb_id && <button type="button" className={btnCls} onClick={(e) => { e.stopPropagation(); copyText(it.kb_id, "已复制 kb_id"); }}>复制 kb_id</button>}
                </div></div>
            </div>
          </td></tr>,
        ]; })}</tbody></table></div> : <Empty>这个时间窗内还没有 Agent 检索或读取知识库。Agent 通过 kb_search / kb_read 使用后，这里会按热度排行。</Empty>}
    </Section>
    {coldMount && <Modal wide title={`冷门文档 · ${data.by_mount.find((m: Json) => m.id === coldMount)?.name}（${(data.cold[coldMount] || []).length} 篇）`} onClose={() => setColdMount(null)}>
      <p className="mb-3 text-sm text-muted-foreground">冷门不等于没用：可能是新文档、Agent 还没遇到相关任务，或检索没把它排上来。可以拿它要回答的典型问题去搜索页试一试，排不上来就加进黄金题集。</p>
      <ul className="max-h-[55vh] space-y-1 overflow-y-auto text-sm">{(data.cold[coldMount] || []).map((c: Json) => <li key={c.path} className="flex items-center justify-between gap-2">
        <button type="button" className="min-w-0 truncate text-left text-primary hover:underline" onClick={() => { setColdMount(null); openDoc(coldMount, c.path); }}>{c.title}</button>
        <span className="flex shrink-0 gap-1">{c.type && <Badge>{c.type}</Badge>}{c.status && <Badge>{c.status}</Badge>}</span></li>)}</ul>
    </Modal>}
  </div>;
}

// ---------------------------------------------------------------- 2 浏览

function BrowseTab({ seed }: { seed: BrowseSeed | null }) {
  const cfg = useKp("config_get");
  const mounts: Json[] = cfg.data?.config?.mounts || [];
  const [mount, setMount] = useState<string>(seed?.mount || "");
  const [filters, setFilters] = useState({ type: seed?.type || "", status: seed?.status || "", q: seed?.q || "" });
  const [selected, setSelected] = useState<string | null>(seed?.path || null);
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const [order, setOrder] = useState<"folder" | "recent">("folder");
  useEffect(() => { if (!mount && mounts.length) setMount(mounts.find((m) => m.role === "primary")?.id || mounts[0].id); }, [mounts, mount]);
  useEffect(() => { if (seed?.path) { setMount(seed.mount || mount); setSelected(seed.path); } }, [seed]); // eslint-disable-line react-hooks/exhaustive-deps
  const list = useKp("browse", { mount_id: mount || undefined, type: filters.type || undefined, status: filters.status || undefined, q: filters.q || undefined }, [mount]);
  const groups = useMemo(() => {
    const out: Record<string, Json[]> = {};
    const docs: Json[] = list.data?.docs || [];
    if (order === "recent") return { "最近修改在前（按 Git 提交）": [...docs].sort((a, b) => String(b.changed_at || "").localeCompare(String(a.changed_at || "")) || String(a.path).localeCompare(String(b.path))) };
    for (const d of docs) { const top = d.path.includes("/") ? d.path.split("/")[0] : "(根目录)"; (out[top] ||= []).push(d); }
    return out;
  }, [list.data, order]);

  return <div className="grid gap-4 xl:grid-cols-[22rem_minmax(0,1fr)]">
    <Section title="文档" hint={list.data ? `${list.data.docs.length} 篇` : undefined}>
      <div className="space-y-2">
        <select className={inputCls} value={mount} onChange={(e) => { setMount(e.target.value); setSelected(null); }}>
          {mounts.map((m) => <option key={m.id} value={m.id}>{m.name}{m.role === "primary" ? "（主库）" : "（只读参考）"}</option>)}
        </select>
        <input className={inputCls} placeholder="按文件名、路径或标题过滤" value={filters.q} onChange={(e) => setFilters({ ...filters, q: e.target.value })} />
        <div className="flex gap-1 text-xs">{([["folder", "按目录"], ["recent", "最近修改"]] as const).map(([k, l]) => <button key={k} type="button" onClick={() => setOrder(k)}
          className={`flex-1 rounded-md border px-2 py-1 ${order === k ? "bg-primary text-primary-foreground" : "hover:bg-accent"}`}>{l}</button>)}</div>
        <div className="grid grid-cols-2 gap-2">
          <select className={inputCls} value={filters.type} onChange={(e) => setFilters({ ...filters, type: e.target.value })}>
            <option value="">全部 type</option>{Object.keys(list.data?.facets?.type || {}).filter((k) => k !== "(无)").map((k) => <option key={k} value={k}>{k}</option>)}
          </select>
          <select className={inputCls} value={filters.status} onChange={(e) => setFilters({ ...filters, status: e.target.value })}>
            <option value="">全部 status</option>{Object.keys(list.data?.facets?.status || {}).filter((k) => k !== "(无)").map((k) => <option key={k} value={k}>{k}</option>)}
          </select>
        </div>
      </div>
      <div className="mt-3 max-h-[60vh] overflow-y-auto text-sm">
        {list.loading && !list.data ? <Loading /> : list.error ? <ErrorBox error={list.error} /> : Object.entries(groups).map(([g, docs]) => <div key={g} className="mb-1">
          <button type="button" onClick={() => setOpen({ ...open, [g]: !(open[g] ?? true) })} className="flex w-full items-center justify-between rounded px-2 py-1 text-xs font-semibold text-muted-foreground hover:bg-accent">
            <span>{(open[g] ?? true) ? "▾" : "▸"} {g}</span><span>{docs.length}</span></button>
          {(open[g] ?? true) && docs.map((d) => <button key={d.path} type="button" onClick={() => setSelected(d.path)}
            className={`flex w-full items-start gap-2 rounded px-2 py-1.5 pl-5 text-left ${selected === d.path ? "bg-primary/10 text-primary" : "hover:bg-accent"}`}>
            <span className="min-w-0 flex-1">
              <span className="block truncate">{d.title || d.path}</span>
              <span className="block truncate font-mono text-[10px] text-muted-foreground" title={d.path}>{d.path}{d.added_at ? ` · 上架 ${d.added_at}` : d.changed_at ? ` · 改于 ${d.changed_at}` : ""}</span>
            </span>
            <span className="flex shrink-0 flex-col items-end gap-0.5">
              {d.added_at && <Badge tone="info">新上架</Badge>}
              {d.readonly && <Badge>只读</Badge>}{d.status && <Badge tone={d.status === "active" ? "ok" : d.status === "draft" ? "warn" : undefined}>{d.status}</Badge>}
            </span>
          </button>)}
        </div>)}
      </div>
    </Section>
    {selected ? <DocViewer mount={mount} path={selected} onNavigate={setSelected} /> : <Empty>从左侧选择一篇文档</Empty>}
  </div>;
}

function LocateButton({ mount, path }: { mount: string; path: string }) {
  const nav = useNav();
  return <button type="button" className={btnCls} onClick={() => nav.locate(mount, path)}>在知识图谱中定位</button>;
}

function DocViewer({ mount, path, onNavigate }: { mount: string; path: string; onNavigate: (p: string) => void }) {
  const { data, error, loading, reload } = useKp("doc", { path, mount_id: mount }, [path, mount]);
  const [version, setVersion] = useState<Json | null>(null);
  const names = useKp("browse", { mount_id: mount }, [mount]);
  const resolve = (name: string) => (names.data?.docs || []).find((d: Json) => d.path.split("/").pop()?.replace(/\.md$/, "") === name)?.path;
  if (loading && !data) return <Section title={path}><Loading /></Section>;
  if (error || data?.status !== "ok") return <Section title={path}><ErrorBox error={error || data?.status} retry={reload} /></Section>;
  const fm = data.frontmatter || {};
  return <div className="space-y-4">
    <Section title={<span className="break-all">{path}</span>} actions={<>
      <a className={btnCls} href={data.obsidian_uri}>在 Obsidian 中打开</a>
      {data.kb_id && <button type="button" className={btnCls} onClick={() => copyText(data.kb_id, "已复制 kb_id")}>复制 kb_id</button>}
      <button type="button" className={btnCls} onClick={() => copyText(data.abs_path, "已复制路径")}>复制路径</button>
      <ActionButton variant="outline" size="sm" onAction={async () => { await kpPost("reveal", { path, mount_id: mount }); }}>在 Finder 中显示</ActionButton>
      <LocateButton mount={mount} path={path} />
    </>}>
      <div className="grid gap-2 text-xs md:grid-cols-4">
        <div className="rounded-lg border p-2"><div className="text-muted-foreground">kb_id</div><div className="mt-1 font-mono">{fm.id || "—"}</div></div>
        <div className="rounded-lg border p-2"><div className="text-muted-foreground">type / status</div><div className="mt-1">{fm.type || "—"} / {fm.status || "—"}</div></div>
        <div className="rounded-lg border p-2"><div className="text-muted-foreground">当前提交</div><div className="mt-1 font-mono">{data.commit ? <CommitLink mount={mount} commit={data.commit} /> : "未提交"}</div></div>
        <div className="rounded-lg border p-2"><div className="text-muted-foreground">保护</div><div className="mt-1">{data.readonly ? (data.locked ? "只读原文 · 已上锁" : "只读原文 · ⚠ 未上锁") : "可编辑（经审核）"}</div></div>
      </div>
      <div className="mt-2 break-all font-mono text-[11px] text-muted-foreground">完整路径：{data.abs_path}</div>
      {Array.isArray(fm.sources) && fm.sources.length > 0 && <details className="mt-1 text-xs text-muted-foreground">
        <summary className="cursor-pointer select-none">来源 {fm.sources.length} 条（点开查看）</summary>
        <ul className="mt-1 max-h-56 list-disc space-y-0.5 overflow-y-auto pl-5">{fm.sources.map((src: string, i: number) => <li key={i} className="break-all">{String(src)}</li>)}</ul>
      </details>}
    </Section>
    <section className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_18rem]">
      <section className="rounded-xl border bg-card p-6"><Markdown text={data.body} onWikiLink={(name) => { const target = resolve(name.split("/").pop()?.replace(/\.md$/, "") || name); if (target) onNavigate(target); else toast.error(`找不到「${name}」，可能是断链`); }} /></section>
      <div className="space-y-4">
        <Section title={`反向链接（${data.backlinks.length}）`}>{data.backlinks.length ? <ul className="space-y-1 text-xs">{data.backlinks.map((b: string) => <li key={b}><button type="button" className="text-left text-primary hover:underline" onClick={() => onNavigate(b)}>{b}</button></li>)}</ul> : <p className="text-xs text-muted-foreground">没有文档链接到这里</p>}</Section>
        <Section title={`正向链接（${data.outlinks.length}）`}>{data.outlinks.length ? <ul className="space-y-1 text-xs">{data.outlinks.map((o: string) => { const target = resolve(o); return <li key={o}>{target ? <button type="button" className="text-left text-primary hover:underline" onClick={() => onNavigate(target)}>{o}</button> : <span className="text-red-600">{o}（断链）</span>}</li>; })}</ul> : <p className="text-xs text-muted-foreground">无</p>}</Section>
        <Section title="被 kb_id 引用">{(data.kb_referenced_by_full || []).length ? <ul className="space-y-1 text-xs">{data.kb_referenced_by_full.map((r: Json) => <li key={`${r.mount}:${r.path}`}><DocLink mount={r.mount} path={r.path} /></li>)}</ul> : <p className="text-xs text-muted-foreground">无</p>}</Section>
        <Section title="Git 历史">{data.history.length ? <ul className="space-y-2 text-xs">{data.history.map((h: Json) => <li key={h.commit} className="rounded border p-2">
          <div className="flex items-center justify-between gap-2"><CommitLink mount={mount} commit={h.commit} /><button type="button" className="text-primary hover:underline" onClick={async () => setVersion(await kpGet("doc_at", { path, commit: h.commit, mount_id: mount }))}>查看此版本</button></div>
          <div className="mt-1 text-muted-foreground">{h.at} · {h.author}</div><div className="mt-1">{h.message}</div></li>)}</ul> : <p className="text-xs text-muted-foreground">尚未提交</p>}</Section>
      </div>
    </section>
    {version && <Modal wide title={`${path} @ ${version.commit}`} onClose={() => setVersion(null)}>
      <h4 className="mb-2 text-xs font-semibold text-muted-foreground">本次提交的改动</h4>
      <pre className="max-h-72 overflow-auto rounded-lg bg-muted p-3 text-xs">{version.diff || "（无差异）"}</pre>
      <h4 className="mb-2 mt-4 text-xs font-semibold text-muted-foreground">该版本全文</h4>
      <div className="rounded-lg border p-4"><Markdown text={version.content} /></div>
    </Modal>}
  </div>;
}

// ---------------------------------------------------------------- 3 搜索

function SearchTab({ seed, openDoc }: { seed: string; openDoc: (m: string, p: string) => void }) {
  const cfg = useKp("config_get");
  const mounts: Json[] = cfg.data?.config?.mounts || [];
  const [query, setQuery] = useState(seed);
  const [mode, setMode] = useState("hybrid");
  const [selMounts, setSelMounts] = useState<string[]>([]);
  const [type, setType] = useState("");
  const [limit, setLimit] = useState(8);
  const [compare, setCompare] = useState(false);
  const [result, setResult] = useState<Json | null>(null);
  const [qmd, setQmd] = useState<Json | null>(null);
  const [error, setError] = useState<string | null>(null);
  const run = useCallback(async (q = query) => {
    if (!q.trim()) return;
    setError(null);
    try {
      const args = { query: q, mode, limit, mounts: selMounts.length ? selMounts : undefined, type: type || undefined, host: "console" };
      const [r, c] = await Promise.all([kpGet("search", args), compare ? kpGet("qmd_compare", { query: q, limit }) : Promise.resolve(null)]);
      setResult(r); setQmd(c);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); throw e; }
  }, [query, mode, limit, selMounts, type, compare]);
  useEffect(() => { if (seed) { setQuery(seed); void run(seed).catch(() => undefined); } }, [seed]); // eslint-disable-line react-hooks/exhaustive-deps
  return <div className="space-y-4">
    <Section title="检索调试台" hint="直接输入中文整句，不需要空格拆词。与 Agent 调用 kb_search 走同一条代码路径。">
      <form className="flex flex-col gap-2 md:flex-row" onSubmit={(e) => { e.preventDefault(); void run().catch(() => undefined); }}>
        <input className={inputCls} value={query} onChange={(e) => setQuery(e.target.value)} placeholder="例如：防止经验库退化的方法有哪些" data-testid="kb-search-input" />
        <ActionButton type="submit" onAction={() => run()} className="shrink-0" pendingLabel="检索中" successLabel="完成">检索</ActionButton>
      </form>
      <div className="mt-3 flex flex-wrap items-center gap-3 text-xs">
        <label className="flex items-center gap-1">模式<select className="rounded border bg-background px-2 py-1" value={mode} onChange={(e) => setMode(e.target.value)}><option value="hybrid">混合</option><option value="lexical">只用词法</option><option value="vector">只用向量</option></select></label>
        <label className="flex items-center gap-1">type<input className="w-24 rounded border bg-background px-2 py-1" value={type} onChange={(e) => setType(e.target.value)} placeholder="全部" /></label>
        <label className="flex items-center gap-1">条数<input type="number" min={1} max={30} className="w-16 rounded border bg-background px-2 py-1" value={limit} onChange={(e) => setLimit(Number(e.target.value) || 8)} /></label>
        {mounts.map((m) => <label key={m.id} className="flex items-center gap-1"><input type="checkbox" checked={!selMounts.length || selMounts.includes(m.id)} onChange={(e) => {
          const all = mounts.map((x) => x.id); const cur = selMounts.length ? selMounts : all;
          const next = e.target.checked ? [...cur, m.id] : cur.filter((x) => x !== m.id); setSelMounts(next.length === all.length ? [] : next);
        }} />{m.name}</label>)}
        <label className="flex items-center gap-1"><input type="checkbox" checked={compare} onChange={(e) => setCompare(e.target.checked)} />并排对比 qmd</label>
      </div>
    </Section>
    {error && <ErrorBox error={error} />}
    {result && <div className={`grid gap-4 ${qmd ? "xl:grid-cols-2" : ""}`}>
      <Section title={`EP 内置后端 · ${result.returned} 条`} hint={`${result.latency_ms} ms · ${result.tokens} tokens · 词法 ${result.retrieval.lexical} · 向量 ${result.retrieval.vector} · 查询词 ${result.query_terms.slice(0, 12).join(" ")}`}>
        {result.items.length ? <ol className="space-y-3">{result.items.map((it: Json, i: number) => <li key={`${it.path}-${it.chunk_index}`} className="rounded-lg border p-3">
          <div className="flex flex-wrap items-center gap-2 text-xs"><span className="font-semibold">#{i + 1}</span><Badge tone="info">{it.mount}</Badge>{it.tier && it.tier !== "active" && <Badge tone={it.tier === "unknown" ? undefined : "warn"}>{({ draft: "草稿", archive: "原始材料", hidden: "已过期", unknown: "未标状态" } as Json)[it.tier] ?? it.tier}</Badge>}
            <button type="button" className="min-w-0 truncate text-left font-medium text-primary hover:underline" onClick={() => openDoc(it.mount, it.path)}>{it.path}</button>
            {it.kb_id && <code className="text-muted-foreground">{it.kb_id}</code>}{it.commit && <code className="text-muted-foreground">@{it.commit}</code>}</div>
          {it.heading && <div className="mt-1 text-xs text-muted-foreground">§ {it.heading}</div>}
          <p className="mt-2 line-clamp-4 whitespace-pre-wrap text-sm">{it.text}</p>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
            <span>融合 {it.scores.fused}</span><span>词法 {it.scores.lexical}</span><span>向量 {it.scores.vector}</span><span>{it.tokens} tokens</span>
            {it.matched_terms.length > 0 && <span>命中：{it.matched_terms.slice(0, 10).join(" ")}</span>}
            <ActionButton variant="ghost" size="sm" className="h-6 px-2 text-[11px]" successLabel="已加入回归集" onAction={async () => { await kpPost("golden_save", { query: result.query, expect: [{ mount: it.mount, path: it.path }], note: "from search tab" }); }}>保存为回归用例</ActionButton>
          </div>
        </li>)}</ol> : <Empty>没有结果。这条查询会计入“内容缺口”。</Empty>}
      </Section>
      {qmd && <Section title={`qmd 对比 · ${qmd.items?.length ?? 0} 条`} hint={`${qmd.backend || ""} ${qmd.latency_ms ? `· ${qmd.latency_ms} ms` : ""} · ${qmd.status}`}>
        {qmd.items?.length ? <ol className="space-y-3">{qmd.items.map((it: Json, i: number) => <li key={`${it.path}-${i}`} className="rounded-lg border p-3 text-sm">
          <div className="text-xs"><span className="font-semibold">#{i + 1}</span> {it.path} <span className="text-muted-foreground">score {it.score}</span></div>
          <p className="mt-2 line-clamp-4 whitespace-pre-wrap text-xs text-muted-foreground">{it.snippet}</p></li>)}</ol> : <Empty>qmd 无结果（qmd 按空格分词，中文整句常常查不到）</Empty>}
      </Section>}
    </div>}
  </div>;
}

// ---------------------------------------------------------------- 4 审核

const pretty = (v: unknown) => v == null ? "（无）" : typeof v === "string" ? v : JSON.stringify(v, null, 2);

function ProposalDetail({ it }: { it: Json }) {
  const d: Json = it.detail || {};
  const [tab, setTab] = useState<string>(d.explain ? "explain" : "impact");
  const tabs: [string, string][] = [["explain", "采纳前讲解"], ["impact", "系统核对的影响"], ["raw", it.diff ? "原文差异" : "原文"]];
  return <div className="mt-2 rounded-lg border bg-background" data-testid="kb-proposal-detail">
    <div className="flex gap-1 border-b p-1 text-xs">{tabs.map(([k, l]) => <button key={k} type="button" onClick={() => setTab(k)}
      className={`rounded px-2 py-1 ${tab === k ? "bg-muted font-medium" : "text-muted-foreground hover:text-foreground"}`}>{l}{k === "explain" && !d.explain ? "（未写）" : ""}</button>)}</div>
    <div className="space-y-3 p-3 text-sm">
      {tab === "explain" && (d.explain
        ? <><p className="text-xs text-muted-foreground">由提案的 AI 按《高吸收讲解协议》撰写，帮你理解采纳后会有什么不同。措辞可能偏乐观：具体改了什么，以「系统核对的影响」为准。</p><Markdown text={d.explain} /></>
        : <Empty>提案人没有写讲解（普通提案可选；控制面和配置类提案必填）。请看「系统核对的影响」。</Empty>)}
      {tab === "impact" && <>
        <div><span className="text-xs text-muted-foreground">这是什么：</span>{d.kind_label && <Badge tone="info">{d.kind_label}</Badge>} {d.what}</div>
        {d.error && <div className="rounded border border-red-200 bg-red-50 p-2 text-xs text-red-700">推演失败：{d.error}</div>}
        {d.rationale && <div><div className="text-xs text-muted-foreground">为什么改（提案理由）</div><p className="whitespace-pre-wrap">{d.rationale}</p></div>}
        {d.impact?.length > 0 && <div><div className="text-xs text-muted-foreground">采纳后会影响什么（系统确定性计算，不依赖 AI 措辞）</div>
          <ul className="mt-1 list-disc space-y-1 pl-5">{d.impact.map((x: string) => <li key={x}>{x}</li>)}</ul></div>}
        {d.entries?.length > 0 && <div><div className="text-xs text-muted-foreground">逐条变化（{d.entries.length} 条）：左边是现在，右边是采纳后</div>
          {d.entries.map((e: Json) => <div key={e.id} className="mt-2 rounded border p-2"><div className="text-xs"><Badge>{e.id}</Badge> {e.change}</div>
            <div className="mt-1 grid gap-2 md:grid-cols-2"><pre className="whitespace-pre-wrap rounded bg-red-50 p-2 text-xs dark:bg-red-950/30">{e.before ?? "（无）"}</pre>
              <pre className="whitespace-pre-wrap rounded bg-emerald-50 p-2 text-xs dark:bg-emerald-950/30">{e.after ?? "（移入文末“历史”区，原文保留）"}</pre></div></div>)}</div>}
        {d.config?.length > 0 && <div><div className="text-xs text-muted-foreground">配置逐项变化（{d.config.length} 项）</div>
          {d.config.map((c: Json, i: number) => <div key={i} className="mt-2 rounded border p-2"><div className="font-medium">{c.label}</div><p className="text-xs text-muted-foreground">{c.effect}</p>
            <div className="mt-1 grid gap-2 md:grid-cols-2"><div><div className="text-[11px] text-muted-foreground">现在</div><pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded bg-red-50 p-2 text-xs dark:bg-red-950/30">{pretty(c.before)}</pre></div>
              <div><div className="text-[11px] text-muted-foreground">采纳后</div><pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded bg-emerald-50 p-2 text-xs dark:bg-emerald-950/30">{pretty(c.after)}</pre></div></div></div>)}</div>}
        {d.evidence?.length > 0 && <div><div className="text-xs text-muted-foreground">依据</div><ul className="mt-1 list-disc pl-5 text-xs">{d.evidence.map((x: string) => <li key={x}>{x}</li>)}</ul></div>}
      </>}
      {tab === "raw" && (it.diff ? <pre className="max-h-96 overflow-auto rounded bg-muted p-2 text-xs">{it.diff}</pre> : <Markdown text={it.preview} />)}
    </div>
  </div>;
}

function ReviewTab({ onChanged }: { onChanged: () => void }) {
  const { data, error, loading, reload } = useKp("review_list");
  const cfg = useKp("config_get");
  const primary = (cfg.data?.config?.mounts || []).find((m: Json) => m.role === "primary");
  const reviewMount = primary?.id || "";
  const [rejecting, setRejecting] = useState<Json | null>(null);
  const [reason, setReason] = useState("");
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [rejectQuery, setRejectQuery] = useState("");
  const [epForm, setEpForm] = useState({ title: "", body: "", sources: "" });
  const after = async () => { await reload(); onChanged(); notifyKbPendingChanged(); };
  const poll = useKbPending();
  const shown = new Set((data?.inbox || []).map((x: Json) => x.name));
  const fresh = (poll.data?.items || []).filter((x) => !shown.has(x.name));
  const act = async (action: string, args: Json, success: string) => {
    try { const r = await kpPost(action, args); toast.success(success + (r.commit ? `（提交 ${r.commit}）` : "")); await after(); }
    catch (e) { toast.error(e instanceof Error ? e.message.slice(0, 400) : String(e)); throw e; }
  };
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const inbox: Json[] = data.inbox;
  const rejected: Json[] = data.rejected.filter((r: Json) => !rejectQuery || `${r.name}${r.reason}`.includes(rejectQuery));
  return <div className="space-y-4">
    {fresh.length > 0 && <button type="button" onClick={() => void reload()} data-testid="kb-review-fresh"
      className="w-full rounded-xl border border-amber-300 bg-amber-50 px-4 py-3 text-left text-sm text-amber-900 hover:bg-amber-100">
      有 {fresh.length} 条新提案被拦下未生效：{fresh.slice(0, 3).map((x) => `「${x.title}」`).join("、")}{fresh.length > 3 ? " 等" : ""} —— 点这里载入
    </button>}
    <div className="text-right text-[11px] text-muted-foreground">每 {KB_PENDING_INTERVAL_MS / 1000} 秒自动检查新提案{poll.checkedAt ? `，上次 ${epLocaleTimeString(poll.checkedAt, "zh-CN", { hour12: false })}` : ""}</div>
    <Section title={`被拦下未生效的提案（${inbox.length}）`} hint="所有提案（含改说明书、RSI 通则、配置与黄金题的）默认自动生效，不需要你审核。留在这里的只有被安全检查拦下的，和撤销过的提案；不处理也不影响其他提案。展开可看 AI 写的采纳前讲解、系统核对的影响和原文差异。"
      actions={<ActionButton variant="outline" size="sm" onAction={reload}>刷新</ActionButton>}>
      {inbox.length ? <div className="space-y-3">{inbox.map((it) => <div key={it.path} className="rounded-lg border p-3" data-testid="kb-review-item">
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone="info">{it.host}</Badge><span className="font-medium">{it.title}</span>
          <span className="text-xs text-muted-foreground">{it.name} · {it.age_days} 天前</span>
          {it.deferred_until && <Badge tone="warn">延后至 {it.deferred_until}</Badge>}
          {it.age_days > 7 && <Badge tone="warn">积压</Badge>}
          {it.held && <Badge>已撤回，不再自动生效</Badge>}
        </div>
        {it.blocked_reason && <div className="mt-2 rounded border border-red-200 bg-red-50 p-2 text-xs text-red-700">自动生效被拦下：{it.blocked_reason}</div>}
        {it.mode === "config" ? <div className="mt-1 text-xs"><Badge tone="warn">配置变更</Badge> <span className="text-muted-foreground">{it.detail?.what}。默认自动生效，24 小时内可撤销（配置与黄金题还原到生效前）；留在这里说明被安全检查拦下。</span></div>
          : it.mode === "merge"
          ? <div className="mt-1 text-xs"><Badge tone="info">融合修订</Badge> <span className="text-muted-foreground">采纳后用这份修订稿替换 <b>{it.merge_into}</b> 的正文（保留原 kb_id，来源取并集，24 小时内可撤销）。展开可看与原文的差异。</span></div>
          : <div className="mt-1 text-xs text-muted-foreground"><Badge>新建</Badge> 采纳后位置：{it.accept_target}{it.target_exists && <span className="text-red-600">（已存在同名文档，需先在 Obsidian 合并）</span>}</div>}
        {it.merge_error && <div className="mt-1 text-xs text-red-600">融合目标找不到：{it.merge_error}</div>}
        {it.similar_rejected.length > 0 && <div className="mt-2 rounded border border-amber-200 bg-amber-50 p-2 text-xs text-amber-800">⚠ 与已拒提案相似：{it.similar_rejected.map((s: Json) => `${s.path}（${Math.round(s.similarity * 100)}%）`).join("、")}</div>}
        {it.similar_wiki.length > 0 && <div className="mt-1 rounded border border-blue-200 bg-blue-50 p-2 text-xs text-blue-800">与已有正文相似：{it.similar_wiki.map((s: Json) => `${s.path}（${Math.round(s.similarity * 100)}%）`).join("、")}</div>}
        <button type="button" className="mt-2 text-xs text-primary hover:underline" onClick={() => setExpanded({ ...expanded, [it.path]: !expanded[it.path] })}>{expanded[it.path] ? "收起详情" : "展开详情：讲解、影响、原文"}</button>
        {expanded[it.path] && <ProposalDetail it={it} />}
        <div className="mt-3 flex flex-wrap gap-2">
          <ActionButton size="sm" disabled={it.target_exists || Boolean(it.merge_error)} successLabel="已采纳" onAction={() => act("review_accept", { path: it.path }, it.mode === "config" ? "配置变更已生效" : it.mode === "merge" ? `已融合进 ${it.merge_into}` : "已采纳并移入 wiki/")}>{it.mode === "config" ? "采纳配置变更" : it.mode === "merge" ? "采纳并融合" : "采纳"}</ActionButton>
          <button type="button" className={btnCls} onClick={() => { setRejecting(it); setReason(""); }}>拒绝…</button>
          <ActionButton variant="outline" size="sm" successLabel="已延后" onAction={() => act("review_defer", { path: it.path, days: 7 }, "已延后 7 天")}>延后 7 天</ActionButton>
          {primary && <a className={btnCls} href={`obsidian://open?path=${encodeURIComponent(`${primary.path}/${it.path}`)}`}>在 Obsidian 编辑</a>}
        </div>
      </div>)}</div> : <Empty>没有被拦下的提案：Agent 的提案都已自动生效</Empty>}
    </Section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="最近生效（可撤销）" hint="自动生效和手动采纳的提交都在这里；24 小时内可一键撤销（git revert；自动复盘的修订 7 天），撤销过的提案不会再自动生效。">
        {data.recent_actions.length ? <ul className="space-y-2 text-sm">{data.recent_actions.map((r: Json) => <li key={r.commit} className="flex items-center justify-between gap-2 rounded border p-2">
          <div className="min-w-0"><CommitLink mount={reviewMount} commit={r.commit} /> <span className="text-xs text-muted-foreground">{fmtTime(r.at)}</span>{r.kind === "config" && <> <Badge tone="warn">配置</Badge></>}{r.auto_reflect && <> <Badge tone="info">自动复盘</Badge></>}<div className="truncate">{r.message}</div>
            {(r.explain || r.rationale) && <details className="mt-1 text-xs"><summary className="cursor-pointer text-primary">采纳时的讲解与理由</summary>
              <div className="mt-1 rounded border p-2">{r.explain ? <Markdown text={r.explain} /> : <p className="whitespace-pre-wrap">{r.rationale}</p>}</div></details>}</div>
          {r.undoable ? <ActionButton variant="outline" size="sm" successLabel="已撤销" onAction={() => act("review_undo", { commit: r.commit }, "已撤销")}>撤销</ActionButton> : <Badge>超出撤销窗口</Badge>}
        </li>)}</ul> : <Empty>还没有生效记录</Empty>}
      </Section>
      <Section title="体检待处理" hint="kb_lint 报出的错误和警告；需要人判断的部分在这里处理。">
        {data.lint ? (data.lint.fails.length + data.lint.warns.length ? <ul className="space-y-1 text-xs">{[...data.lint.fails, ...data.lint.warns].map((l: string) => <li key={l} className={l.includes("FAIL") ? "text-red-600" : "text-amber-700"}>{l}</li>)}</ul> : <Empty>体检全部通过</Empty>) : <Empty>主库没有 kb_lint.py</Empty>}
      </Section>
    </section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title={`已拒档案（${data.rejected.length}）`} actions={<input className="w-48 rounded border bg-background px-2 py-1 text-xs" placeholder="搜索名称或原因" value={rejectQuery} onChange={(e) => setRejectQuery(e.target.value)} />}>
        {rejected.length ? <ul className="max-h-80 space-y-2 overflow-y-auto text-sm">{rejected.map((r) => <li key={r.path} className="flex items-start justify-between gap-2 rounded border p-2">
          <div className="min-w-0"><div className="truncate">{r.name}</div><div className="text-xs text-muted-foreground">原因：{r.reason || "—"}</div></div>
          <ActionButton variant="outline" size="sm" successLabel="已移回" onAction={() => act("review_restore", { path: r.path }, "已移回 inbox 复议")}>复议</ActionButton></li>)}</ul> : <Empty>没有被拒的提案</Empty>}
      </Section>
      <Section title={`到期复核（${data.stale.length}）`} hint="frontmatter 里 stale_after 已到期的 wiki 文档；在 Obsidian 中确认后顺延日期或改 status。">
        {data.stale.length ? <ul className="space-y-1 text-sm">{data.stale.map((s: Json) => <li key={s.path} className="flex justify-between gap-2"><span className="truncate">{s.path}</span><Badge tone="warn">{s.stale_after}</Badge></li>)}</ul> : <Empty>没有到期文档（目前 wiki 尚未启用 stale_after 字段）</Empty>}
      </Section>
    </section>
    <Section title="EP 晋升候选 → inbox" hint="把 EP 中跨会话验证过的通用规律导入为 inbox/ep-*.md，和其他提案一样过安全检查后自动生效，24 小时内可撤销。">
      <div className="grid gap-2">
        <input className={inputCls} placeholder="标题" value={epForm.title} onChange={(e) => setEpForm({ ...epForm, title: e.target.value })} />
        <textarea className={`${inputCls} min-h-28`} placeholder="规律正文（建议附上适用条件、例外和来源）" value={epForm.body} onChange={(e) => setEpForm({ ...epForm, body: e.target.value })} />
        <input className={inputCls} placeholder="出处（EP 偏好 ID / 来源 ID，多个用逗号分隔）" value={epForm.sources} onChange={(e) => setEpForm({ ...epForm, sources: e.target.value })} />
        <div><ActionButton disabled={!epForm.title.trim() || epForm.body.trim().length < 10} successLabel="已导入" onAction={async () => {
          await act("propose", { title: epForm.title, body: epForm.body, host: "ep", sources: epForm.sources.split(/[,，]/).map((s) => s.trim()).filter(Boolean) }, "已导入为 EP 晋升候选");
          setEpForm({ title: "", body: "", sources: "" });
        }}>导入为候选</ActionButton></div>
      </div>
    </Section>
    {rejecting && <Modal title={`拒绝：${rejecting.title}`} onClose={() => setRejecting(null)}>
      <p className="mb-2 text-sm text-muted-foreground">写 1 句原因。之后 Agent 提新提案前会比对已拒档案，避免重复提出。</p>
      <textarea autoFocus className={`${inputCls} min-h-24`} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="例如：与 wiki/某篇已有文档 第 3 节重复" />
      <div className="mt-4 flex justify-end gap-2"><button type="button" className={btnCls} onClick={() => setRejecting(null)}>取消</button>
        <ActionButton variant="destructive" disabled={!reason.trim() && data.require_reject_reason} onAction={async () => { await act("review_reject", { path: rejecting.path, reason }, "已拒绝"); setRejecting(null); }}>确认拒绝</ActionButton></div>
    </Modal>}
  </div>;
}

// ---------------------------------------------------------------- 5 健康

function HealthTab() {
  const [data, setData] = useState<Json | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async (run = false) => {
    try { setData(run ? await kpPost("health", { run_commands: true }) : await kpGet("health")); setError(null); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); throw e; }
  }, []);
  useEffect(() => { void load().catch(() => undefined); }, [load]);
  if (error) return <ErrorBox error={error} retry={() => load()} />;
  if (!data) return <Loading />;
  return <div className="space-y-4">
    <Section title="护栏自检" hint="只运行确定性脚本，不调用模型、不花 Token。" actions={<ActionButton onAction={() => load(true)} pendingLabel="体检中" successLabel="体检完成">立即体检（含各库体检命令）</ActionButton>}>
      <div className="grid gap-3 md:grid-cols-3">{data.mounts.map((m: Json) => <div key={m.id} className="rounded-lg border p-3">
        <div className="mb-2 flex items-center gap-2 text-sm font-semibold"><Light light={!m.available ? "red" : m.checks.every((c: Json) => c.ok !== false) ? "green" : "orange"} />{m.name}<Badge>{m.role === "primary" ? "主库" : "参考库"}</Badge></div>
        {!m.available ? <p className="text-xs text-red-600">路径不可用</p> : <ul className="space-y-1 text-xs">{m.checks.map((c: Json) => <li key={c.label} className="flex items-center gap-2"><Check ok={c.ok} />{c.label}{c.detail && <span className="text-muted-foreground">（{c.detail}）</span>}</li>)}</ul>}
        {m.command && <details className="mt-2 text-xs"><summary className="cursor-pointer">{m.command.cmd} → 退出码 {m.command.exit}</summary><pre className="mt-1 max-h-48 overflow-auto rounded bg-muted p-2">{m.command.output}</pre></details>}
      </div>)}</div>
    </Section>
    <section className="grid gap-4 xl:grid-cols-3">
      <Section title="三工具全局入口" hint="防止知识库规则被其他工具改写覆盖">
        <ul className="space-y-1 text-xs">{data.global_entries.map((g: Json) => <li key={g.path} className="flex items-center gap-2"><Check ok={g.exists && g.has_marker} /><span className="break-all">{g.path}</span>{!g.exists && <Badge tone="bad">文件不存在</Badge>}</li>)}</ul>
      </Section>
      <Section title="备份">
        <ul className="space-y-1 text-xs">{data.backups.map((b: Json) => <li key={b.path} className="space-y-0.5"><div className="flex items-center gap-2"><Check ok={b.exists} /><span className="break-all">{b.path}</span></div>
          {b.exists && <div className="pl-6 text-muted-foreground">{b.files} 个文件 · 最近 {b.latest} · {b.has_checksums ? "有 SHA256 校验清单" : "无校验清单"}</div>}</li>)}</ul>
      </Section>
      <Section title="定时任务">
        <ScheduleCard s={data.schedule} />
      </Section>
    </section>
    <Section title="体检历史" hint="每次通过本页运行 kb_lint 的结果">
      {data.lint_history.length ? <ul className="space-y-1 text-xs">{[...data.lint_history].reverse().map((l: Json) => <li key={l.at} className="flex gap-2"><Check ok={l.exit === 0} /><span className="text-muted-foreground">{fmtTime(l.at)}</span><span>{l.summary}</span></li>)}</ul> : <Empty>还没有记录，点上方“立即体检”生成第一条</Empty>}
    </Section>
  </div>;
}

function ScheduleCard({ s }: { s: Json }) {
  return <div className="space-y-1 text-xs">
    <div className="flex items-center gap-2"><Check ok={s.loaded} />{s.label}</div>
    <div className="text-muted-foreground">每日 {s.refresh_at} 刷新 · 状态 {s.state || "—"} · 上次退出码 {s.last_exit_code ?? "—"} · 运行次数 {s.runs ?? "—"}</div>
    <details><summary className="cursor-pointer">日志末尾 {s.log_tail?.length || 0} 行</summary><pre className="mt-1 max-h-48 overflow-auto rounded bg-muted p-2">{(s.log_tail || []).join("\n") || "（暂无日志，首次运行后出现）"}</pre></details>
  </div>;
}

// ---------------------------------------------------------------- 6 索引

function IndexTab() {
  const { data, error, loading, reload } = useKp("index_status");
  const sched = useKp("schedule_status");
  const [confirmFull, setConfirmFull] = useState<string | null>(null);
  const build = async (args: Json, label: string) => {
    const r = await kpPost("index_build", args);
    const parts = Object.entries(r.mounts || {}).map(([k, v]: [string, Json]) => `${k}: +${v.added} ~${v.updated} -${v.removed}`);
    toast.success(`${label}完成：${parts.join("；")}；向量 ${r.vectors?.embedded ?? 0}（${Math.round((r.elapsed_ms || 0) / 1000)} 秒）`);
    await reload();
  };
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  return <div className="space-y-4">
    <Section title="索引" hint={`向量模型：${data.embedding_model || "未配置"} · 签名 ${data.vector_signature || "—"} · 索引文件 ${data.index_path}`}
      actions={<><ActionButton onAction={() => build({}, "增量更新")} pendingLabel="更新中">全部增量更新</ActionButton>
        <button type="button" className={btnCls} onClick={() => setConfirmFull("all")}>全部全量重建…</button></>}>
      <div className="space-y-3">{data.mounts.map((m: Json) => {
        const pct = m.chunks ? Math.round((100 * m.vectors) / m.chunks) : 0;
        return <div key={m.id} className="rounded-lg border p-3">
          <div className="flex flex-wrap items-center justify-between gap-2"><div className="flex items-center gap-2 text-sm font-semibold"><Light light={!m.available ? "red" : pct < 100 ? "orange" : "green"} />{m.name}{!m.enabled && <Badge>已停用</Badge>}</div>
            <div className="flex flex-wrap gap-2">
              <ActionButton variant="outline" size="sm" onAction={() => build({ mount_id: m.id }, `${m.name} 增量`)}>增量更新</ActionButton>
              <ActionButton variant="outline" size="sm" onAction={async () => { await kpPost("vectors_reset", { mount_id: m.id }); toast.success("向量已重算"); await reload(); }}>只重算向量</ActionButton>
              <button type="button" className={btnCls} onClick={() => setConfirmFull(m.id)}>全量重建…</button>
            </div></div>
          <div className="mt-2 grid gap-2 text-xs md:grid-cols-5">
            <div>文档 <b>{m.docs}</b></div><div>片段 <b>{m.chunks}</b></div><div>向量 <b>{m.vectors}</b>（{pct}%）</div>
            <div>增量更新 {fmtTime(m.indexed_at)}</div><div>全量重建 {fmtTime(m.full_indexed_at)}</div>
          </div>
          <div className="mt-2 h-1.5 overflow-hidden rounded bg-muted"><div className="h-full bg-primary" style={{ width: `${pct}%` }} /></div>
          <details className="mt-2 text-xs"><summary className="cursor-pointer text-muted-foreground">排除规则生效预览（{m.excluded_preview.length}{m.excluded_preview.length >= 200 ? "+" : ""} 个未进索引）</summary>
            <ul className="mt-1 max-h-48 overflow-auto">{m.excluded_preview.map((x: Json) => <li key={x.path} className="flex justify-between gap-2"><span className="truncate">{x.path}</span><span className="text-muted-foreground">{x.reason}</span></li>)}</ul></details>
        </div>;
      })}</div>
    </Section>
    <Section title="定时刷新任务">{sched.data ? <ScheduleCard s={sched.data} /> : <Loading />}</Section>
    {confirmFull && <Modal title="确认全量重建？" onClose={() => setConfirmFull(null)}>
      <p className="text-sm text-muted-foreground">会清空{confirmFull === "all" ? "全部挂载点" : ` ${confirmFull} `}的索引并重新切块、重算全部向量（几分钟）。只影响索引，不会改动任何文件。</p>
      <div className="mt-4 flex justify-end gap-2"><button type="button" className={btnCls} onClick={() => setConfirmFull(null)}>取消</button>
        <ActionButton variant="destructive" pendingLabel="重建中…" onAction={async () => { await build(confirmFull === "all" ? { full: true } : { full: true, mount_id: confirmFull }, "全量重建"); setConfirmFull(null); }}>确认重建</ActionButton></div>
    </Modal>}
  </div>;
}

// ---------------------------------------------------------------- 7 检索质量

function MetaFlywheel({ goSearch }: { goSearch: (q: string) => void }) {
  const { data, error, loading, reload } = useKp("meta_review", { days: 30 });
  const nav = useNav();
  if (error) return <ErrorBox error={error} retry={reload} />;
  if (loading && !data) return <Loading />;
  const sd = data.sediment, rd = data.reading, hk = data.hook;
  return <Section title="当前信号与修订建议 · 近 30 天" hint="每次沉淀和读取都在用元认知（说明书、防退化通则、各库演进规范）；这些信号用来回头改进它。信号攒够后系统自动复盘；你主动要求复盘时，Agent 调用 kb_reflect 拿到同一份数据。"
    actions={<ActionButton variant="outline" size="sm" onAction={reload}>刷新</ActionButton>} testId="kb-meta-flywheel">
    <div className="grid gap-3 md:grid-cols-4">
      <Stat label="提案 / 采纳 / 拒绝" value={`${sd.proposals} / ${sd.accepted} / ${sd.rejected}`} onClick={() => nav.logs({ kind: "write" })} action="看流水" />
      <Stat label="提案前先读说明书" value={sd.guide_read_before_propose == null ? "—" : `${Math.round(sd.guide_read_before_propose * 100)}%`} tone={sd.guide_read_before_propose != null && sd.guide_read_before_propose < 1 ? "warn" : undefined} />
      <Stat label="零结果查询" value={rd.zero_hit_queries.length} tone={rd.zero_hit_queries.length ? "warn" : undefined} onClick={() => nav.logs({ kind: "search", q: "" })} action="看检索" />
      <Stat label="钩子漏点名 / 点名过宽" value={`${hk.missed_trigger_queries.length} / ${hk.noisy_probes}`} hint={`共 ${hk.probes} 次点名`} />
    </div>
    <div className="mt-4 grid gap-4 xl:grid-cols-2">
      <div>
        <h4 className="mb-2 text-xs font-semibold text-muted-foreground">修订建议</h4>
        <ul className="space-y-1.5 text-sm">{data.suggestions.map((x: string) => <li key={x} className="flex gap-2"><span className="text-primary">→</span><span><KbText text={x} /></span></li>)}</ul>
        {sd.reject_reasons.length > 0 && <><h4 className="mb-1 mt-3 text-xs font-semibold text-muted-foreground">拒绝原因</h4><ul className="space-y-1 text-xs">{sd.reject_reasons.map((x: string, i: number) => <li key={i}>· {x}</li>)}</ul></>}
        {rd.zero_hit_queries.length > 0 && <><h4 className="mb-1 mt-3 text-xs font-semibold text-muted-foreground">零结果查询</h4><div className="flex flex-wrap gap-1">{rd.zero_hit_queries.map((z: Json) => <button key={z.query} type="button" className="rounded border px-2 py-0.5 text-xs text-primary hover:bg-accent" onClick={() => goSearch(z.query)}>{z.query} ×{z.count}</button>)}</div></>}
        {hk.missed_trigger_queries.length > 0 && <><h4 className="mb-1 mt-3 text-xs font-semibold text-muted-foreground">钩子没点名但 Agent 查了</h4><ul className="space-y-1 text-xs">{hk.missed_trigger_queries.map((q: string, i: number) => <li key={i}>· <button type="button" className="text-left text-primary hover:underline" onClick={() => goSearch(q)}>{q}</button></li>)}</ul></>}
      </div>
      <div>
        <h4 className="mb-2 text-xs font-semibold text-muted-foreground">元认知文档</h4>
        <ul className="space-y-2 text-sm">{data.meta_docs.map((d: Json) => <li key={d.kb_id || d.path} className="rounded-lg border p-2">
          <div className="flex flex-wrap items-center gap-2"><Badge tone="info">{d.mount}</Badge>{d.kb_id && <code className="text-xs">{d.kb_id}</code>}{d.exists && d.path ? <DocLink mount={d.mount} path={d.path} title={d.path} mono /> : <span className="truncate text-xs">{d.path}</span>}</div>
          <div className="mt-1 text-xs text-muted-foreground">{d.role} · {d.exists ? `${d.days_since_change} 天前修改` : "文件不存在"}</div></li>)}</ul>
        <p className="mt-3 text-xs leading-5 text-muted-foreground">{data.how_to_revise}</p>
      </div>
    </div>
  </Section>;
}

function QualityTab({ goSearch }: { goSearch: (q: string) => void }) {
  const { data, error, loading, reload } = useKp("quality");
  const nav = useNav();
  const [latest, setLatest] = useState<Json | null>(null);
  const [form, setForm] = useState({ query: "", expect: "" });
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const results = latest?.results || data.golden_latest?.results || [];
  return <div className="space-y-4">
    <section className="grid gap-3 md:grid-cols-3 xl:grid-cols-6">
      <Stat label="累计检索" value={data.calls} onClick={() => nav.logs({ kind: "search" })} action="看每一次" />
      <Stat label="零结果率" value={data.zero_rate === null ? "—" : `${Math.round(data.zero_rate * 100)}%`} tone={data.zero_rate > 0.2 ? "warn" : undefined} />
      <Stat label="平均返回" value={data.avg_returned ?? "—"} hint="条/次" />
      <Stat label="平均 Token" value={data.avg_tokens ?? "—"} hint="每次返回给 Agent" />
      <Stat label="延迟 P50" value={data.latency_p50 === null ? "—" : `${data.latency_p50} ms`} />
      <Stat label="延迟 P95" value={data.latency_p95 === null ? "—" : `${data.latency_p95} ms`} />
    </section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="按宿主拆分">
        {Object.keys(data.by_host).length ? <table className="w-full text-sm"><thead><tr className="text-left text-xs text-muted-foreground"><th>宿主</th><th>调用</th><th>零结果</th><th>平均返回</th><th>Token</th></tr></thead>
          <tbody>{Object.entries(data.by_host).map(([h, v]: [string, Json]) => <tr key={h} className="cursor-pointer border-t hover:bg-accent/40" title={`看 ${h} 的检索记录`} onClick={() => nav.logs({ kind: "search", host: h })}><td className="py-1 text-primary">{h} →</td><td>{v.calls}</td><td>{v.zero}</td><td>{(v.returned / v.calls).toFixed(1)}</td><td>{v.tokens}</td></tr>)}</tbody></table> : <Empty>还没有检索记录</Empty>}
      </Section>
      <Section title="平面对照（近 7 天）" hint="判断 Agent 是否“该查知识库却只查了记忆”">
        <div className="grid grid-cols-2 gap-3"><Stat label="记忆平面召回调用" value={data.plane_compare_7d.memory_recall_calls} /><Stat label="知识平面 Agent 调用" value={data.plane_compare_7d.knowledge_agent_calls} /></div>
      </Section>
    </section>
    <Section title={`黄金题集（${data.golden_cases.length} 题）`} hint="索引重建、换模型、调参数后重跑，命中率下降即说明检索退化。"
      actions={<ActionButton onAction={async () => { setLatest(await kpPost("golden_run", { reason: "manual" })); await reload(); }} pendingLabel="回归中" successLabel="回归完成">重跑回归</ActionButton>}>
      {data.golden_history.length > 1 && <div className="mb-4 h-48"><ResponsiveContainer width="100%" height="100%"><LineChart data={data.golden_history}>
        <CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="at" tick={{ fontSize: 10 }} tickFormatter={(v) => String(v).slice(5, 16)} /><YAxis domain={[0, 1]} tick={{ fontSize: 11 }} /><Tooltip /><Legend />
        <Line dataKey="hit_at_1" name="Hit@1" stroke="#2563eb" dot={false} /><Line dataKey="hit_at_3" name="Hit@3" stroke="#10b981" dot={false} /><Line dataKey="mrr" name="MRR" stroke="#f59e0b" dot={false} />
      </LineChart></ResponsiveContainer></div>}
      {(latest || data.golden_latest) && (() => { const g = latest || data.golden_latest; const ci = g.hit_at_3_ci95; const fl = g.flips; const ho = g.holdout; return <div className="mb-3 space-y-1 text-xs text-muted-foreground">
        <p>最近一次（开发集）：{fmtTime(g.at)} · Hit@1 {g.hit_at_1} · Hit@3 {g.hit_at_3}{g.hit_at_3_count ? `（${g.hit_at_3_count}）` : ""}{ci ? ` · 95% 区间 ${ci[0]}–${ci[1]}` : ""} · MRR {g.mrr}</p>
        {fl && <p>与上次相比：<span className="text-emerald-700">由错变对 {fl.fixed}</span> · <span className={fl.broken ? "font-medium text-red-700" : ""}>由对变错 {fl.broken}</span>{fl.broken ? "（逐题看下面标红的题，确认是检索退化再回退改动）" : ""}</p>}
        {ho && <p>留出集：{ho.cases} 题 · Hit@3 {ho.hit_at_3}（{ho.hit_at_3_count}）· MRR {ho.mrr}{ho.flips ? ` · 由对变错 ${ho.flips.broken}` : ""}。留出题平时不看逐题名次，只在大改动后看总分，防止照着它调参。</p>}
        {g.strata && Object.keys(g.strata).length > 0 && <p>分层 Hit@3：{Object.entries(g.strata).map(([k, v]: [string, Json]) => `${({ exact: "精确词", colloquial: "口语", confusable: "易混", multi: "跨篇" } as Json)[k] || k} ${v.hit_at_3}（${v.cases} 题）`).join(" · ")}</p>}
        {ci && ci[1] - ci[0] > 0.2 && <p>题少时区间很宽：两次运行的总分差在区间内不算退化，以“由对变错”为准。</p>}
      </div>; })()}
      <table className="w-full text-sm"><thead><tr className="text-left text-xs text-muted-foreground"><th>问题</th><th>期望命中</th><th>名次</th><th /></tr></thead>
        <tbody>{data.golden_cases.map((c: Json) => { const r = results.find((x: Json) => x.id === c.id); const hold = c.split === "holdout"; const broke = ((latest || data.golden_latest)?.flip_detail?.broken || []).some((x: Json) => x.id === c.id); return <tr key={c.id} className={`border-t align-top ${broke ? "bg-red-50" : ""}`}>
          <td className="py-1.5">{hold ? <span className="text-muted-foreground">{c.query}</span> : <button type="button" className="text-left text-primary hover:underline" onClick={() => goSearch(c.query)}>{c.query}</button>}</td>
          <td className="text-xs text-muted-foreground">{hold ? "（留出题，不显示）" : <span className="flex flex-col gap-0.5">{(c.expect || []).map((e: Json, i: number) => typeof e === "string" ? <span key={i}>{e}（非严格）</span> : <DocLink key={i} mount={e.mount} path={e.path} />)}</span>}</td>
          <td>{hold ? <Badge tone="info">留出</Badge> : r ? (r.rank ? <Badge tone={r.rank === 1 ? "ok" : r.rank <= 3 ? "warn" : "bad"}>#{r.rank}</Badge> : <Badge tone="bad">未命中</Badge>) : "—"}</td>
          <td><ActionButton variant="ghost" size="sm" onAction={async () => { await kpPost("golden_delete", { case_id: c.id }); await reload(); }}><Trash2 className="h-3.5 w-3.5" /></ActionButton></td>
        </tr>; })}</tbody></table>
      <div className="mt-3 grid gap-2 md:grid-cols-[1fr_1fr_auto]">
        <input className={inputCls} placeholder="新问题" value={form.query} onChange={(e) => setForm({ ...form, query: e.target.value })} />
        <input className={inputCls} placeholder="期望命中：挂载库:完整路径，如 主库ID:wiki/示例.md（逗号分隔）" value={form.expect} onChange={(e) => setForm({ ...form, expect: e.target.value })} />
        <ActionButton disabled={!form.query.trim() || !form.expect.trim()} onAction={async () => { await kpPost("golden_save", { query: form.query, expect: form.expect.split(/[,，]/).map((s) => s.trim()).filter(Boolean).map((s) => { const i = s.indexOf(":"); return i > 0 ? { mount: s.slice(0, i), path: s.slice(i + 1) } : s; }) }); setForm({ query: "", expect: "" }); await reload(); }}>添加</ActionButton>
      </div>
    </Section>
  </div>;
}

// ---------------------------------------------------------------- 8 EP 联动

function LinksTab({ openDoc }: { openDoc: (m: string, p: string) => void }) {
  const { data, error, loading, reload } = useKp("links");
  const nav = useNav();
  const primary = primaryMountOf(nav);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const epBroken = data.ep_refs.filter((r: Json) => !r.exists);
  return <div className="space-y-4">
    <section className="grid gap-3 md:grid-cols-4">
      <Stat label="已登记 kb_id" value={data.registered_ids} />
      <Stat label="重复 kb_id" value={Object.keys(data.duplicates).length} tone={Object.keys(data.duplicates).length ? "bad" : "ok"} />
      <Stat label="悬空 kb_id 引用" value={data.dangling_refs.length} tone={data.dangling_refs.length ? "warn" : "ok"} />
      <Stat label="EP 中失效指针" value={data.ep_scan_status === "ok" ? epBroken.length : "—"} tone={epBroken.length ? "bad" : "ok"} hint={data.ep_scan_status === "ok" ? `共扫到 ${data.ep_refs.length} 个引用` : data.ep_scan_status} />
    </section>
    <Section title="边界巡检" hint={data.boundary_rule} actions={<ActionButton variant="outline" size="sm" onAction={reload}>重新巡检</ActionButton>}>
      {data.boundary_findings.length ? <ul className="space-y-1 text-sm text-red-700">{data.boundary_findings.map((b: Json) => <li key={`${b.config}${b.mount_path}`}>⚠ {b.config} 中出现了挂载路径 {b.mount_path}</li>)}</ul>
        : <div className="flex items-center gap-2 text-sm text-emerald-700"><ShieldCheck className="h-4 w-4" />EP 配置中没有任何知识库挂载路径：知识内容不会被误灌进记忆提取。</div>}
    </Section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="EP 记忆中的 kb_id 指针" hint="扫描 EP 记忆里出现的 kb-… 标识，逐个核对目标文档是否还存在。">
        {data.ep_refs.length ? <ul className="space-y-1 text-sm">{data.ep_refs.map((r: Json) => <li key={r.kb_id} className="flex items-center gap-2"><Check ok={r.exists} /><code className="text-xs">{r.kb_id}</code>
          {r.path && <button type="button" className="truncate text-xs text-primary hover:underline" onClick={() => { const [m, ...p] = r.path.split(":"); openDoc(m, p.join(":")); }}>{r.path}</button>}</li>)}</ul>
          : <Empty>{data.ep_scan_status === "ok" ? "EP 记忆里还没有引用任何 kb_id" : `EP 扫描不可用：${data.ep_scan_status}`}</Empty>}
      </Section>
      <Section title="知识库内部的 kb_id 引用">
        {data.dangling_refs.length ? <ul className="space-y-1 text-xs">{data.dangling_refs.map((d: Json) => <li key={`${d.from}${d.kb_id}`}><code>{d.kb_id}</code> ← {String(d.from).includes(":") ? (() => { const r = splitId(String(d.from)); return <DocLink mount={r.mount} path={r.path} />; })() : <DocLink mount={primary} path={String(d.from)} />}</li>)}</ul> : <Empty>没有悬空引用</Empty>}
        {Object.keys(data.duplicates).length > 0 && <div className="mt-3 text-xs text-red-700">{Object.entries(data.duplicates).map(([k, v]: [string, Json]) => <div key={k} className="flex flex-wrap gap-x-2">重复 {k}：{v.map((x: string) => { const r = x.includes(":") ? splitId(x) : { mount: primary, path: x }; return <DocLink key={x} mount={r.mount} path={r.path} title={x} mono />; })}</div>)}</div>}
      </Section>
    </section>
    <Section title="晋升记录（EP → inbox → wiki）">
      {data.promotions.length ? <ul className="space-y-1 text-sm">{data.promotions.map((p: Json) => <li key={p.commit}><CommitLink mount={primary} commit={p.commit} /> <span className="text-xs text-muted-foreground">{p.at}</span> {p.message}</li>)}</ul> : <Empty>还没有 EP 晋升的提案</Empty>}
    </Section>
  </div>;
}

// ---------------------------------------------------------------- 9 日志

function LogsTab({ seed }: { seed?: LogsSeed | null }) {
  const nav = useNav();
  const [filters, setFilters] = useState({ kind: seed?.kind || "", host: seed?.host || "", q: seed?.q || "" });
  const [page, setPage] = useState(0);
  const [detail, setDetail] = useState<Json | null>(null);
  const size = 100;
  const [applied, setApplied] = useState(filters);
  const { data, error, loading, reload } = useKp("logs", { kind: applied.kind || undefined, host: applied.host || undefined, q: applied.q || undefined, limit: size, offset: page * size }, [page]);
  const KINDS: Record<string, string> = { search: "检索", read: "读取", write: "写入", ops: "运维", config: "配置" };
  const exportAll = async () => {
    const all = await kpGet("logs", { kind: filters.kind || undefined, host: filters.host || undefined, q: filters.q || undefined, limit: 100000 });
    const blob = new Blob([all.items.map((r: Json) => JSON.stringify(r)).join("\n")], { type: "application/x-ndjson" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = `knowledge-plane-audit-${Date.now()}.jsonl`; a.click();
  };
  const summary = (r: Json) => r.kind === "search" ? `${r.query ?? "（查询原文未记录）"} → ${r.returned} 条 · ${r.latency_ms} ms`
    : r.kind === "read" ? `${r.path}` : r.kind === "write" ? `${r.path || r.commit || ""} ${r.reason ? `· ${r.reason}` : ""} ${r.commit ? `@${r.commit}` : ""}`
    : r.kind === "config" ? `${(r.changed || []).join("、")}` : r.action === "index_build" ? `全量=${r.full} · ${Object.keys(r.report?.mounts || {}).join("、")}` : r.summary || "";
  return <div className="space-y-4">
    <Section title="审计日志" hint="检索、读取、写入（提案 / 生效 / 撤销）、运维（索引 / 体检 / 回归）、配置变更，全部在这条时间线上。"
      actions={<><ActionButton variant="outline" size="sm" onAction={reload}>刷新</ActionButton><ActionButton variant="outline" size="sm" onAction={exportAll}>导出 JSONL</ActionButton></>}>
      <form className="mb-3 flex flex-wrap gap-2 text-xs" onSubmit={(e) => { e.preventDefault(); setPage(0); setApplied(filters); }}>
        <select className="rounded border bg-background px-2 py-1" value={filters.kind} onChange={(e) => setFilters({ ...filters, kind: e.target.value })}><option value="">全部类型</option>{Object.entries(KINDS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
        <input className="rounded border bg-background px-2 py-1" placeholder="宿主（claude / codex / antigravity / console）" value={filters.host} onChange={(e) => setFilters({ ...filters, host: e.target.value })} />
        <input className="rounded border bg-background px-2 py-1" placeholder="关键词" value={filters.q} onChange={(e) => setFilters({ ...filters, q: e.target.value })} />
        <button type="submit" className={btnCls}>筛选</button>
        {data && <span className="flex flex-wrap items-center gap-1 self-center text-muted-foreground">共 {data.total} 条 ·{Object.entries(data.kinds).map(([k, v]) => <button key={k} type="button" className={`rounded px-1.5 py-0.5 hover:bg-accent ${applied.kind === k ? "bg-primary/10 font-medium text-primary" : ""}`}
          onClick={() => { const next = { ...filters, kind: applied.kind === k ? "" : k }; setFilters(next); setApplied(next); setPage(0); }}>{KINDS[k] || k} {String(v)}</button>)}</span>}
      </form>
      {loading && !data ? <Loading /> : error ? <ErrorBox error={error} /> : data.items.length ? <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-sm">
        <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">时间</th><th>类型</th><th>动作</th><th>宿主</th><th>摘要</th></tr></thead>
        <tbody>{data.items.map((r: Json, i: number) => <tr key={`${r.at}-${i}`} className="cursor-pointer border-t hover:bg-accent/40" onClick={() => setDetail(r)}>
          <td className="whitespace-nowrap py-1.5 text-xs text-muted-foreground">{fmtTime(r.at)}</td><td><Badge>{KINDS[r.kind] || r.kind}</Badge></td><td className="text-xs">{r.action}</td><td className="text-xs">{r.host || "—"}</td>
          <td className="max-w-[28rem] truncate text-xs">{summary(r)}</td></tr>)}</tbody></table></div> : <Empty>没有匹配的日志</Empty>}
      {data && data.total > size && <div className="mt-3 flex items-center justify-end gap-2 text-xs"><button type="button" className={btnCls} disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</button><span>{page + 1} / {Math.ceil(data.total / size)}</span><button type="button" className={btnCls} disabled={(page + 1) * size >= data.total} onClick={() => setPage(page + 1)}>下一页</button></div>}
    </Section>
    {detail && <Modal wide title={`${KINDS[detail.kind] || detail.kind} · ${detail.action} · ${fmtTime(detail.at)}`} onClose={() => setDetail(null)}><LogDetail r={detail} onDone={() => setDetail(null)} nav={nav} /></Modal>}
  </div>;
}

const LOG_FIELD_LABEL: Record<string, string> = { at: "时间", kind: "类型", action: "动作", host: "宿主（哪个 AI）", query: "查询原文", returned: "返回条数", zero: "零结果", latency_ms: "耗时 (ms)", tokens: "返回 Token",
  path: "文档", mount: "书库", commit: "提交", reason: "原因", changed: "改了哪些配置", top: "排名前几的结果", mode: "检索方式", mounts: "查了哪些库", summary: "摘要" };

function LogDetail({ r, onDone, nav }: { r: Json; onDone: () => void; nav: KbNav }) {
  const mount = r.mount || primaryMountOf(nav);
  const docs: DocRef[] = (Array.isArray(r.top) ? r.top : []).map((x: Json) => typeof x === "string" && x.includes(":") ? splitId(x) : x?.path ? { mount: x.mount || mount, path: x.path } : null).filter(Boolean);
  const applied: Json[] = [...(Array.isArray(r.applied) ? r.applied : []), ...(Array.isArray(r.blocked) ? r.blocked : [])];
  const fields = Object.entries(r).filter(([k, v]) => LOG_FIELD_LABEL[k] && v !== null && v !== undefined && v !== "" && typeof v !== "object");
  return <div className="space-y-4">
    <div className="flex flex-wrap gap-2">
      {r.path && <button type="button" className="rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground" onClick={() => { onDone(); nav.peek(mount, r.path); }}>打开这篇文档</button>}
      {r.query && <button type="button" className={btnCls} onClick={() => { onDone(); nav.goSearch(r.query); }}>用同样的话再搜一次</button>}
      {r.commit && <button type="button" className={btnCls} onClick={() => nav.commit(mount, String(r.commit))}>看这次提交改了什么</button>}
      {r.host && <button type="button" className={btnCls} onClick={() => { onDone(); nav.logs({ host: r.host }); }}>只看 {r.host} 的记录</button>}
    </div>
    <dl className="grid gap-x-4 gap-y-1.5 text-sm sm:grid-cols-[9rem_1fr]">{fields.map(([k, v]) => <div key={k} className="contents">
      <dt className="text-xs text-muted-foreground">{LOG_FIELD_LABEL[k]}</dt><dd className="break-all">{k === "at" ? fmtTime(String(v)) : typeof v === "boolean" ? (v ? "是" : "否") : String(v)}</dd></div>)}</dl>
    {docs.length > 0 && <div><div className="mb-1 text-xs font-semibold text-muted-foreground">这次查到的文档（按排名）</div>
      <ol className="list-decimal space-y-0.5 pl-5 text-sm">{docs.map((d, i) => <li key={i}><DocLink mount={d.mount} path={d.path} />
        <span className="ml-1 text-[10px] text-muted-foreground">{nav.index.mounts.find((m: Json) => m.id === d.mount)?.name || d.mount}</span></li>)}</ol></div>}
    {applied.length > 0 && <div><div className="mb-1 text-xs font-semibold text-muted-foreground">这次写入</div>
      <ul className="space-y-1 text-sm">{applied.map((a: Json, i: number) => <li key={i} className="flex flex-wrap items-center gap-2">
        <Badge tone={a.commit ? "ok" : "warn"}>{a.commit ? (a.mode === "new" ? "新上架" : "修订") : "被拦下"}</Badge>
        {a.target && a.commit ? <DocLink mount={mount} path={a.target} /> : <span className="font-mono text-[11px]">{a.target || a.path}</span>}
        {a.commit && <CommitLink mount={mount} commit={a.commit} />}{a.reason && <span className="text-xs text-muted-foreground">{a.reason}</span>}</li>)}</ul></div>}
    <details><summary className="cursor-pointer text-xs text-muted-foreground">原始记录（JSON）</summary><pre className="mt-1 max-h-[40vh] overflow-auto rounded bg-muted p-3 text-xs">{JSON.stringify(r, null, 2)}</pre></details>
  </div>;
}

// ---------------------------------------------------------------- 10 设置

const listToText = (v: unknown) => (Array.isArray(v) ? v.join("\n") : "");
const textToList = (v: string) => v.split(/\n|,/).map((s) => s.trim()).filter(Boolean);

function SettingsTab({ onSaved }: { onSaved: () => void }) {
  const { data, error, loading, reload } = useKp("config_get");
  const [cfg, setCfg] = useState<Json | null>(null);
  const [tests, setTests] = useState<Record<number, Json>>({});
  const [danger, setDanger] = useState<null | "rebuild" | "clear" | "reset">(null);
  const [removeIdx, setRemoveIdx] = useState<number | null>(null);
  const [time, setTime] = useState("04:30");
  useEffect(() => { if (data?.config) { setCfg(structuredClone(data.config)); setTime(data.config.schedule?.index_refresh || "04:30"); } }, [data]);
  if (loading && !cfg) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  if (!cfg) return <Loading />;
  const set = (path: string[], value: unknown) => setCfg((prev: Json) => { const next = structuredClone(prev); let cur = next; path.slice(0, -1).forEach((k) => { cur[k] ??= {}; cur = cur[k]; }); cur[path[path.length - 1]] = value; return next; });
  const setMount = (i: number, key: string, value: unknown) => setCfg((prev: Json) => { const next = structuredClone(prev); next.mounts[i][key] = value; if (key === "role" && value === "primary") next.mounts.forEach((m: Json, j: number) => { if (j !== i && m.role === "primary") m.role = "reference"; }); return next; });
  const save = async () => { await kpPost("config_set", { patch: cfg }); toast.success("设置已保存（变更已写入审计日志）"); await reload(); onSaved(); };
  const pick = async (i: number) => {
    const r = await (await fetch("/api/evolving-profile/select-directory", { method: "POST" })).json();
    if (r?.path) setMount(i, "path", String(r.path).replace(/\/$/, ""));
    else if (r?.error) throw new Error(r.error);
  };
  const testMount = async (i: number) => { const r = await kpGet("mount_test", { path: cfg.mounts[i].path }); setTests((t) => ({ ...t, [i]: r })); };
  const hosts = ["claude", "codex", "antigravity", "ep", "console"];
  const r = cfg.retrieval; const w = cfg.write; const p = cfg.privacy; const ro = cfg.routing; const sc = cfg.schedule;
  return <div className="space-y-4">
    <div className="sticky top-0 z-10 flex items-center justify-between gap-3 rounded-xl border bg-card/95 p-3 backdrop-blur">
      <span className="text-xs text-muted-foreground">配置文件：{data.path}（保存前会校验；每次修改都会记录前后差异）</span>
      <div className="flex gap-2"><button type="button" className={btnCls} onClick={() => setCfg(structuredClone(data.config))}>放弃修改</button><ActionButton onAction={save} successLabel="已保存">保存设置</ActionButton></div>
    </div>
    <Section title="挂载点" hint="知识平面读取的本地文件夹。主库（primary）只能有一个，是提案写入和自动生效的位置；参考库只读。卸载只断开索引，永不删除任何文件。"
      actions={<button type="button" className={btnCls} onClick={() => setCfg({ ...cfg, mounts: [...cfg.mounts, { id: `mount-${cfg.mounts.length + 1}`, name: "新挂载点", path: "", role: "reference", enabled: true, include: ["**/*.md"], exclude: [".git/**", ".obsidian/**", "node_modules/**"], readonly_dirs: [], health_cmd: "" }] })}>＋ 添加挂载点</button>}>
      <div className="space-y-3">{cfg.mounts.map((m: Json, i: number) => <div key={i} className="rounded-lg border p-3" data-testid="kb-mount-row">
        <div className="grid gap-2 md:grid-cols-[8rem_12rem_minmax(0,1fr)_auto]">
          <label className="text-xs">ID<input className={inputCls} value={m.id} onChange={(e) => setMount(i, "id", e.target.value)} /></label>
          <label className="text-xs">显示名<input className={inputCls} value={m.name} onChange={(e) => setMount(i, "name", e.target.value)} /></label>
          <label className="text-xs">路径<div className="flex gap-1"><input className={inputCls} value={m.path} onChange={(e) => setMount(i, "path", e.target.value)} /><ActionButton variant="outline" size="sm" className="h-auto shrink-0" onAction={() => pick(i)}>选择…</ActionButton></div></label>
          <div className="flex items-end gap-2 text-xs">
            <select className="rounded border bg-background px-2 py-2" value={m.role} onChange={(e) => setMount(i, "role", e.target.value)}><option value="primary">主库</option><option value="reference">只读参考</option></select>
            <label className="flex items-center gap-1 pb-2"><input type="checkbox" checked={m.enabled !== false} onChange={(e) => setMount(i, "enabled", e.target.checked)} />启用</label>
          </div>
        </div>
        <details className="mt-2 text-xs"><summary className="cursor-pointer text-muted-foreground">包含 / 排除 / 只读目录 / 体检命令</summary>
          <div className="mt-2 grid gap-2 md:grid-cols-4">
            <label>包含规则（每行一个）<textarea className={`${inputCls} min-h-20 font-mono text-xs`} value={listToText(m.include)} onChange={(e) => setMount(i, "include", textToList(e.target.value))} /></label>
            <label>排除规则<textarea className={`${inputCls} min-h-20 font-mono text-xs`} value={listToText(m.exclude)} onChange={(e) => setMount(i, "exclude", textToList(e.target.value))} /></label>
            <label>只读子目录<textarea className={`${inputCls} min-h-20 font-mono text-xs`} value={listToText(m.readonly_dirs)} onChange={(e) => setMount(i, "readonly_dirs", textToList(e.target.value))} /></label>
            <label>体检命令（在该目录下运行）<input className={`${inputCls} font-mono text-xs`} value={m.health_cmd || ""} onChange={(e) => setMount(i, "health_cmd", e.target.value)} /></label>
          </div></details>
        <div className="mt-2 flex flex-wrap gap-2">
          <ActionButton variant="outline" size="sm" pendingLabel="测试中" onAction={() => testMount(i)}>测试连接</ActionButton>
          <button type="button" className={`${btnCls} text-red-600`} onClick={() => setRemoveIdx(i)}>卸载…</button>
        </div>
        {tests[i] && <div className={`mt-2 rounded-lg border p-2 text-xs ${tests[i].ok ? "border-emerald-200 bg-emerald-50/50" : "border-red-200 bg-red-50/50"}`} data-testid="kb-mount-test">
          <ul className="space-y-1">{tests[i].checks.map((c: Json) => <li key={c.key} className="flex items-center gap-2"><Check ok={c.ok} />{c.label}{c.detail && <span className="text-muted-foreground">— {c.detail}</span>}</li>)}</ul></div>}
      </div>)}</div>
    </Section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="检索">
        <div className="grid gap-3 text-sm md:grid-cols-2">
          <label className="text-xs">默认后端<select className={inputCls} value={r.backend} onChange={(e) => set(["retrieval", "backend"], e.target.value)}><option value="ep">EP 内置（中文二字词 + 向量）</option><option value="qmd" disabled>qmd（仅用于搜索页对比）</option></select></label>
          <label className="text-xs">向量模型路径<input className={inputCls} value={r.embedding_model} placeholder="留空 = 使用 EP 运行设置中的 embedding" onChange={(e) => set(["retrieval", "embedding_model"], e.target.value)} /></label>
          <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={r.lexical_enabled} onChange={(e) => set(["retrieval", "lexical_enabled"], e.target.checked)} />启用词法检索</label>
          <label className="flex items-center gap-2 text-xs"><input type="checkbox" checked={r.vector_enabled} onChange={(e) => set(["retrieval", "vector_enabled"], e.target.checked)} />启用向量检索</label>
          {([["lexical_weight", "词法权重", 0, 1, 0.05], ["vector_weight", "向量权重", 0, 1, 0.05], ["draft_weight", "草稿权重（1 = 不打折）", 0, 1, 0.05], ["top_k", "默认返回条数", 1, 50, 1], ["min_score", "最低融合分", 0, 1, 0.001], ["token_budget", "单次返回 Token 上限", 200, 32000, 100], ["chunk_chars", "切块长度（字符，改后需全量重建）", 200, 4000, 50]] as const).map(([k, label, min, max, step]) =>
            <label key={k} className="text-xs">{label}<input type="number" min={min} max={max} step={step} className={inputCls} value={r[k]} onChange={(e) => set(["retrieval", k], Number(e.target.value))} /></label>)}
          <label className="text-xs">融合方式<select className={inputCls} value={r.fusion} onChange={(e) => set(["retrieval", "fusion"], e.target.value)}><option value="zscore">标准化加权（推荐）</option><option value="rrf">RRF（按名次融合，旧）</option></select></label>
        </div>
      </Section>
      <Section title="路由与权限">
        <div className="space-y-3 text-sm">
          <label className="flex items-start gap-2 text-xs"><input type="checkbox" className="mt-0.5" checked={ro.auto_in_recall} onChange={(e) => set(["routing", "auto_in_recall"], e.target.checked)} /><span>召回时自动并入知识平面<br /><span className="text-muted-foreground">当前版本只记录该选项、不改变记忆召回链路：Agent 通过独立的 kb_search 查知识，两条平面保持分离。</span></span></label>
          <div className="text-xs">允许调用 kb_* 工具的宿主<div className="mt-1 flex flex-wrap gap-3">{hosts.map((h) => <label key={h} className="flex items-center gap-1"><input type="checkbox" checked={(ro.allowed_hosts || []).includes(h)} onChange={(e) => set(["routing", "allowed_hosts"], e.target.checked ? [...(ro.allowed_hosts || []), h] : (ro.allowed_hosts || []).filter((x: string) => x !== h))} />{h}</label>)}</div></div>
          <div className="text-xs">各宿主可见挂载点（不勾 = 全部可见）
            <div className="mt-1 space-y-1">{hosts.slice(0, 3).map((h) => <div key={h} className="flex flex-wrap items-center gap-2"><span className="w-20">{h}</span>{cfg.mounts.map((m: Json) => { const cur: string[] = ro.host_mounts?.[h] || []; return <label key={m.id} className="flex items-center gap-1"><input type="checkbox" checked={cur.includes(m.id)} onChange={(e) => set(["routing", "host_mounts", h], e.target.checked ? [...cur, m.id] : cur.filter((x) => x !== m.id))} />{m.name}</label>; })}</div>)}</div></div>
        </div>
      </Section>
    </section>
    <section className="grid gap-4 xl:grid-cols-2">
      <Section title="写入策略" hint="Agent 通过提案写入：过安全检查后自动生效，24 小时内可撤销。网页只处理被拦下的提案和撤销，不在线编辑正文，永远不改只读目录。">
        <div className="grid gap-3 text-xs md:grid-cols-2">
          <label>inbox 目录<input className={inputCls} value={w.inbox_dir} onChange={(e) => set(["write", "inbox_dir"], e.target.value)} /></label>
          <label>采纳后移入<input className={inputCls} value={w.accept_dir} onChange={(e) => set(["write", "accept_dir"], e.target.value)} /></label>
          <label>拒绝后移入<input className={inputCls} value={w.rejected_dir} onChange={(e) => set(["write", "rejected_dir"], e.target.value)} /></label>
          <label>提交说明前缀<input className={inputCls} value={w.commit_prefix} onChange={(e) => set(["write", "commit_prefix"], e.target.value)} /></label>
          {Object.keys(w.prefixes || {}).map((h) => <label key={h}>{h} 文件名前缀<input className={inputCls} value={w.prefixes[h]} onChange={(e) => set(["write", "prefixes", h], e.target.value)} /></label>)}
          <label>撤销窗口（小时）<input type="number" min={1} max={168} className={inputCls} value={w.undo_window_hours} onChange={(e) => set(["write", "undo_window_hours"], Number(e.target.value))} /></label>
          <label className="flex items-center gap-2"><input type="checkbox" checked={w.require_reject_reason} onChange={(e) => set(["write", "require_reject_reason"], e.target.checked)} />拒绝时必须填原因</label>
          <label className="flex items-center gap-2"><input type="checkbox" checked={w.auto_accept !== false} onChange={(e) => set(["write", "auto_accept"], e.target.checked)} />提案自动生效（关掉后改回人工采纳）</label>
          <label className="flex items-center gap-2"><input type="checkbox" checked={w.auto_commit} onChange={(e) => set(["write", "auto_commit"], e.target.checked)} />提案写入后自动提交 Git</label>
        </div>
      </Section>
      <Section title="调度与提醒">
        <div className="grid gap-3 text-xs md:grid-cols-2">
          <label>每日刷新索引时间<div className="flex gap-1"><input type="time" className={inputCls} value={time} onChange={(e) => setTime(e.target.value)} />
            <ActionButton variant="outline" size="sm" className="h-auto shrink-0" successLabel="已应用" onAction={async () => { const [h, m] = time.split(":").map(Number); await kpPost("schedule_apply", { hour: h, minute: m }); await reload(); }}>应用到定时任务</ActionButton></div></label>
          <label>launchd 任务标签<input className={inputCls} value={sc.launchd_label} onChange={(e) => set(["schedule", "launchd_label"], e.target.value)} /></label>
          <label>被拦下的提案超过多少篇提醒<input type="number" min={1} className={inputCls} value={sc.inbox_alert_count} onChange={(e) => set(["schedule", "inbox_alert_count"], Number(e.target.value))} /></label>
          <label>被拦下超过多少天算积压<input type="number" min={1} className={inputCls} value={sc.inbox_alert_days} onChange={(e) => set(["schedule", "inbox_alert_days"], Number(e.target.value))} /></label>
          <label className="md:col-span-2">里程碑（每行“日期 名称”，显示在概况页）<textarea className={`${inputCls} min-h-16`} value={(cfg.integrity?.milestones || []).map((m: Json) => `${m.date} ${m.name}`).join("\n")} onChange={(e) => set(["integrity", "milestones"], e.target.value.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => ({ date: l.slice(0, 10), name: l.slice(10).trim() })))} /></label>
        </div>
      </Section>
    </section>
    <Section title="隐私与完整性">
      <div className="grid gap-3 text-xs md:grid-cols-3">
        <label>密钥匹配规则（正则，每行一个；提案写入时拒绝）<textarea className={`${inputCls} min-h-28 font-mono text-xs`} value={listToText(p.secret_patterns)} onChange={(e) => set(["privacy", "secret_patterns"], textToList(e.target.value))} /></label>
        <label>永不索引的路径（全局排除规则）<textarea className={`${inputCls} min-h-28 font-mono text-xs`} value={listToText(p.never_index)} onChange={(e) => set(["privacy", "never_index"], textToList(e.target.value))} /></label>
        <div className="space-y-2">
          <label className="flex items-center gap-2"><input type="checkbox" checked={p.log_query_text} onChange={(e) => set(["privacy", "log_query_text"], e.target.checked)} />日志记录查询原文（关闭后只记录次数与结果）</label>
          <label>日志保留天数<input type="number" min={7} className={inputCls} value={p.log_retention_days} onChange={(e) => set(["privacy", "log_retention_days"], Number(e.target.value))} /></label>
          <label>需检查的全局入口文件（每行一个）<textarea className={`${inputCls} min-h-16 font-mono text-xs`} value={listToText(cfg.integrity?.global_entries)} onChange={(e) => set(["integrity", "global_entries"], textToList(e.target.value))} /></label>
          <label>备份目录（每行一个）<textarea className={`${inputCls} min-h-12 font-mono text-xs`} value={listToText(cfg.integrity?.backup_dirs)} onChange={(e) => set(["integrity", "backup_dirs"], textToList(e.target.value))} /></label>
        </div>
      </div>
    </Section>
    <Section title={<span className="text-red-600">危险区</span>} hint="每项都需要二次确认；都不会删除你的知识文件。">
      <div className="flex flex-wrap gap-2">
        <button type="button" className={`${btnCls} border-red-300 text-red-700`} onClick={() => setDanger("rebuild")}>全量重建全部索引…</button>
        <button type="button" className={`${btnCls} border-red-300 text-red-700`} onClick={() => setDanger("clear")}>清空检索日志…</button>
        <button type="button" className={`${btnCls} border-red-300 text-red-700`} onClick={() => setDanger("reset")}>重置为默认设置…</button>
      </div>
    </Section>
    {danger && <Modal title={danger === "rebuild" ? "全量重建全部索引？" : danger === "clear" ? "清空审计日志？" : "重置为默认设置？"} onClose={() => setDanger(null)}>
      <p className="text-sm text-muted-foreground">{danger === "rebuild" ? "清空索引并重新切块、重算全部向量，需要几分钟。" : danger === "clear" ? "当前日志会先备份为 audit-时间.jsonl.bak，再清空。" : "挂载点、检索、写入等全部设置恢复默认值；旧设置会写入审计日志以便找回。"}</p>
      <div className="mt-4 flex justify-end gap-2"><button type="button" className={btnCls} onClick={() => setDanger(null)}>取消</button>
        <ActionButton variant="destructive" onAction={async () => {
          if (danger === "rebuild") await kpPost("index_build", { full: true });
          if (danger === "clear") await kpPost("logs_clear", {});
          if (danger === "reset") await kpPost("config_reset", {});
          toast.success("已完成"); setDanger(null); await reload(); onSaved();
        }}>确认</ActionButton></div>
    </Modal>}
    {removeIdx !== null && <Modal title={`卸载挂载点「${cfg.mounts[removeIdx]?.name}」？`} onClose={() => setRemoveIdx(null)}>
      <p className="text-sm text-muted-foreground">只从知识平面移除（保存设置后生效，下次索引时清掉它的索引），文件夹和其中的文件不会被动。</p>
      <div className="mt-4 flex justify-end gap-2"><button type="button" className={btnCls} onClick={() => setRemoveIdx(null)}>取消</button>
        <button type="button" className={`${btnCls} border-red-300 text-red-700`} onClick={() => { setCfg({ ...cfg, mounts: cfg.mounts.filter((_: Json, j: number) => j !== removeIdx) }); setRemoveIdx(null); }}>卸载（记得保存）</button></div>
    </Modal>}
    <p className="flex items-center gap-1 text-xs text-muted-foreground"><GitBranch className="h-3.5 w-3.5" />所有设置写入 ~/.evolving-profile/knowledge-plane/config.json，不修改 EP 的 runtime-settings.json。</p>
  </div>;
}

// ---------------------------------------------------------------- 知识地图（概况顶部）

const TIER_META: { key: string; label: string; color: string }[] = [
  { key: "active", label: "正式", color: "#10b981" },
  { key: "draft", label: "草稿", color: "#f59e0b" },
  { key: "archive", label: "原始资料", color: "#94a3b8" },
  { key: "unknown", label: "未标状态", color: "#cbd5e1" },
];

function CoverageMap({ openDoc, goSearch }: { openDoc: (m: string, p: string) => void; goSearch: (q: string) => void }) {
  const { data, error, loading, reload } = useKp("coverage", { days: 30 });
  const [open, setOpen] = useState<string | null>(null);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  return <Section title="知识地图 · 这个知识库都涵盖什么" hint={`${data.note} 点一个方向展开代表文档。`} testId="kb-coverage-map">
    <div className="grid gap-4 xl:grid-cols-3">
      {data.mounts.map((m: Json) => {
        const max = Math.max(1, ...m.directions.map((d: Json) => d.docs));
        const total = Object.values(m.tiers as Record<string, number>).reduce((a, b) => a + b, 0) || 1;
        return <div key={m.mount} className="rounded-xl border p-3">
          <div className="flex items-baseline justify-between gap-2">
            <div className="font-semibold">{m.name}</div>
            <div className="text-xs text-muted-foreground">{m.docs} 篇 · {m.chunks} 块</div>
          </div>
          <div className="mt-2 flex h-2 overflow-hidden rounded-full bg-muted" title="文档状态分布">
            {TIER_META.map((t) => (m.tiers[t.key] || 0) > 0 && <div key={t.key} style={{ width: `${(100 * m.tiers[t.key]) / total}%`, background: t.color }} />)}
          </div>
          <div className="mt-1 flex flex-wrap gap-x-3 text-[11px] text-muted-foreground">
            {TIER_META.map((t) => (m.tiers[t.key] || 0) > 0 && <span key={t.key} className="inline-flex items-center gap-1"><span className="inline-block h-2 w-2 rounded-full" style={{ background: t.color }} />{t.label} {m.tiers[t.key]}</span>)}
          </div>
          <ul className="mt-3 space-y-1.5">{m.directions.map((d: Json) => {
            const id = `${m.mount}:${d.key}`;
            return <li key={id}>
              <button type="button" onClick={() => setOpen(open === id ? null : id)} className="w-full text-left" data-testid="kb-coverage-direction">
                <div className="flex items-center justify-between gap-2 text-xs">
                  <span className="truncate font-medium">{d.label}</span>
                  <span className="shrink-0 text-muted-foreground">{d.docs} 篇{d.heat > 0 && <span className="ml-1 text-orange-600">· 热度 {d.heat}</span>}</span>
                </div>
                <div className="mt-1 h-1.5 rounded-full bg-muted"><div className="h-1.5 rounded-full bg-primary/70" style={{ width: `${(100 * d.docs) / max}%` }} /></div>
              </button>
              {open === id && <div className="mt-2 rounded-lg bg-muted/40 p-2 text-xs">
                <div className="mb-1 text-muted-foreground">{d.key ? <code>{d.key}/</code> : "库根目录"} · 近 30 天被用到 {d.used_docs} 篇</div>
                <ul className="space-y-1">{d.samples.map((x: Json) => <li key={x.path}><button type="button" className="truncate text-left text-primary hover:underline" onClick={() => openDoc(m.mount, x.path)}>{x.title}</button></li>)}</ul>
                <button type="button" className="mt-1 text-[11px] text-muted-foreground underline" onClick={() => goSearch(d.label.split(" / ").pop() || d.label)}>按这个方向搜索 →</button>
              </div>}
            </li>;
          })}</ul>
        </div>;
      })}
    </div>
  </Section>;
}

// ---------------------------------------------------------------- 飞轮与元认知

const STAGE_COLORS: Record<string, string> = { use: "border-sky-300 bg-sky-50", signal: "border-amber-300 bg-amber-50", revise: "border-violet-300 bg-violet-50", verify: "border-emerald-300 bg-emerald-50" };

const GATES: { when: string; items: string[] }[] = [
  { when: "写之前", items: ["只在用户明确要求沉淀时动手", "先读《沉淀与提炼说明书》，过“值不值得写”四问", "先查现状，决定融合已有文档还是新建", "单一来源只标草稿，不直接升为正式"] },
  { when: "写的时候", items: ["密钥 / 隐私检测", "提交前体检：必填字段、ID 唯一、零断链", "原始资料目录只读，任何修改都拦下", "融合修订稿不得短于原文 60%（防整篇被冲掉）"] },
  { when: "写之后", items: ["每次生效都是一个 Git 提交", "24 小时内可一键撤销（自动复盘的修订 7 天）", "撤销过的提案不再被自动采纳"] },
  { when: "改方法时", items: ["信号攒够后自动复盘：一家模型起草、另一家模型互审", "修订元认知文档必须附使用信号证据，新增条目要过证据闸门", "已有门禁只能收紧，不能放宽", "改完重跑回归题，成绩下降自动撤销"] },
];

const FRICTION_LABELS: Record<string, string> = { correction: "用户纠正", user_marker: "你亲口标记", gap: "没覆盖", conflict: "与实际冲突", post_edit: "生效后被改写" };

// ---------------------------------------------------------------- 自动复盘（lib/kb_auto_reflect.py）：只陈述做了什么，人只保留撤销

const AR_RUN_STATUS: Record<string, string> = { applied: "已生效", rejected: "无修订生效", nothing: "无需修订", failed: "失败", skipped: "未运行", would_apply: "试运行", settled: "已结案", would_settle: "试运行：结案" };
// 每条被考察信号的终局（kb_auto_reflect.OUTCOMES）
export const AR_OUTCOME: Record<string, [string, "ok" | "warn" | "bad" | "info"]> = {
  revised: ["据此修订", "ok"], closed: ["关闭", "info"], deferred: ["暂缓", "warn"], open: ["仍未处理", "bad"],
};
const DIAGNOSIS_LABELS: Record<string, string> = { tool_defect: "工具的毛病，转去改代码", not_rule: "不是规则或内容的问题", rule_missing: "已有内容覆盖", rule_wrong: "已改对", not_followed: "规则已在，属没照做" };
const AR_BATCH_STATUS: Record<string, [string, "ok" | "warn" | "bad" | "info"]> = {
  applied: ["已生效", "ok"], review_rejected: ["互审驳回，未生效", "warn"], gate_rejected: ["机械闸门拦下，未生效", "warn"],
  golden_reverted: ["回归题下降，已自动撤销", "bad"], blocked: ["自动生效被拦下，已撤回", "warn"], propose_failed: ["提交失败，未生效", "bad"],
  review_failed: ["互审模型不可用，未生效", "warn"], would_apply: ["试运行：会生效", "info"],
};

export function frictionKinds(friction: Json): string {
  return Object.entries(friction?.by_kind || {}).map(([k, n]) => `${FRICTION_LABELS[k] ?? k} ${n}`).join("、");
}

export function autoReflectHeadline(friction: Json, ar: Json): string {
  const parts: string[] = [];
  if (friction?.count) parts.push(`攒了 ${friction.count} 条没处理的摩擦信号（${frictionKinds(friction)}）。`);
  if (friction?.deferred) parts.push(`另有 ${friction.deferred} 条证据不足、暂缓中（不计入门槛，到期或出现指向同一条目的新信号时重新计入）。`);
  if (ar?.next?.text) parts.push(ar.next.text);
  const last = ar?.last_run;
  if (last) {
    const applied = (last.batches || []).filter((b: Json) => b.status === "applied").length;
    const other = (last.batches || []).length - applied;
    parts.push(`上次自动复盘 ${fmtTime(last.at)}：${AR_RUN_STATUS[last.status] ?? last.status}${(last.batches || []).length ? `（生效 ${applied} 批，未生效 ${other} 批）` : last.reason ? `（${last.reason}）` : ""}。`);
    const oc = last.outcome_counts;
    if (oc && (oc.revised || oc.closed || oc.deferred || oc.open))
      parts.push(`这次考察的信号：修订 ${oc.revised || 0}、关闭 ${oc.closed || 0}、暂缓 ${oc.deferred || 0}${oc.open ? `、互审不同意仍未处理 ${oc.open}` : ""}。`);
  }
  if (ar?.applied_open) parts.push(`有 ${ar.applied_open} 批自动修订还在撤销窗口内，可在下方一键撤销。`);
  return parts.join("");
}

export function AutoReflectPanel({ friction, ar, onUndo, onCommit }: { friction: Json; ar: Json; onUndo?: (commit: string) => Promise<void>; onCommit?: (commit: string) => void }) {
  if (!ar) return null;
  const runs: Json[] = ar.runs || [];
  const days = Math.round((ar.undo_window_hours || 168) / 24);
  return <div className="space-y-3" data-testid="kb-auto-reflect">
    {(friction?.ripe || runs.length > 0 || ar.next?.state !== "waiting_signals") && <div data-testid="kb-friction-banner" className="rounded-xl border border-sky-200 bg-sky-50 p-3 text-sm text-sky-900">
      {autoReflectHeadline(friction, ar)}</div>}
    {runs.length > 0 && <Section title="自动复盘记录" testId="kb-auto-reflect-runs"
      hint={`信号攒够后系统自动起草修订（元认知文档按条改，客户交流、方法论这类内容文档按处融合），交另一家模型互审，过证据闸门、机械检查和回归题后直接生效，不需要你审核。每条信号都有终局：据此修订、关闭或暂缓，关闭与暂缓同样要过互审。修订与结案都在 ${days} 天内可一键撤销，撤销后信号重新打开。`}>
      <ol className="space-y-2 text-sm">{runs.map((r) => <li key={r.id} className="rounded-lg border p-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium">{fmtTime(r.at)}</span>
          <Badge tone={r.status === "applied" ? "ok" : r.status === "failed" ? "bad" : "info"}>{AR_RUN_STATUS[r.status] ?? r.status}</Badge>
          <span className="text-xs text-muted-foreground">依据 {r.signal_count} 条信号{r.trigger ? ` · 触发：${r.trigger === "schedule" ? "每晚刷新" : r.trigger === "auto" ? "使用时检查" : r.trigger}` : ""}{r.tokens?.total ? ` · ${r.tokens.total} token` : ""}</span>
          {r.drafter && <span className="text-xs text-muted-foreground">起草 {r.drafter.model}{r.reviewer ? ` → 互审 ${r.reviewer.model}` : ""}</span>}
          {r.pairing?.same_family && <Badge tone="warn">同家族互审</Badge>}
        </div>
        {r.reason && !(r.batches || []).length && <div className="mt-1 text-xs text-muted-foreground">{r.reason}</div>}
        {(r.dispositions || []).length > 0 && <DispositionList r={r} onUndo={onUndo} />}
        {!(r.dispositions || []).length && (r.skipped_notes || []).length > 0 && <details className="mt-1 text-xs"><summary className="cursor-pointer text-muted-foreground">起草模型判定暂不处理的信号 {r.skipped_notes.length} 条（留到有新证据时再看）</summary>
          <ul className="mt-1 space-y-0.5">{r.skipped_notes.map((x: Json, i: number) => <li key={i}><code className="text-[11px]">{x.note}</code> {x.why}</li>)}</ul></details>}
        {(r.batches || []).map((b: Json, i: number) => { const [label, tone] = AR_BATCH_STATUS[b.status] ?? [b.status, "info"]; return <div key={i} className="mt-2 rounded border bg-muted/20 p-2 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0"><Badge tone={tone}>{label}</Badge> <span className="font-medium">{b.title}</span> <code className="text-[11px]">{b.target_kb_id}</code> <span className="text-muted-foreground">{b.summary}</span></div>
            {b.commit && (b.undone ? <Badge>已撤销</Badge> : b.undoable && onUndo
              ? <ActionButton variant="outline" size="sm" successLabel="已撤销" onAction={() => onUndo(b.commit)}>撤销</ActionButton>
              : b.status === "applied" ? <Badge>超出撤销窗口</Badge> : null)}
          </div>
          {b.review && <div className="mt-1">互审（{b.review.by?.model ?? "—"}）：{b.review.verdict === "approve" ? "通过" : "驳回"} —— {b.review.reason}</div>}
          {b.reason && <div className="mt-1 text-muted-foreground">{b.reason}</div>}
          {b.checks && <div className="mt-1 text-muted-foreground">闸门：证据 {b.checks.evidence?.basis === "not_required" ? "不需要（收窄、合并、停用）" : b.checks.evidence?.basis === "content_g39" ? `${b.checks.evidence?.score} 分（内容融合需 ≥2 分且有外部锚点）` : b.checks.evidence?.basis ?? "—"}；机械检查 {b.checks.mechanical?.ok ? "通过" : "未通过"}；{b.checks.length ? `正文 ${b.checks.length.join(" → ")} 字` : `条目 ${(b.checks.live_rules || []).join(" → ")}`}
            {b.golden?.before && b.golden?.after ? `；回归题 前3命中 ${b.golden.before.hit_at_3_count} → ${b.golden.after.hit_at_3_count}` : ""}</div>}
          {(b.sources || []).length > 0 && <div className="mt-1 text-muted-foreground">依据信号：{(b.sources || []).map((s: string) => s.replace(/^note:/, "")).join("、")}</div>}
          {b.commit && onCommit && <button type="button" className="mt-1 text-primary hover:underline" onClick={() => onCommit(b.commit)}>看这次改了什么 →</button>}
        </div>; })}
      </li>)}</ol>
    </Section>}
  </div>;
}
export function DispositionList({ r, onUndo }: { r: Json; onUndo?: (commit: string) => Promise<void> }) {
  const items: Json[] = r.dispositions || [];
  return <details className="mt-2 text-xs" open={items.length <= 8} data-testid="kb-auto-reflect-dispositions">
    <summary className="cursor-pointer text-muted-foreground">每条信号的终局（{items.length} 条）</summary>
    <div className="mt-1 flex flex-wrap items-center justify-between gap-2">
      <span className="text-muted-foreground">关闭与暂缓写在一次结案提交里{r.disposition_commit ? `（${r.disposition_commit}）` : ""}；撤销它，这些信号一并恢复打开。</span>
      {r.disposition_commit && (r.disposition_undone ? <Badge>结案已撤销</Badge> : r.disposition_undoable && onUndo
        ? <ActionButton variant="outline" size="sm" successLabel="已撤销" onAction={() => onUndo(r.disposition_commit)}>撤销这次结案</ActionButton>
        : <Badge>超出撤销窗口</Badge>)}
    </div>
    <ul className="mt-1 space-y-1">{items.map((d: Json) => { const [label, tone] = AR_OUTCOME[d.outcome] ?? [d.outcome, "info"]; return <li key={d.note} className="rounded border bg-muted/10 p-1.5">
      <div className="flex flex-wrap items-center gap-1.5">
        <code className="text-[11px]">{d.note}</code><Badge tone={tone}>{label}</Badge>
        {d.diagnosis && <span className="text-muted-foreground">{DIAGNOSIS_LABELS[d.diagnosis] ?? d.diagnosis}</span>}
        {d.outcome === "open" && d.proposed && <span className="text-muted-foreground">（起草判{AR_OUTCOME[d.proposed]?.[0] ?? d.proposed}，互审不同意，下次再议）</span>}
        {d.outcome === "deferred" && d.until && <span className="text-muted-foreground">到 {fmtTime(d.until)} 重新计入</span>}
        {d.reopened && <Badge>已随撤销恢复打开</Badge>}
      </div>
      <div className="mt-0.5">{d.reason}</div>
      {d.covered_by?.quote && <div className="mt-0.5 text-muted-foreground">已覆盖：<code className="text-[11px]">{d.covered_by.kb_id}</code>「{d.covered_by.quote}」</div>}
      {d.review && d.outcome !== "revised" && <div className="mt-0.5 text-muted-foreground">互审：{d.review.verdict === "agree" ? "同意" : "不同意"} —— {d.review.reason}</div>}
    </li>; })}</ul>
  </details>;
}
const LAG_KEYS: [string, string, (v: number) => string][] = [
  ["recurrence", "", (v) => `${Math.round(v * 100)}%`],
  ["interventions_per_10", " 次", (v) => String(v)],
  ["first_pass", "", (v) => `${Math.round(v * 100)}%`],
];
function lagDetail(k: string, m: Json): string {
  if (k === "recurrence") return `${m.corrections} 次纠正里 ${m.recurrent} 次落在此前已被纠正过的条目上`;
  if (k === "interventions_per_10") return `${m.proposals} 次提案，拒绝 + 撤销 + 生效后被改写共 ${m.interventions} 次`;
  return `${m.applied} 次生效，其中 ${m.reworked} 次被撤销或 24 小时内改写 ≥30%`;
}

const STAGE_TARGET: Record<string, [KbTab | "signals", string]> = { use: ["hot", "看借阅排行"], signal: ["signals", "看信号与建议"], revise: ["review", "看审核与修订"], verify: ["quality", "看回归题"] };

function FlywheelTab({ goSearch, openDoc }: { goSearch: (q: string) => void; openDoc: (m: string, p: string) => void }) {
  const { data, error, loading, reload } = useKp("flywheel", { days: 30 });
  const nav = useNav();
  const [openEvent, setOpenEvent] = useState<number | null>(null);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const series = data.golden_series.map((g: Json, i: number) => ({ ...g, idx: i + 1, label: `${i + 1}`, hit3: g.hit_at_3 }));
  const reviseOf = (d: Json) => (data.roles?.meta_docs || []).find((r: Json) => (r.kb_id && r.kb_id === d.kb_id) || (r.path && r.path === d.path && r.mount === d.mount))?.revise || d.revise;
  return <div className="space-y-4" data-testid="kb-flywheel">
    <RolesMissing roles={data.roles} />
    <section className="rounded-2xl border bg-card p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold">知识库怎么越用越好</h2>
          <p className="mt-1 max-w-3xl text-sm leading-6 text-muted-foreground">
            库里除了领域知识，还存着“怎么用这个库”的方法（元认知）：怎么判断值不值得沉淀、怎么查、怎么防止越改越差。Agent 每次读写都按这些方法做；
            使用中留下的信号（没查到、提醒不准、被拒）再反过来修订方法；每次修订都要过防退化门禁，并用回归题验证没有变差。
          </p>
        </div>
        <div className="flex items-center gap-2"><Badge tone="info">{data.phase}</Badge><ActionButton variant="outline" size="sm" onAction={reload}>刷新</ActionButton></div>
      </div>
      <div className="mt-5 grid gap-3 lg:grid-cols-[1fr_auto_1fr_auto_1fr_auto_1fr] lg:items-stretch">
        {data.stages.map((st: Json, i: number) => <div key={st.key} className="contents">
          <button type="button" onClick={() => { const t = STAGE_TARGET[st.key]?.[0]; if (t === "signals") document.getElementById("kb-meta-flywheel")?.scrollIntoView({ behavior: "smooth" }); else if (t) nav.goTab(t); }}
            className={`flex h-full flex-col rounded-xl border-2 p-3 text-left transition hover:shadow-md ${STAGE_COLORS[st.key] || ""}`} data-testid={`kb-flywheel-stage-${st.key}`}>
            <div className="font-semibold">{st.name}</div>
            <div className="mt-0.5 text-xs text-slate-600">{st.what}</div>
            <div className="mt-3 grid grid-cols-2 gap-2">{st.numbers.map((x: Json) => <div key={x.label} className="rounded-lg bg-white/70 p-2">
              <div className="text-[11px] text-slate-500">{x.label}</div><div className="text-lg font-semibold">{x.value ?? "—"}</div></div>)}</div>
            <div className="mt-auto line-clamp-2 pt-2 text-[11px] leading-5 text-slate-600" title={st.detail}>{st.detail}</div>
            {STAGE_TARGET[st.key] && <div className="mt-1 text-[11px] font-medium text-primary">{STAGE_TARGET[st.key][1]} →</div>}
          </button>
          {i < data.stages.length - 1 && <div className="hidden items-center justify-center text-2xl text-muted-foreground lg:flex">→</div>}
        </div>)}
      </div>
      <div className="mt-2 text-center text-xs text-muted-foreground">↺ ④ 验证通过后，新方法进入下一轮 ① 使用</div>
    </section>

    <AutoReflectPanel friction={data.friction} ar={data.auto_reflect}
      onUndo={async (commit) => { try { await kpPost("review_undo", { commit }); toast.success(`已撤销 ${commit}`); notifyKbPendingChanged(); await reload(); } catch (e) { toast.error(e instanceof Error ? e.message.slice(0, 400) : String(e)); throw e; } }}
      onCommit={(commit) => nav.commit(primaryMountOf(nav), commit)} />
    {data.lag && <Section title="飞轮在变好吗：三个滞后指标" hint={`近 ${data.lag.window_days} 天。样本少于 5 时只显示计数，不给比率。这三个数按月看趋势，单次波动不说明问题。`}>
      <div className="grid gap-3 md:grid-cols-3" data-testid="kb-lag-metrics">{LAG_KEYS.map(([k, unit, fmt]) => { const m = data.lag[k]; return <div key={k} className="rounded-lg border p-3">
        <div className="text-xs text-muted-foreground">{m.label}<span className="ml-1">（{m.better === "lower" ? "越低越好" : "越高越好"}）</span></div>
        <div className="mt-1 text-2xl font-semibold">{m.value == null ? <span className="text-base text-muted-foreground">样本不足</span> : fmt(m.value)}{m.value != null && unit}</div>
        <div className="mt-1 text-[11px] text-muted-foreground">{lagDetail(k, m)}</div></div>; })}</div>
    </Section>}
    {(data.suggestions || []).length > 0 && <Section title="信号说了什么：复盘建议" hint="② 信号环节的解读。每条先给结论，后半句是依据；标“样本不足”的只观察、不动规则。">
      <ol className="grid gap-2 text-sm md:grid-cols-2">{data.suggestions.map((sg: string, i: number) => {
        const cut = sg.search(/[：:。]/);
        const head = cut > 0 && cut < 60 ? sg.slice(0, cut) : sg.slice(0, 48);
        const rest = sg.slice(head.length).replace(/^[：:。；]/, "");
        return <li key={i} className="flex gap-2 rounded-lg border bg-amber-50/40 p-3">
          <span className="mt-0.5 grid h-5 w-5 shrink-0 place-items-center rounded-full bg-amber-500 text-[11px] font-semibold text-white">{i + 1}</span>
          <div className="min-w-0"><div className="font-medium leading-6">{head}</div>{rest && <div className="mt-0.5 text-xs leading-5 text-muted-foreground">{rest}</div>}</div>
        </li>;
      })}</ol>
    </Section>}

    <Section title={`方法论：${(data.roles?.meta_docs || data.meta_docs).length} 份元认知文档`} hint="飞轮修订的对象。Agent 沉淀前必读说明书；改说明书时以防退化通则为底线；参考库里的那份按该库自己的流程修订。">
      <div className="grid gap-3 xl:grid-cols-3">{(data.meta_docs || []).map((d: Json) => <div key={d.kb_id || d.path} className="rounded-xl border p-3">
        <div className="flex flex-wrap items-center gap-2"><Badge tone="info">{d.mount}</Badge>{d.kb_id && <code className="text-[11px]">{d.kb_id}</code>}</div>
        <button type="button" className="mt-2 text-left font-semibold text-primary hover:underline" onClick={() => d.path && openDoc(d.mount, d.path)}>{d.title || d.path}</button>
        <div className="mt-1 text-xs text-muted-foreground">{d.role}</div>
        {reviseOf(d) === "own_process" && <div className="mt-1 text-[11px] text-sky-700">按该库自己的流程修订，不走自动复盘</div>}
        {d.summary && <p className="mt-2 text-xs leading-5">{d.summary}</p>}
        {(d.outline || []).length > 0 && <ol className="mt-2 list-inside list-decimal space-y-0.5 text-xs text-slate-600">{d.outline.map((o: string) => <li key={o} className="truncate">{o}</li>)}</ol>}
        <div className="mt-2 text-[11px] text-muted-foreground">共 {(d.revisions || []).length} 次修订{d.revisions?.[0] ? `，最近 ${fmtTime(d.revisions[0].at)}` : ""}</div>
      </div>)}</div>
    </Section>

    <Section title="机制：防退化门禁" hint="没有人工逐条审核以后，质量靠这四段把关。">
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">{GATES.map((g) => <div key={g.when} className="rounded-xl border p-3">
        <div className="flex items-center gap-1.5 font-semibold"><ShieldCheck className="h-4 w-4 text-emerald-600" />{g.when}</div>
        <ul className="mt-2 space-y-1 text-xs leading-5">{g.items.map((x) => <li key={x} className="flex gap-1.5"><span className="text-emerald-600">✓</span><span>{x}</span></li>)}</ul>
      </div>)}</div>
    </Section>

    <section className="grid gap-4 xl:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]">
      <Section title="效果：回归题成绩走势" hint="每个点是一次回归运行（横轴为第几次）。题集扩充时成绩会掉，那是新题暴露了盲区，不是检索变差；同一题集前后比较才有意义。">
        {series.length ? <div className="h-64"><ResponsiveContainer width="100%" height="100%"><LineChart data={series}>
          <CartesianGrid strokeDasharray="3 3" /><XAxis dataKey="label" tick={{ fontSize: 11 }} /><YAxis domain={[0, 1]} tick={{ fontSize: 11 }} /><Legend />
          <Tooltip formatter={(v: Json) => v} labelFormatter={(l: Json) => { const g = series[Number(l) - 1]; return g ? `第 ${l} 次 · ${g.reason} · ${g.cases} 道题` : l; }} />
          <Line type="monotone" dataKey="hit3" name="前3命中率" stroke="#10b981" />
          <Line type="monotone" dataKey="mrr" name="MRR（排名得分）" stroke="#6366f1" />
        </LineChart></ResponsiveContainer></div> : <Empty>还没有回归运行记录</Empty>}
      </Section>
      <Section title="飞轮转动记录" hint="方法修订（紫）、你的纠正与待改进信号（橙）、提案采纳或拒绝（蓝）、回归验证（绿）按时间排列。">
        <ol className="max-h-72 space-y-1 overflow-y-auto text-sm">{data.timeline.map((e: Json, i: number) => <li key={i}>
          <button type="button" onClick={() => setOpenEvent(openEvent === i ? null : i)} className="flex w-full gap-2 rounded-md p-1 text-left hover:bg-accent/50">
          <span className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${({ method: "bg-violet-500", signal: "bg-amber-500", proposal: "bg-sky-500" } as Json)[e.kind] || "bg-emerald-500"}`} />
          <div className="min-w-0 flex-1"><div className="font-medium">{e.title}<span className="ml-2 text-[11px] font-normal text-muted-foreground">{fmtTime(e.at)}</span></div>
            <div className={`text-xs text-muted-foreground ${openEvent === i ? "whitespace-pre-wrap" : "truncate"}`} title={e.detail}>{e.detail}</div></div></button>
          {openEvent === i && <div className="mb-1 ml-5 flex flex-wrap gap-2 text-xs">
            {e.kind === "method" && e.ref && <button type="button" className="text-primary hover:underline" onClick={() => nav.commit(e.mount || primaryMountOf(nav), e.ref)}>看这次修订改了什么 →</button>}
            {e.kind === "proposal" && <button type="button" className="text-primary hover:underline" onClick={() => nav.goTab("review")}>去审核与撤销 →</button>}
            {e.kind === "verify" && <button type="button" className="text-primary hover:underline" onClick={() => nav.goTab("quality")}>看逐题成绩 →</button>}
            {e.kind === "signal" && <span className="text-muted-foreground">信号编号 {e.ref}；攒够门槛后系统自动复盘时会被汇总处理</span>}
          </div>}
        </li>)}</ol>
      </Section>
    </section>

    <MetaFlywheel goSearch={goSearch} />
  </div>;
}
