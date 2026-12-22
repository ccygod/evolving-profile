"use client";

import { useCallback, useEffect, useState } from "react";
import type { Ep7Resource, Json } from "@/lib/ep7";

export type Ep7State<T = Json> = { data: T | null; error: string | null; loading: boolean; reload: () => Promise<void> };

export function useEp7<T = Json>(resource: Ep7Resource): Ep7State<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const response = await fetch(`/api/evolving-profile/ep7/${resource}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      setData(await response.json());
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setLoading(false);
    }
  }, [resource]);
  useEffect(() => { void reload(); }, [reload]);
  // 状态服务先给了上次的结果、正在后台重算：稍后静默再取一次
  const refreshing = (data as Json | null)?.refreshing === true;
  useEffect(() => {
    if (!refreshing) return;
    const id = window.setTimeout(async () => {
      try {
        const response = await fetch(`/api/evolving-profile/ep7/${resource}`, { cache: "no-store" });
        if (response.ok) setData(await response.json());
      } catch { /* 保留已显示的结果 */ }
    }, 4000);
    return () => window.clearTimeout(id);
  }, [data, refreshing, resource]);
  return { data, error, loading, reload };
}
