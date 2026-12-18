"use client";

// 「结构与机制」: what the knowledge plane is made of (libraries → folders → document types), how a piece of
// knowledge moves through it, and who may change what. Built from the graph index; every block is a way in.
import { useMemo, type ReactNode } from "react";

type Json = Record<string, any>;
type Nav = {
  peek: (mount: string, path: string) => void;
  browse: (seed: { mount?: string; type?: string; status?: string; q?: string }) => void;
  goTab: (tab: string) => void;
  logs: (seed: { kind?: string; host?: string; q?: string }) => void;
  locate: (mount: string, path: string) => void;
};

const TYPE_INFO: [string, string, string][] = [
  ["index", "索引", "总控台、目录页：不讲知识，只告诉你去哪找"],
  ["method", "方法", "怎么做一件事：步骤、流程、方法论"],
  ["rule", "规则", "能直接照做的约束，Agent 读到就执行"],
  ["concept", "概念", "解释一个东西是什么、为什么这样设计"],
  ["domain", "领域长文", "某个行业或主题的系统梳理"],
  ["source", "来源卡", "原始资料的出处与摘要，给别的文档当证据"],
];
const STATUS_INFO: [string, string, string][] = [
  ["active", "正式", "多源互证或实战验证过"],
  ["draft", "草稿", "只有一个来源，先观察"],
  ["stale", "过时", "待复核，可能不再成立"],
  ["superseded", "已替代", "有新文档接班，保留作历史"],
];
const DIR_INFO: [string, string, string][] = [
  ["wiki/", "正文", "全部编译好的知识：方法论、领域长文、原子规则。AI 查的主要就是这里"],
  ["meta/", "管理台", "总控台、说明书、变更日志、体检脚本，管“这座库怎么运转”"],
  ["raw/", "原始资料", "逐字稿、调研原文、快照。系统层面只读上锁，谁都不能改"],
  ["inbox/", "收件箱", "所有新内容的唯一入口；AI 提案先落在这里，过检查后才进 wiki/"],
];
type Step = { n: string; title: string; who: string; guard?: string; go?: [string, string]; doc?: string };
const LIFECYCLE: Step[] = [
  { n: "1", title: "发现缺口", who: "AI 查不到（零结果），或你说“把这个沉淀下来”", go: ["logs:search", "看 AI 查了什么"] },
  { n: "2", title: "写提案", who: "AI 先读《沉淀与提炼说明书》判断值不值得写、融合还是新建，再调用 kb_propose", doc: "guide" },
  { n: "3", title: "安全检查", who: "系统自动：密钥 / 隐私检测、必填字段、断链、禁区锁、融合稿不能比原文短太多", guard: "不过就拦在收件箱", go: ["health", "看体检"] },
  { n: "4", title: "上架", who: "生成一次 Git 提交，文档进入 wiki/", guard: "全部自动生效；可撤销（普通 24 小时，自动复盘 7 天）", go: ["review", "看最近上架"] },
  { n: "5", title: "可撤销", who: "24 小时内一键撤销（git revert），撤销过的不会再自动上架", go: ["review", "去撤销"] },
  { n: "6", title: "编进索引", who: "切块 + 向量化，改动后增量更新，每晚 04:30 全面刷新", go: ["index", "看索引"] },
  { n: "7", title: "被借阅", who: "你和任何 AI 对话时，钩子提示“库里有相关书”，AI 用 kb_search / kb_read 查", go: ["hot", "看借阅排行"] },
  { n: "8", title: "信号回流", who: "纠正、没查到、生效后被改写都会记下；攒够了就复盘，修订说明书和规则", go: ["flywheel", "看飞轮"] },
  { n: "9", title: "抽考验证", who: "用固定的回归题考检索，成绩掉了就回退改动", go: ["quality", "看回归题"] },
];
const PERMISSIONS: { what: string; who: string; tone: string; docs?: string[] }[] = [
  { what: "普通知识（wiki/ 下的方法、领域长文、规则）", who: "AI 提案 → 过检查自动上架，24 小时内你可撤销", tone: "border-emerald-200 bg-emerald-50" },
  { what: "“规则的规则”：宪章、说明书、防退化通则、体检脚本、知识平面配置与回归题", who: "AI 提案后自动生效并自动跑回归题，回归下降自动撤销；你只保留撤销。绕开提案直接改文件仍会被拦", tone: "border-amber-200 bg-amber-50", docs: ["AGENTS.md", "@guide", "@anti"] },
  { what: "原始资料 raw/", who: "系统只读上锁，谁都不能改", tone: "border-red-200 bg-red-50" },
];

