"use client";

import Link from "next/link";
import { Fragment } from "react";
import { ArrowRight } from "lucide-react";
import { useBank } from "@/lib/bank-context";
import { bankRoute } from "@/lib/bank-url";
import { CHAIN_NODES, type ChainNode } from "@/lib/ep7-chain";
import { useEp7 } from "@/lib/use-ep7";
import type { Json } from "@/lib/ep7";
import { TONE_BADGE, TONE_CALLOUT, SURFACE_CLASS } from "@/components/ep7-ui";
import { useTx } from "@/lib/ui-text";
import { cn } from "@/lib/utils";

function NodeCard({ node, badge, bank, loading }: { node: ChainNode; badge: Json | undefined; bank: string; loading: boolean }) {
  const tx = useTx();
  const known = badge?.available && badge?.headline;
  const page = tx(node.page, node.en.page);
  return <Link href={bankRoute(bank, node.href)} data-testid={`chain-node-${node.id}`} title={tx(`打开：${page}`, `Open: ${page}`)}
    className="group flex w-44 shrink-0 flex-col rounded-xl border border-border bg-card p-3 transition hover:border-primary/60 hover:bg-accent/40 hover:shadow-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
    <div className="flex items-center gap-2 text-xs text-muted-foreground">
      {node.step > 0 && <span className="grid h-5 w-5 place-items-center rounded-full bg-primary text-[11px] font-semibold text-primary-foreground">{node.step}</span>}
      <span className="truncate">{page}</span>
    </div>
    <div className="mt-1.5 text-sm font-semibold">{tx(node.title, node.en.title)}</div>
    <div className="mt-1 flex-1 text-[11px] leading-snug text-muted-foreground">{tx(node.detail, node.en.detail)}</div>
    <div className={cn("mt-2 rounded-md border px-1.5 py-1 text-[11px] font-medium", known ? TONE_BADGE.ok : TONE_BADGE.neutral, loading && !badge && "animate-pulse")}>{known ? badge.headline : loading && !badge ? tx("加载中…", "Loading…") : tx("暂无数据", "No data")}</div>
  </Link>;
}

/** EP 7.0 机制链：节点可点击进入对应页面；角标来自状态服务的 /api/ep7/overview。 */
export function Ep7ChainMap() {
  const tx = useTx();
  const { currentBank } = useBank();
  const overview = useEp7("overview");
  if (!currentBank) return null;
  const nodes = (overview.data?.nodes ?? {}) as Record<string, Json>;
  const hostCapture = overview.data?.host_capture as Record<string, Json> | undefined;
  const main = CHAIN_NODES.filter((node) => node.kind === "main");
  const support = CHAIN_NODES.filter((node) => node.kind === "support");
  return <section className={cn("p-5", SURFACE_CLASS)} data-testid="ep7-chain-map" data-guide="flow-chain-map">
    <div className="mb-3 flex flex-wrap items-end justify-between gap-2">
      <div>
        <div className="text-[11px] font-semibold uppercase tracking-[0.16em] text-muted-foreground">{tx("机制链", "Mechanism chain")}</div>
        <h2 className="mt-1 text-lg font-semibold">{tx("从写入到模型分档", "From write to model tiers")}</h2>
        <p className="mt-1 max-w-3xl text-xs leading-relaxed text-muted-foreground">{tx("7.0 新增环节的全貌：记忆写入后先做取代判定，检索各臂召回，投递只标注不拒绝，每轮留回执，事后抽取结果信号，评测与效用据此给机制打分，机制登记和模型分档再决定哪些约束该保留。每个节点都能点进去看数据；整页只读。", "The 7.0 pipeline: writes go through supersession, retrieval arms recall, delivery annotates rather than rejects, every turn leaves a receipt, outcome signals are extracted afterwards, eval and utility score the mechanisms, and the registry and model tiers decide which constraints stay. Every node links to its data; the page is read-only.")}</p>
      </div>
      {overview.data?.available === false && <span className={cn("rounded-md border px-2 py-1 text-xs", TONE_CALLOUT.warn)}>{tx("角标暂不可用：", "Badges unavailable: ")}{overview.data.reason}</span>}
    </div>
    {hostCapture?.available !== false && (hostCapture?.status === "attention" || hostCapture?.status === "unknown") && typeof hostCapture?.headline === "string" &&
      <div className={cn("mb-3 rounded-md border px-3 py-2 text-xs leading-relaxed", TONE_CALLOUT.warn)} data-testid="ep7-host-capture-alert">
        <span className="font-semibold">{tx("有宿主的对话没有进记忆库：", "A host is not feeding memory: ")}</span>{hostCapture.headline}
        <span className="text-muted-foreground">{tx("（每小时检查一次；在该宿主里重新信任 EP 钩子并重启它）", " (checked hourly; re-trust the EP hooks in that host and restart it)")}</span>
      </div>}
    <div className="flex flex-wrap items-stretch gap-2 overflow-x-auto pb-1" data-testid="ep7-chain-main">
      {main.map((node, index) => <Fragment key={node.id}>
        <NodeCard node={node} badge={nodes[node.badgeKey]} bank={currentBank} loading={overview.loading} />
        {index < main.length - 1 && <ArrowRight className="mt-14 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />}
      </Fragment>)}
    </div>
    <div className="mt-4 text-[11px] font-medium text-muted-foreground">{tx("支撑环节（偏好、知识库、预算、效用）", "Supporting parts (preferences, knowledge base, budget, utility)")}</div>
    <div className="mt-1.5 flex flex-wrap gap-2" data-testid="ep7-chain-support">
      {support.map((node) => <NodeCard key={node.id} node={node} badge={nodes[node.badgeKey]} bank={currentBank} loading={overview.loading} />)}
    </div>
  </section>;
}
