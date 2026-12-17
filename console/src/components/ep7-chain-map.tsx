"use client";

import Link from "next/link";
import { Fragment } from "react";
import { ArrowRight } from "lucide-react";
import { useBank } from "@/lib/bank-context";
import { bankRoute } from "@/lib/bank-url";
import { CHAIN_NODES, type ChainNode } from "@/lib/ep7-chain";
import { useEp7 } from "@/lib/use-ep7";
import type { Json } from "@/lib/ep7";

function NodeCard({ node, badge, bank }: { node: ChainNode; badge: Json | undefined; bank: string }) {
  const known = badge?.available && badge?.headline;
  return <Link href={bankRoute(bank, node.href)} data-testid={`chain-node-${node.id}`} title={`打开：${node.page}`}
    className="group flex w-44 shrink-0 flex-col rounded-xl border bg-card p-3 transition hover:border-primary/60 hover:bg-accent/40 hover:shadow-sm">
    <div className="flex items-center gap-2 text-xs text-muted-foreground">
      {node.step > 0 && <span className="grid h-5 w-5 place-items-center rounded-full bg-primary text-[11px] font-semibold text-primary-foreground">{node.step}</span>}
      <span className="truncate">{node.page}</span>
    </div>
    <div className="mt-1.5 text-sm font-semibold">{node.title}</div>
    <div className="mt-1 text-[11px] leading-snug text-muted-foreground">{node.detail}</div>
    <div className={`mt-2 rounded-md px-1.5 py-1 text-[11px] font-medium ${known ? "bg-emerald-50 text-emerald-700" : "bg-muted text-muted-foreground"}`}>{known ? badge.headline : "暂无数据"}</div>
  </Link>;
}

/** EP 7.0 机制链：节点可点击进入对应页面；角标来自状态服务的 /api/ep7/overview。 */
export function Ep7ChainMap() {
  const { currentBank } = useBank();
  const overview = useEp7("overview");
  if (!currentBank) return null;
  const nodes = (overview.data?.nodes ?? {}) as Record<string, Json>;
  const main = CHAIN_NODES.filter((node) => node.kind === "main");
  const support = CHAIN_NODES.filter((node) => node.kind === "support");
  return <section className="rounded-2xl border bg-card p-5 shadow-sm" data-testid="ep7-chain-map">
    <div className="mb-3 flex flex-wrap items-end justify-between gap-2">
      <div>
        <div className="text-xs font-bold uppercase tracking-[0.18em] text-primary">EP 7.0 · 机制链</div>
        <h2 className="mt-1 text-lg font-semibold">从写入到模型分档</h2>
        <p className="mt-1 max-w-3xl text-xs text-muted-foreground">下面是 7.0 新增环节的全貌：记忆写入后先做取代判定，检索各臂召回，投递只标注不拒绝，每轮留回执，事后抽取结果信号，评测与效用据此给机制打分，机制登记和模型分档再决定哪些约束该保留。每个节点都能点进去看数据；整页只读。</p>
      </div>
      {overview.data?.available === false && <span className="rounded-md bg-amber-50 px-2 py-1 text-xs text-amber-800">角标暂不可用：{overview.data.reason}</span>}
    </div>
    <div className="flex flex-wrap items-stretch gap-2 overflow-x-auto pb-1" data-testid="ep7-chain-main">
      {main.map((node, index) => <Fragment key={node.id}>
        <NodeCard node={node} badge={nodes[node.badgeKey]} bank={currentBank} />
        {index < main.length - 1 && <ArrowRight className="mt-14 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />}
      </Fragment>)}
    </div>
    <div className="mt-3 text-[11px] font-medium text-muted-foreground">支撑环节（偏好、知识库、预算、效用）</div>
    <div className="mt-1.5 flex flex-wrap gap-2" data-testid="ep7-chain-support">
      {support.map((node) => <NodeCard key={node.id} node={node} badge={nodes[node.badgeKey]} bank={currentBank} />)}
    </div>
  </section>;
}