function Card({ title, hint, children, action }: { title: ReactNode; hint?: ReactNode; children: ReactNode; action?: ReactNode }) {
  return <section className="rounded-xl border bg-card p-4">
    <div className="mb-3 flex flex-wrap items-start justify-between gap-2"><div><h2 className="text-sm font-semibold">{title}</h2>{hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}</div>{action}</div>
    {children}
  </section>;
}

/** 没有任何库时只讲通用机制：流程与权限，不出现书库清单，也不链接具体文档。 */
function GenericMechanism() {
  return <div className="space-y-4" data-testid="kb-structure">
    <section className="rounded-2xl border bg-gradient-to-br from-sky-50 to-white p-5" data-testid="kb-structure-generic">
      <h2 className="text-base font-semibold">知识库怎么运转</h2>
      <p className="mt-1 max-w-4xl text-sm leading-6 text-slate-600">建好第一个库之后，这里会出现它的书库、目录和文档类型。下面是不依赖具体库的通用机制：一篇知识怎么进来、怎么被用、怎么变好，以及谁能改什么。</p>
    </section>
    <Card title="一篇知识的一生" hint="从发现缺口到被验证，九步循环。">
      <ol className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5" data-testid="kb-lifecycle">{LIFECYCLE.map((st) => <li key={st.n}>
        <div className="flex h-full w-full flex-col rounded-xl border p-3 text-left">
          <div className="flex items-center gap-2"><span className="grid h-6 w-6 place-items-center rounded-full bg-primary text-xs font-semibold text-primary-foreground">{st.n}</span><span className="font-medium">{st.title}</span></div>
          <p className="mt-2 text-xs leading-5 text-slate-600">{st.who}</p>
          {st.guard && <p className="mt-1 text-[11px] text-amber-700">护栏：{st.guard}</p>}
        </div></li>)}</ol>
    </Card>
    <Card title="谁能改什么" hint="没有人逐条审核以后，靠分级权限和自动护栏防止知识库被改坏。">
      <div className="grid gap-2 md:grid-cols-2">{PERMISSIONS.map((p) => <div key={p.what} className={`rounded-lg border p-3 ${p.tone}`}>
        <div className="text-sm font-medium">{p.what}</div><div className="mt-1 text-xs text-slate-700">{p.who}</div></div>)}</div>
    </Card>
  </div>;
}

export function KnowledgeStructure({ graph, status, nav }: { graph: Json; status: Json | null; nav: Nav }) {
  if (status?.empty === true) return <GenericMechanism />;
  return <KnowledgeStructureFull graph={graph} status={status} nav={nav} />;
}

