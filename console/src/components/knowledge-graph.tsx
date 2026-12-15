"use client";

// Knowledge graph of the knowledge plane: one node per document, an edge per [[wikilink]] (or kb_id reference)
// between two documents. The layout is a small force simulation run once per selection; nothing here writes.
import { useMemo, useState } from "react";
import { Background, Controls, Handle, Position, ReactFlow, type Edge, type Node, type NodeProps } from "@xyflow/react";

type Json = Record<string, any>;
type GraphNode = { id: string; mount: string; mount_name: string; path: string; folder: string; kb_id: string | null; title: string; type: string | null; status: string | null; mtime: number | null };
type GraphEdge = { source: string; target: string; kind: "link" | "kbref" };

const PALETTE = ["#2563eb", "#16a34a", "#d97706", "#9333ea", "#dc2626", "#0891b2", "#db2777", "#65a30d", "#7c3aed", "#ea580c", "#0d9488", "#4b5563"];

function layout(nodes: GraphNode[], edges: GraphEdge[], groupOf: (n: GraphNode) => string): Map<string, { x: number; y: number }> {
  const count = nodes.length;
  const index = new Map(nodes.map((n, i) => [n.id, i]));
  const groups = [...new Set(nodes.map(groupOf))];
  const radius = Math.max(200, Math.sqrt(count) * 55);
  const centers = new Map(groups.map((g, i) => {
    const a = (2 * Math.PI * i) / Math.max(1, groups.length);
    return [g, groups.length === 1 ? { x: 0, y: 0 } : { x: Math.cos(a) * radius * 0.6, y: Math.sin(a) * radius * 0.6 }];
  }));
  // Deterministic start: each group on a small ring around its own centre, so the picture is stable between visits.
  const x = new Float64Array(count), y = new Float64Array(count);
  const seen = new Map<string, number>();
  nodes.forEach((n, i) => {
    const g = groupOf(n); const k = seen.get(g) ?? 0; seen.set(g, k + 1);
    const c = centers.get(g)!; const a = k * 2.399963; const r = 18 * Math.sqrt(k + 1);
    x[i] = c.x + Math.cos(a) * r; y[i] = c.y + Math.sin(a) * r;
  });
  const links = edges.map((e) => [index.get(e.source), index.get(e.target)]).filter((p): p is [number, number] => p[0] !== undefined && p[1] !== undefined);
  const ideal = 70;
  let temperature = radius / 4;
  for (let step = 0; step < 260; step++) {
    const dx = new Float64Array(count), dy = new Float64Array(count);
    for (let i = 0; i < count; i++) for (let j = i + 1; j < count; j++) {
      let ex = x[i] - x[j], ey = y[i] - y[j]; let d2 = ex * ex + ey * ey;
      if (d2 < 0.01) { ex = 0.1 * ((i % 7) - 3); ey = 0.1 * ((j % 5) - 2); d2 = ex * ex + ey * ey + 0.01; }
      if (d2 > 250000) continue;
      const f = (ideal * ideal) / d2;
      dx[i] += ex * f; dy[i] += ey * f; dx[j] -= ex * f; dy[j] -= ey * f;
    }
    for (const [a, b] of links) {
      const ex = x[a] - x[b], ey = y[a] - y[b]; const d = Math.sqrt(ex * ex + ey * ey) || 0.01;
      const f = (d * d) / ideal / d * 0.6;
      dx[a] -= ex * f; dy[a] -= ey * f; dx[b] += ex * f; dy[b] += ey * f;
    }
    nodes.forEach((n, i) => { const c = centers.get(groupOf(n))!; dx[i] += (c.x - x[i]) * 0.04; dy[i] += (c.y - y[i]) * 0.04; });
    for (let i = 0; i < count; i++) {
      const d = Math.sqrt(dx[i] * dx[i] + dy[i] * dy[i]) || 1; const m = Math.min(d, temperature);
      x[i] += (dx[i] / d) * m; y[i] += (dy[i] / d) * m;
    }
    temperature = Math.max(1, temperature * 0.975);
  }
  return new Map(nodes.map((n, i) => [n.id, { x: x[i], y: y[i] }]));
}

