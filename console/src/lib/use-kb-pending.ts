"use client";

import { useCallback, useEffect, useState } from "react";

// 待审提案轮询：每 60 秒、以及窗口重新可见/获得焦点时，查一次哪些提案要用户决定。
// 只读轻量接口 review_pending；侧栏角标、页面标题、审核页“有新提案”横幅共用。
export const KB_PENDING_INTERVAL_MS = 60_000;

export type KbPending = { count: number; items: { name: string; title: string; host: string; kind: string; age_days: number }[] };

export function useKbPending(enabled = true) {
  const [data, setData] = useState<KbPending | null>(null);
  const [checkedAt, setCheckedAt] = useState<Date | null>(null);
  const load = useCallback(async () => {
    try {
      const r = await fetch(`/api/evolving-profile/knowledge?action=review_pending&args=%7B%7D`, { cache: "no-store" });
      if (!r.ok) return;
      const next: KbPending = await r.json();
      desktopNotifyNew(next);
      setData(next);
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

// 浏览器桌面通知：出现之前没提醒过的待审提案时弹一次（用 localStorage 记已提醒的，避免多个标签页重复弹）。
const SEEN_KEY = "kb-pending-notified";
function desktopNotifyNew(p: KbPending) {
  if (typeof window === "undefined" || !("Notification" in window)) return;
  let seen: string[] = [];
  try { seen = JSON.parse(localStorage.getItem(SEEN_KEY) || "[]"); } catch { /* ignore */ }
  const fresh = p.items.filter((x) => !seen.includes(x.name));
  localStorage.setItem(SEEN_KEY, JSON.stringify(p.items.map((x) => x.name)));
  if (!fresh.length || Notification.permission !== "granted") return;
  const n = new Notification("EP 知识库：有提案等你审核", {
    body: fresh.slice(0, 3).map((x) => `「${x.title}」`).join("、") + (fresh.length > 3 ? ` 等 ${fresh.length} 条` : ""),
    tag: "kb-pending",
  });
  n.onclick = () => { window.focus(); n.close(); };
}

export function desktopNotifyState(): "unsupported" | NotificationPermission {
  return typeof window === "undefined" || !("Notification" in window) ? "unsupported" : Notification.permission;
}

export async function enableDesktopNotify(): Promise<NotificationPermission | "unsupported"> {
  if (!("Notification" in window)) return "unsupported";
  const r = await Notification.requestPermission();
  if (r === "granted") new Notification("EP 知识库：桌面提醒已开启", { body: "以后有提案等你审核时，会在这里弹出提醒。", tag: "kb-pending-test" });
  return r;
}

// 采纳/拒绝后调用，让侧栏角标立刻更新。
export const notifyKbPendingChanged = () => window.dispatchEvent(new Event("kb-pending-refresh"));
