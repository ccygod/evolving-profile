"use client";

import { useCallback, useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { bankApi } from "@/lib/bank-url";
import { pct, summarizeHostGroups, type HostGroup } from "@/lib/ep7";
import { Badge, Empty, Stat } from "@/components/ep7-ui";
import type { LlmRequestByHostResponse } from "@evolving-profile/client";

const PERIODS = [{ value: "1d", label: "今天" }, { value: "7d", label: "近 7 天" }, { value: "30d", label: "近 30 天" }];

type Response = LlmRequestByHostResponse;

/** 宿主归因：模型调用按“哪个宿主、哪个宿主模型触发”汇总。只读，数据来自 API 的 llm-requests/by-host。 */
export function HostAttributionPanel({ bankId }: { bankId: string }) {
  const [period, setPeriod] = useState("7d");
  const [data, setData] = useState<Response | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async (value: string) => {
    setLoading(true);
    try {
      const response = await fetch(bankApi(bankId, `/llm-requests/by-host?period=${value}`), { cache: "no-store" });
      if (!response.ok) throw new Error(response.status === 404 ? "API 还没有升级到带宿主归因接口的版本" : `HTTP ${response.status}`);
      setData(await response.json());
      setError(null);
    } catch (reason) {
      setData(null);
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setLoading(false);
    }
  }, [bankId]);

  useEffect(() => { void load(period); }, [load, period]);

  const summary = data ? summarizeHostGroups(data.groups) : null;
  return <Card data-testid="host-attribution">
    <CardHeader className="flex-row items-center justify-between space-y-0 pb-2">
      <CardTitle className="text-base">宿主归因 <span className="ml-2 text-xs font-normal text-muted-foreground">模型调用按触发它的宿主与宿主模型汇总</span></CardTitle>
      <div className="flex items-center gap-1.5">
        {PERIODS.map((item) => <button key={item.value} type="button" data-testid={`host-period-${item.value}`} onClick={() => setPeriod(item.value)}
          className={`rounded-lg border px-2.5 py-1 text-xs font-medium ${period === item.value ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-accent"}`}>{item.label}</button>)}
        <button type="button" onClick={() => void load(period)} className="rounded-lg border p-1.5 hover:bg-accent" aria-label="刷新"><RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} /></button>
      </div>
    </CardHeader>
    <CardContent className="space-y-3">
      {error && <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">暂无数据：{error}</div>}
      {summary && <>
        <div className="grid gap-3 md:grid-cols-4">
          <Stat label="调用次数" value={summary.calls.toLocaleString()} hint={`失败 ${summary.errors}`} tone={summary.errors ? "warn" : undefined} />
          <Stat label="Token 合计" value={summary.totalTokens.toLocaleString()} />
          <Stat label="已归因的调用" value={summary.attributedShare == null ? "—" : pct(summary.attributedShare, 0)} hint="其余是归因上线前的旧记录" />
          <Stat label="分组数" value={summary.rows.length} />
        </div>
        {summary.rows.length ? <div className="overflow-x-auto"><table className="w-full text-sm" data-testid="host-attribution-table">
          <thead><tr className="text-left text-xs text-muted-foreground"><th className="py-1">宿主</th><th>宿主模型</th><th className="text-right">调用</th><th className="text-right">失败</th><th className="text-right">输入</th><th className="text-right">输出</th><th className="text-right">合计</th><th className="w-40">占比</th></tr></thead>
          <tbody>{summary.rows.map((row) => <tr key={`${row.host_id}|${row.host_model_id}`} className="border-t">
            <td className="py-1.5"><span className="font-medium">{row.label}</span>{row.kind === "background" && <Badge tone="info">后台</Badge>}{row.kind === "legacy" && <Badge>旧记录</Badge>}</td>
            <td className="font-mono text-xs">{row.host_model_id ?? "—"}</td>
            <td className="text-right tabular-nums">{row.count.toLocaleString()}</td><td className={`text-right tabular-nums ${row.errors ? "text-red-600" : ""}`}>{row.errors}</td>
            <td className="text-right tabular-nums">{row.input_tokens.toLocaleString()}</td><td className="text-right tabular-nums">{row.output_tokens.toLocaleString()}</td>
            <td className="text-right font-medium tabular-nums">{row.total_tokens.toLocaleString()}</td>
            <td><div className="h-2 overflow-hidden rounded-full bg-muted"><div className="h-full rounded-full bg-sky-500" style={{ width: `${Math.max(row.share > 0 ? 2 : 0, Math.round(row.share * 100))}%` }} /></div></td>
          </tr>)}</tbody></table></div> : <Empty>这个时间段没有模型调用记录</Empty>}
      </>}
    </CardContent>
  </Card>;
}