type DocNodeData = { label: string; color: string; size: number; showLabel: boolean; dim: boolean; active: boolean };

function DocNode({ data }: NodeProps<Node<DocNodeData>>) {
  const hidden = { opacity: 0, left: "50%", top: "50%", width: 1, height: 1, border: 0, minWidth: 0, minHeight: 0 };
  return <div className="relative" style={{ width: data.size, height: data.size, opacity: data.dim ? 0.18 : 1 }} title={data.label}>
    <Handle type="target" position={Position.Top} style={hidden} isConnectable={false} />
    <Handle type="source" position={Position.Top} style={hidden} isConnectable={false} />
    <div className="h-full w-full rounded-full border-2 border-white shadow" style={{ background: data.color, outline: data.active ? "3px solid #111827" : undefined }} />
    {data.showLabel && <div className="pointer-events-none absolute left-1/2 top-full mt-0.5 max-w-[11rem] -translate-x-1/2 truncate whitespace-nowrap rounded bg-white/85 px-1 text-[10px] leading-tight text-zinc-800 dark:bg-zinc-900/85 dark:text-zinc-100">{data.label}</div>}
  </div>;
}
const nodeTypes = { doc: DocNode };

function fmtTime(mtime: number | null) {
  if (!mtime) return "—";
  const d = new Date(mtime * 1000);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export function KnowledgeGraph({ data, openDoc, defaultMount, focus }: { data: Json; openDoc: (mount: string, path: string) => void; defaultMount?: string; focus?: string | null }) {
  const allNodes: GraphNode[] = data.nodes || [];
  const allEdges: GraphEdge[] = data.edges || [];
  const focusNode = focus ? (data.nodes || []).find((n: GraphNode) => n.id === focus) as GraphNode | undefined : undefined;
  const [mount, setMount] = useState<string>(focusNode?.mount || defaultMount || "");
  const [hideIsolated, setHideIsolated] = useState(!focusNode);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<string | null>(focusNode?.id || null);

  const scoped = useMemo(() => {
    const nodes = allNodes.filter((n) => !mount || n.mount === mount);
    const ids = new Set(nodes.map((n) => n.id));
    const edges = allEdges.filter((e) => ids.has(e.source) && ids.has(e.target));
    const degree = new Map<string, number>();
    for (const e of edges) { degree.set(e.source, (degree.get(e.source) || 0) + 1); degree.set(e.target, (degree.get(e.target) || 0) + 1); }
    const shown = hideIsolated ? nodes.filter((n) => degree.get(n.id)) : nodes;
    return { nodes: shown, edges, degree, isolated: nodes.length - nodes.filter((n) => degree.get(n.id)).length };
  }, [allNodes, allEdges, mount, hideIsolated]);

  // Colour by library when all libraries are shown, by top-level folder inside one library.
  const groupOf = useMemo(() => (n: GraphNode) => (mount ? n.folder : n.mount), [mount]);
  const groups = useMemo(() => [...new Set(scoped.nodes.map(groupOf))].sort(), [scoped.nodes, groupOf]);
  const colorOf = (g: string) => PALETTE[groups.indexOf(g) % PALETTE.length];
  const positions = useMemo(() => layout(scoped.nodes, scoped.edges, groupOf), [scoped.nodes, scoped.edges, groupOf]);

  const neighbours = useMemo(() => {
    if (!selected) return null;
    const out = scoped.edges.filter((e) => e.source === selected).map((e) => e.target);
    const back = scoped.edges.filter((e) => e.target === selected).map((e) => e.source);
    return { out: [...new Set(out)], back: [...new Set(back)], all: new Set([selected, ...out, ...back]) };
  }, [selected, scoped.edges]);
  const q = query.trim().toLowerCase();
  const matches = (n: GraphNode) => !q || n.title.toLowerCase().includes(q) || n.path.toLowerCase().includes(q) || (n.kb_id || "").toLowerCase().includes(q);
  const maxDegree = Math.max(1, ...scoped.nodes.map((n) => scoped.degree.get(n.id) || 0));
  const labelCut = [...scoped.nodes].map((n) => scoped.degree.get(n.id) || 0).sort((a, b) => b - a)[Math.min(24, scoped.nodes.length - 1)] ?? 0;

  const flowNodes: Node<DocNodeData>[] = scoped.nodes.map((n) => {
    const deg = scoped.degree.get(n.id) || 0;
    const size = 10 + Math.round(22 * Math.sqrt(deg / maxDegree));
    const p = positions.get(n.id) || { x: 0, y: 0 };
    const inFocus = neighbours ? neighbours.all.has(n.id) : matches(n);
    return { id: n.id, type: "doc", position: { x: p.x - size / 2, y: p.y - size / 2 }, draggable: true,
      data: { label: n.title, color: colorOf(groupOf(n)), size, dim: !inFocus, active: n.id === selected,
        showLabel: (neighbours ? neighbours.all.has(n.id) : (q ? matches(n) : deg >= labelCut && deg > 0)) || scoped.nodes.length <= 40 } };
  });
  const flowEdges: Edge[] = scoped.edges.map((e, i) => {
    const on = neighbours ? e.source === selected || e.target === selected : false;
    return { id: `e${i}`, source: e.source, target: e.target, type: "straight", animated: false,
      style: { stroke: on ? "#111827" : "#64748b", strokeWidth: on ? 2.2 : 1.2, opacity: neighbours && !on ? 0.06 : on ? 0.95 : 0.5, strokeDasharray: e.kind === "kbref" ? "4 3" : undefined } };
  });

  const byId = useMemo(() => new Map(allNodes.map((n) => [n.id, n])), [allNodes]);
  const sel = selected ? byId.get(selected) : null;
  const inputCls = "h-8 rounded-md border bg-background px-2 text-xs";
  const libraries: Json[] = data.mounts || [];

  return <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_20rem]" data-testid="kb-graph">
    <section className="rounded-xl border bg-card">
      <div className="flex flex-wrap items-center gap-2 border-b p-3">
        <select className={inputCls} value={mount} onChange={(e) => { setMount(e.target.value); setSelected(null); }}>
          <option value="">全部书库（{allNodes.length} 篇）</option>
          {libraries.map((m) => <option key={m.id} value={m.id}>{m.name}（{allNodes.filter((n) => n.mount === m.id).length} 篇）</option>)}
        </select>
        <input className={`${inputCls} w-56`} placeholder="按标题、路径或 kb_id 高亮" value={query} onChange={(e) => { setQuery(e.target.value); setSelected(null); }} />
        <label className="inline-flex items-center gap-1 text-xs"><input type="checkbox" checked={hideIsolated} onChange={(e) => setHideIsolated(e.target.checked)} />隐藏没有任何链接的文档（{scoped.isolated} 篇）</label>
        <span className="ml-auto text-xs text-muted-foreground">{scoped.nodes.length} 篇 · {scoped.edges.length} 条链接</span>
      </div>
      <div className="flex flex-wrap gap-x-3 gap-y-1 border-b px-3 py-2 text-[11px] text-muted-foreground">
        <span>颜色 = {mount ? "顶层目录" : "书库"}：</span>
        {groups.map((g) => <span key={g} className="inline-flex items-center gap-1"><span className="h-2.5 w-2.5 rounded-full" style={{ background: colorOf(g) }} />{mount ? g : (libraries.find((m) => m.id === g)?.name || g)}</span>)}
        <span className="ml-auto">圆越大 = 链接越多 · 点圆看关联，双击打开阅读</span>
      </div>
      <div className="h-[68vh] min-h-[420px]">
        {scoped.nodes.length ? <ReactFlow key={`${mount}:${hideIsolated}`} nodes={flowNodes} edges={flowEdges} nodeTypes={nodeTypes} fitView minZoom={0.05} maxZoom={3}
          fitViewOptions={focusNode && neighbours ? { nodes: [...neighbours.all].map((id) => ({ id })), padding: 0.3, maxZoom: 1.4 } : undefined}
          proOptions={{ hideAttribution: true }} nodesConnectable={false} elementsSelectable={false}
          onNodeClick={(_, n) => setSelected(n.id === selected ? null : n.id)}
          onNodeDoubleClick={(_, n) => { const d = byId.get(n.id); if (d) openDoc(d.mount, d.path); }}
          onPaneClick={() => setSelected(null)}>
          <Background gap={24} size={1} />
          <Controls showInteractive={false} />
        </ReactFlow> : <div className="grid h-full place-items-center text-sm text-muted-foreground">这个范围里没有互相链接的文档</div>}
      </div>
    </section>
    <aside className="space-y-3">
      {sel ? <div className="space-y-3 rounded-xl border bg-card p-4 text-sm">
        <div className="text-base font-semibold leading-snug">{sel.title}</div>
        <div className="space-y-1 text-xs">
          <div><span className="text-muted-foreground">书库：</span>{sel.mount_name}</div>
          <div className="break-all"><span className="text-muted-foreground">路径：</span><code>{sel.path}</code></div>
          {sel.kb_id && <div><span className="text-muted-foreground">kb_id：</span><code>{sel.kb_id}</code></div>}
          <div><span className="text-muted-foreground">类型 / 状态：</span>{sel.type || "—"} / {sel.status || "—"}</div>
          <div><span className="text-muted-foreground">文件时间：</span>{fmtTime(sel.mtime)}</div>
        </div>
        <button type="button" className="w-full rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground" onClick={() => openDoc(sel.mount, sel.path)}>打开阅读</button>
        {neighbours && <>
          <NeighbourList title={`它链接到（${neighbours.out.length}）`} ids={neighbours.out} byId={byId} onPick={setSelected} />
          <NeighbourList title={`链接到它的（${neighbours.back.length}）`} ids={neighbours.back} byId={byId} onPick={setSelected} />
        </>}
      </div> : <div className="rounded-xl border bg-card p-4 text-xs leading-relaxed text-muted-foreground">
        <div className="mb-1 text-sm font-semibold text-foreground">怎么看这张图</div>
        <p>每个圆是一篇文档，连线表示一篇文档里用 <code>[[文件名]]</code> 提到了另一篇（虚线是用 kb_id 引用）。</p>
        <p className="mt-2">圆越大，和它相连的文档越多，通常是总控台、索引页或核心方法论。挤在一起的一团，是互相引用最多的一组主题。</p>
        <p className="mt-2">点一个圆：只亮出它和它的邻居，右边列出关联文档；双击或点「打开阅读」看正文。</p>
        {data.unresolved_links > 0 && <p className="mt-2">另有 {data.unresolved_links} 个链接指向不存在的文档（断链），没有画出来，可在「健康」里查看。</p>}
      </div>}
    </aside>
  </div>;
}

function NeighbourList({ title, ids, byId, onPick }: { title: string; ids: string[]; byId: Map<string, GraphNode>; onPick: (id: string) => void }) {
  return <div>
    <div className="mb-1 text-xs font-semibold text-muted-foreground">{title}</div>
    {ids.length ? <ul className="max-h-48 space-y-0.5 overflow-y-auto text-xs">{ids.map((id) => { const n = byId.get(id); return <li key={id}>
      <button type="button" className="w-full truncate text-left text-primary hover:underline" title={n?.path} onClick={() => onPick(id)}>{n?.title || id}</button></li>; })}</ul>
      : <p className="text-xs text-muted-foreground">无</p>}
  </div>;
}
