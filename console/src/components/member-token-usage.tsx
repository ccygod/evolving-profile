"use client";

import { useLocale } from "next-intl";
import { formatCount, formatDateTime, useTx, type Tx } from "@/lib/ui-text";
import { groupForSlot, memberUsageOf, shareText, usageSplit, type MemberUsage, type UsageGroup, type UsageWindowName, usageRows } from "@/lib/member-usage";
import type { Ep7State } from "@/lib/use-ep7";

const UNKNOWN = (tx: Tx) => tx("未知", "Unknown");

function Figures({ group, tx, locale }: { group: UsageGroup | null; tx: Tx; locale?: string }) {
  const n = (value: number | null | undefined) => (value == null ? UNKNOWN(tx) : formatCount(value, locale));
  return <dl className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-xs sm:grid-cols-4">
    <div><dt className="text-muted-foreground">{tx("输入", "Input")}</dt><dd className="font-mono tabular-nums">{n(group?.input_tokens)}</dd></div>
    <div><dt className="text-muted-foreground">{tx("输出", "Output")}</dt><dd className="font-mono tabular-nums">{n(group?.output_tokens)}</dd></div>
    <div><dt className="text-muted-foreground">{tx("合计", "Total")}</dt><dd className="font-mono font-medium tabular-nums">{n(group?.total_tokens)}</dd></div>
    <div><dt className="text-muted-foreground">{tx("调用", "Calls")}</dt><dd className="font-mono tabular-nums">{n(group?.calls)}{group && group.failed > 0 ? <span className="text-amber-700 dark:text-amber-300">{tx(`（失败 ${formatCount(group.failed, locale)}）`, ` (${formatCount(group.failed, locale)} failed)`)}</span> : null}</dd></div>
  </dl>;
}

const WINDOW_LABEL: Record<UsageWindowName, [string, string]> = { today: ["今天", "Today"], d7: ["近 7 天", "Last 7 days"], d14: ["近 14 天", "Last 14 days"] };

/** 供应商卡片里的用量：今天与近 7 天各一行。slot 为 null 表示卡片是刚加的、还没保存，没有账。 */
export function ProviderUsage({ state, slot }: { state: Ep7State; slot: number | null }) {
  const tx = useTx();
  const locale = useLocale();
  const usage = memberUsageOf(state.data);
  const unknown = !state.loading && !usage;
  if (slot === null) {
    return <p className="mb-3 rounded border border-dashed px-3 py-2 text-xs text-muted-foreground" data-testid="provider-usage">{tx("新添加、还没保存：保存后才有用量。", "Newly added and not saved yet: usage shows after saving.")}</p>;
  }
  const today = groupForSlot(usage, "today", slot);
  const disabled = today?.status === "disabled";
  return <div className="mb-3 rounded border bg-muted/30 px-3 py-2" data-testid="provider-usage" data-state={state.loading ? "loading" : unknown ? "unknown" : "ready"}>
    {disabled && <p className="mb-1.5 text-xs font-medium text-amber-800 dark:text-amber-300" data-testid="provider-disabled">{today?.disabled_reason ?? tx("已停用", "Disabled")}</p>}
    {state.loading && !usage ? <p className="text-xs text-muted-foreground">{tx("读取用量中…", "Reading usage…")}</p>
      : unknown ? <p role="status" className="text-xs text-amber-800 dark:text-amber-300">{tx("用量未知：状态服务读不到（可能没升级或没启动），这不是 0。", "Usage unknown: the status service could not be read (not upgraded or not running). This is not zero.")}</p>
      : <div className="grid gap-2 md:grid-cols-2">
        {(["today", "d7"] as const).map((window) => <div key={window}>
          <div className="mb-0.5 text-[11px] font-medium text-muted-foreground">{tx(...WINDOW_LABEL[window])}</div>
          {groupForSlot(usage, window, slot) ? <Figures group={groupForSlot(usage, window, slot)} tx={tx} locale={locale} /> : <p className="text-xs text-muted-foreground">{tx("设置里还没有这个槽位，暂无用量", "No such slot in the saved settings yet")}</p>}
        </div>)}
      </div>}
    {usage && !usage.complete && <p className="mt-1.5 text-[11px] text-amber-800 dark:text-amber-300">{tx("有账本没读到，下面的数字可能偏低：", "Part of the ledger could not be read, so these figures may be low: ")}{incompleteSources(usage)}</p>}
  </div>;
}

function incompleteSources(usage: MemberUsage): string {
  return Object.entries(usage.sources).filter(([, source]) => !source.available).map(([name, source]) => `${name === "db" ? "API" : name === "offledger" ? "script" : name}${source.reason ? `: ${source.reason}` : ""}`).join("; ");
}