function KnowledgeStructureFull({ graph, status, nav }: { graph: Json; status: Json | null; nav: Nav }) {
  const nodes: Json[] = graph.nodes || [];
  const edges: Json[] = graph.edges || [];
  const mounts: Json[] = graph.mounts || [];
  const primary = (mounts.find((m) => m.role === "primary") || mounts[0])?.id;
  const byId = useMemo(() => new Map(nodes.map((n) => [n.id, n])), [nodes]);
  const byKb = useMemo(() => new Map(nodes.filter((n) => n.kb_id).map((n) => [n.kb_id, n])), [nodes]);
  const degree = useMemo(() => { const d = new Map<string, number>(); for (const e of edges) { d.set(e.source, (d.get(e.source) || 0) + 1); d.set(e.target, (d.get(e.target) || 0) + 1); } return d; }, [edges]);
  const crossLinks = edges.filter((e) => byId.get(e.source)?.mount !== byId.get(e.target)?.mount).length;
  const roles: Json = status?.roles || {};
  const guide: Json | null = roles.guide || null;
  const anti: Json | null = roles.anti_regression || null;
  const findDoc = (ref: string) => {
    if (ref === "guide" || ref === "@guide") return guide ? (byKb.get(guide.kb_id) || nodes.find((n) => n.mount === guide.mount && n.path === guide.path)) : undefined;
    if (ref === "@anti") return anti ? nodes.find((n) => n.mount === anti.mount && n.path === anti.path) : undefined;
    return byKb.get(ref) || nodes.find((n) => n.mount === primary && n.path === ref);
  };
  const referenceNames: string[] = ((status?.ownership || []) as Json[]).filter((o) => o.role === "reference").map((o) => o.name || o.mount);
  const DocRef = ({ refKey, label }: { refKey: string; label?: string }) => { const d = findDoc(refKey); return d
    ? <button type="button" className="text-primary underline decoration-primary/30 underline-offset-2 hover:decoration-primary" onClick={() => nav.peek(d.mount, d.path)}>{label || d.title}</button>
    : refKey.startsWith("@") ? null : <span>{label || refKey}</span>; };

  const perMount = mounts.map((m) => {
    const docs = nodes.filter((n) => n.mount === m.id);
    const folders = new Map<string, Json[]>();
    for (const d of docs) { if (!folders.has(d.folder)) folders.set(d.folder, []); folders.get(d.folder)!.push(d); }
    const hubs = [...docs].sort((a, b) => (degree.get(b.id) || 0) - (degree.get(a.id) || 0)).filter((d) => degree.get(d.id)).slice(0, 5);
    const isolated = docs.filter((d) => !degree.get(d.id)).length;
    const links = edges.filter((e) => byId.get(e.source)?.mount === m.id).length;
    return { id: m.id as string, name: m.name as string, role: m.role as string | undefined, docs, folders: [...folders.entries()].sort((a, b) => b[1].length - a[1].length), hubs, isolated, links };
  });
  const typeCount = (t: string, mount?: string) => nodes.filter((n) => n.type === t && (!mount || n.mount === mount)).length;
  const statusCount = (s: string) => nodes.filter((n) => n.status === s && n.mount === primary).length;
  const pending = status?.inbox_pending ?? 0;
  const go = (target: string) => { if (target.startsWith("logs:")) nav.logs({ kind: target.slice(5) }); else nav.goTab(target); };

  return <div className="space-y-4" data-testid="kb-structure">
    <section className="rounded-2xl border bg-gradient-to-br from-sky-50 to-white p-5">
      <h2 className="text-base font-semibold">知识库怎么组成、怎么运转</h2>
      <p className="mt-1 max-w-4xl text-sm leading-6 text-slate-600">从上往下看四块：<b>① 书库和书架</b>（有什么）→ <b>② 每篇书的身份</b>（是什么）→ <b>③ 一篇知识的一生</b>（怎么进来、怎么被用、怎么变好）→ <b>④ 谁能改什么</b>（怎么防止改坏）。每个方块都可以点，点进去就是对应的文档、目录或功能页。</p>
    </section>

    <Card title={`① ${mounts.length} 座书库和它们的书架`} hint="方块大小 = 文档数，点目录进去看这一层的全部文档；“枢纽文档”是被链接最多的几篇，适合先读。"
      action={<button type="button" className="rounded-lg border px-3 py-1.5 text-xs hover:bg-accent" onClick={() => nav.goTab("graph")}>看关系网 →</button>}>
      <div className="grid gap-4 xl:grid-cols-3">{perMount.map((m) => <div key={m.id} className="flex flex-col rounded-xl border p-3" data-testid="kb-structure-mount">
        <div className="flex items-baseline justify-between gap-2">
          <button type="button" className="text-left font-semibold text-primary hover:underline" onClick={() => nav.browse({ mount: m.id })}>{m.name}</button>
          <span className="text-xs text-muted-foreground">{m.role === "primary" ? "主库" : "参考库"} · {m.docs.length} 篇 · {m.links} 条链接</span>
        </div>
        <div className="mt-3 flex flex-wrap gap-1.5">{m.folders.map(([folder, docs]: [string, Json[]]) => <button key={folder} type="button" title={`${folder}：${docs.length} 篇`}
          onClick={() => nav.browse({ mount: m.id, q: folder === "(根目录)" ? undefined : `${folder}/` })}
          style={{ flexGrow: docs.length, flexBasis: `${Math.max(5.5, Math.min(14, 3 + docs.length / 2))}rem` }}
          className="min-w-0 rounded-lg border bg-sky-50/60 px-2 py-1.5 text-left transition hover:border-primary/60 hover:bg-sky-100">
          <div className="truncate text-xs font-medium">{folder}</div><div className="text-[11px] text-muted-foreground">{docs.length} 篇</div></button>)}</div>
        <div className="mt-3 text-xs font-semibold text-muted-foreground">枢纽文档（被链接最多）</div>
        {m.hubs.length ? <ol className="mt-1 space-y-0.5 text-xs">{m.hubs.map((d: Json) => <li key={d.id} className="flex items-center gap-2">
          <button type="button" className="min-w-0 truncate text-left text-primary hover:underline" onClick={() => nav.peek(d.mount, d.path)}>{d.title}</button>
          <span className="ml-auto shrink-0 text-muted-foreground">{degree.get(d.id)} 条</span></li>)}</ol> : <p className="mt-1 text-xs text-muted-foreground">这座库的文档之间还没有互相链接</p>}
        {m.isolated > 0 && <p className="mt-auto pt-2 text-[11px] text-amber-700">{m.isolated} 篇没有任何链接（孤岛），读者只能靠搜索找到它们。</p>}
      </div>)}</div>
      <p className="mt-3 rounded-lg bg-muted/50 px-3 py-2 text-xs text-slate-600">书库之间的互相链接：<b>{crossLinks}</b> 条。{crossLinks === 0 ? "它们现在各自独立，AI 只能靠同时检索多座库把它们串起来；想让方法论直接指向实战经验，需要在文档里加跨库链接。" : "这些链接把不同书库的内容直接串了起来。"}</p>
    </Card>

    <section className="grid gap-4 xl:grid-cols-[1.4fr_1fr]">
      <Card title="② 每篇书的身份：类型（type）" hint="写在文档开头的字段，决定它是什么、怎么被用。数字是所有库合计，点卡片看主库里这一类的文档。">
        <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">{TYPE_INFO.map(([key, label, what]) => <button key={key} type="button" onClick={() => nav.browse({ mount: primary, type: key })}
          className="rounded-lg border p-2.5 text-left transition hover:border-primary/50 hover:bg-accent/40">
          <div className="flex items-baseline justify-between gap-2"><span className="font-medium">{label} <code className="text-[11px] text-muted-foreground">{key}</code></span><span className="text-sm font-semibold tabular-nums">{typeCount(key)}</span></div>
          <div className="mt-1 text-[11px] leading-4 text-muted-foreground">{what}</div>
          <div className="mt-1 text-[10px] text-muted-foreground">主库 {typeCount(key, primary)} 篇 →</div></button>)}</div>
        <p className="mt-2 text-[11px] text-muted-foreground">没写类型的有 {nodes.filter((n) => !n.type).length} 篇，多数在参考库：参考库按自己的规范组织，不强制这套字段。</p>
      </Card>
      <Card title="成熟度：状态（status）" hint="主库计数。只有一个来源的知识先标草稿，多方印证后才转正式。">
        <div className="space-y-2">{STATUS_INFO.map(([key, label, what]) => <button key={key} type="button" onClick={() => nav.browse({ mount: primary, status: key })}
          className="flex w-full items-center gap-3 rounded-lg border p-2.5 text-left transition hover:border-primary/50 hover:bg-accent/40">
          <span className="w-16 shrink-0 font-medium">{label}</span><span className="min-w-0 flex-1 text-xs text-muted-foreground">{what}</span>
          <span className="text-sm font-semibold tabular-nums">{statusCount(key)}</span><span className="text-xs text-primary">→</span></button>)}</div>
      </Card>
    </section>

    <Card title="主库的目录分工" hint="宪章规定的顶层目录，不允许另造。点进去看这个目录里有什么。">
      <div className="grid gap-2 md:grid-cols-2 xl:grid-cols-4">{DIR_INFO.map(([dir, label, what]) => { const count = nodes.filter((n) => n.mount === primary && n.path.startsWith(dir)).length; return <button key={dir} type="button"
        onClick={() => nav.browse({ mount: primary, q: dir })} className="rounded-lg border p-3 text-left transition hover:border-primary/50 hover:bg-accent/40">
        <div className="flex items-baseline justify-between"><span className="font-medium"><code>{dir}</code> {label}</span><span className="text-xs text-muted-foreground">{count ? `${count} 篇` : "不进索引"}</span></div>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">{what}</p></button>; })}</div>
      {(findDoc("AGENTS.md") || findDoc("meta/00_总控台.md")) && <p className="mt-2 text-xs text-muted-foreground">{findDoc("AGENTS.md") && <>规矩写在 <DocRef refKey="AGENTS.md" label="AGENTS.md（编译与协作宪章）" />；</>}{findDoc("meta/00_总控台.md") && <>入口地图是 <DocRef refKey="meta/00_总控台.md" label="总控台" />。</>}</p>}
    </Card>

    <Card title="③ 一篇知识的一生" hint="从发现缺口到被验证，九步循环。每一步点进去看对应的记录或功能页。">
      <ol className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5" data-testid="kb-lifecycle">{LIFECYCLE.map((st) => <li key={st.n}>
        <button type="button" onClick={() => { if (st.doc) { const d = findDoc(st.doc); if (d) nav.peek(d.mount, d.path); } else if (st.go) go(st.go[0]); }}
          className="flex h-full w-full flex-col rounded-xl border p-3 text-left transition hover:border-primary/50 hover:shadow-sm">
          <div className="flex items-center gap-2"><span className="grid h-6 w-6 place-items-center rounded-full bg-primary text-xs font-semibold text-primary-foreground">{st.n}</span><span className="font-medium">{st.title}</span>
            {st.n === "4" && pending > 0 && <span className="ml-auto rounded-full bg-red-500 px-1.5 text-[10px] font-semibold text-white">{pending}</span>}</div>
          <p className="mt-2 text-xs leading-5 text-slate-600">{st.who}</p>
          {st.guard && <p className="mt-1 text-[11px] text-amber-700">护栏：{st.guard}</p>}
          <span className="mt-auto pt-2 text-[11px] font-medium text-primary">{st.doc ? "读这份说明书" : st.go?.[1]} →</span>
        </button></li>)}</ol>
      <p className="mt-2 text-center text-xs text-muted-foreground">↺ 第 9 步验证通过的新规则，回到第 1 步继续被使用</p>
    </Card>

    <Card title="④ 谁能改什么" hint="没有人逐条审核以后，靠分级权限和自动护栏防止知识库被改坏。">
      <div className="grid gap-2 md:grid-cols-2">{[...PERMISSIONS, ...(referenceNames.length ? [{ what: `参考库（${referenceNames.join("、")}）`, who: "不走自动上架，按各库自己的流程写回", tone: "border-sky-200 bg-sky-50" }] : [])].map((p: { what: string; who: string; tone: string; docs?: string[] }) => <div key={p.what} className={`rounded-lg border p-3 ${p.tone}`}>
        <div className="text-sm font-medium">{p.what}</div><div className="mt-1 text-xs text-slate-700">{p.who}</div>
        {p.docs && <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs">{p.docs.map((d) => <DocRef key={d} refKey={d} />)}</div>}
      </div>)}</div>
    </Card>
  </div>;
}
