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
  return { data, error, loading, reload };
}
