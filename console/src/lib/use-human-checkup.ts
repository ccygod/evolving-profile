"use client";

import { useCallback, useEffect, useState } from "react";
import type { CheckupView } from "@/lib/human-checkup";

// 侧栏角标：每 60 秒、以及窗口重新可见时，查一次待测条数与颜色（只读）。
const CHECKUP_INTERVAL_MS = 60_000;

export function useHumanCheckup(enabled = true) {
  const [data, setData] = useState<CheckupView | null>(null);
  const load = useCallback(async () => {
    try {
      const response = await fetch("/api/evolving-profile/ep7/checkup", { cache: "no-store" });
      if (!response.ok) return;
      setData(await response.json());
    } catch { /* 状态服务暂不可用：保留上次结果 */ }
  }, []);
  useEffect(() => {
    if (!enabled) return;
    void load();
    const id = window.setInterval(() => { if (document.visibilityState === "visible") void load(); }, CHECKUP_INTERVAL_MS);
    const onShow = () => { if (document.visibilityState === "visible") void load(); };
    document.addEventListener("visibilitychange", onShow);
    return () => { window.clearInterval(id); document.removeEventListener("visibilitychange", onShow); };
  }, [enabled, load]);
  return { data, reload: load };
}
