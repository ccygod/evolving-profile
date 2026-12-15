"use client";

import { useCallback, useEffect, useState } from "react";

// 待审提案轮询：每 60 秒、以及窗口重新可见/获得焦点时，查一次哪些提案要用户决定。
// 只读轻量接口 review_pending；侧栏角标、页面标题、审核页“有新提案”横幅共用。
export const KB_PENDING_INTERVAL_MS = 60_000;

export type KbFriction = { count: number; threshold: number; ripe: boolean; by_kind: Record<string, number> };
export type KbPending = { count: number; items: { name: string; title: string; host: string; kind: string; age_days: number }[]; friction?: KbFriction };

export function useKbPending(enabled = true) {
  const [data, setData] = useState<KbPending | null>(null);
  const [checkedAt, setCheckedAt] = useState<Date | null>(null);
  const load = useCallback(async () => {
    try {
      const r = await fetch(`/api/evolving-profile/knowledge?action=review_pending&args=%7B%7D`, { cache: "no-store" });
      if (!r.ok) return;
      setData(await r.json());
      setCheckedAt(new Date());
    } catch { /* 后端暂不可用：保留上次结果 */ }
  }, []);
  useEffect(() => {
    if (!enabled) return;
    void load();
    const id = window.setInterval(() => { if (document.visibilityState === "visible") void load(); }, KB_PENDING_INTERVAL_MS);
    const onShow = () => { if (document.visibilityState === "visible") void load(); };
    document.addEventListener("visibilitychange", onShow);
    window.addEventListener("focus", onShow);
    window.addEventListener("kb-pending-refresh", onShow);
    return () => { window.clearInterval(id); document.removeEventListener("visibilitychange", onShow); window.removeEventListener("focus", onShow); window.removeEventListener("kb-pending-refresh", onShow); };
  }, [enabled, load]);
  return { data, checkedAt, reload: load };
}

// 采纳/拒绝后调用，让侧栏角标立刻更新。
export const notifyKbPendingChanged = () => window.dispatchEvent(new Event("kb-pending-refresh"));