const FALLBACK_BARS = ["bg-violet-500 dark:bg-violet-400", "bg-amber-500 dark:bg-amber-400", "bg-rose-500 dark:bg-rose-400", "bg-emerald-500 dark:bg-emerald-400", "bg-indigo-500 dark:bg-indigo-400"];

/** 每日预算那块：今天总量按主供应商、每个备用供应商分别列出，并写明各自的供应商名和模型。 */
export function BudgetMemberSplit({ state }: { state: Ep7State }) {
  const tx = useTx();
  const locale = useLocale();
  const usage = memberUsageOf(state.data);
  const split = usageSplit(usage, "today");
  const members = usageRows(usage, "today");
  if (state.loading && !usage) return <p className="text-xs text-muted-foreground" data-testid="budget-split">{tx("读取主备用量中…", "Reading primary/fallback usage…")}</p>;
  if (!usage || !split || !members) return <p role="status" className="text-xs text-amber-800 dark:text-amber-300" data-testid="budget-split" data-state="unknown">{tx("主供应商与各备用供应商各用了多少：未知（状态服务读不到）。", "Usage per provider: unknown (the status service could not be read).")}</p>;
  const rows = members.map((row) => {
    const label = row.kind === "primary" ? tx("主供应商", "Primary")
      : row.kind === "fallback" ? `${tx("备用供应商 ", "Fallback ")}${row.slot}`
      : row.kind === "fallback_unspecified" ? tx("备用（旧记录，分不出第几个）", "Fallback (old records, slot unknown)")
      : row.kind === "other" ? tx("链外模型", "Outside the chain")
      : tx("未归类（旧记录）", "Unclassified (old records)");
    const bar = row.kind === "primary" ? "bg-sky-500 dark:bg-sky-400"
      : row.kind === "fallback" ? FALLBACK_BARS[((row.slot ?? 1) - 1) % FALLBACK_BARS.length]
      : row.kind === "fallback_unspecified" ? "bg-fuchsia-400 dark:bg-fuchsia-500"
      : row.kind === "other" ? "bg-teal-500 dark:bg-teal-400" : "bg-zinc-400 dark:bg-zinc-500";
    const detail = [row.name, row.model].filter(Boolean).join(" · ");
    return { ...row, label, bar, detail };
  });
  return <div className="space-y-1.5" data-testid="budget-split" data-state="ready">
    <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-xs">
      <span className="font-medium">{tx("今天用量构成", "Today's usage by provider")}<span className="ml-1 font-normal text-muted-foreground">{usage.today}{tx("（上海时间）", " (Asia/Shanghai)")}</span></span>
      <span className="font-mono tabular-nums text-muted-foreground">{tx("合计", "Total")} {formatCount(split.total, locale)}</span>
    </div>
    <div className="flex h-2 w-full overflow-hidden rounded-full bg-muted" role="img" aria-label={rows.map((row) => `${row.label} ${shareText(row.value, split.total)}`).join(", ")}>
      {rows.filter((row) => row.value > 0).map((row) => <div key={row.key} className={row.bar} style={{ width: `${(row.value / split.total) * 100}%` }} />)}
    </div>
    <ul className="space-y-0.5 text-xs">
      {rows.map((row) => <li key={row.key} className="flex flex-wrap items-center justify-between gap-x-3" data-testid={`budget-split-${row.key}`}>
        <span className="flex min-w-0 flex-wrap items-center gap-x-1.5">
          <span className={`inline-block h-2 w-2 shrink-0 rounded-sm ${row.bar}`} />
          <span className="whitespace-nowrap font-medium">{row.label}</span>
          {row.detail && <span className="break-all font-mono text-[11px] text-muted-foreground">{row.detail}</span>}
          {row.disabled && <span className="whitespace-nowrap rounded border border-amber-300 px-1 text-[10px] text-amber-800 dark:border-amber-700 dark:text-amber-300">{tx("已停用", "disabled")}</span>}
        </span>
        <span className="ml-auto whitespace-nowrap font-mono tabular-nums">{formatCount(row.value, locale)} <span className="text-muted-foreground">{shareText(row.value, split.total)}</span></span>
      </li>)}
    </ul>
    {!usage.complete && <p className="text-[11px] text-amber-800 dark:text-amber-300">{tx("有账本没读到，数字可能偏低：", "Part of the ledger could not be read, so figures may be low: ")}{incompleteSources(usage)}</p>}
    {usage.at && <p className="text-[11px] text-muted-foreground">{tx("统计于 ", "As of ")}{formatDateTime(usage.at)}</p>}
  </div>;
}
