"use client";
import { useEffect, useState } from "react";
import type { DeliveredMemory } from "@/lib/delivered-memories.server";

type Answer = { found: boolean; items: DeliveredMemory[] };

/** The memories one prompt was given, before the diagram that says how they were found. */
export function DeliveredMemories({ promptId, english }: { promptId: string; english: boolean }) {
  const [answer, setAnswer] = useState<Answer | "error" | null>(null);
  useEffect(() => {
    if (!promptId) return;
    const control = new AbortController();
    setAnswer(null);
    fetch(`/api/evolving-profile/delivered-memories/${encodeURIComponent(promptId)}`, { cache: "no-store", signal: control.signal })
      .then((response) => (response.ok ? response.json() : Promise.reject(new Error(String(response.status)))))
      .then(setAnswer)
      .catch((error) => { if (error?.name !== "AbortError") setAnswer("error"); });
    return () => control.abort();
  }, [promptId]);
  const t = (zh: string, en: string) => (english ? en : zh);
  const items = answer && answer !== "error" ? answer.items : [];
  return (
    <section className="mb-4 rounded-xl border border-border p-4" aria-label={t("这次送了哪些记忆", "Memories given to this prompt")}>
      <h3 className="text-sm font-semibold">{t("这次送了哪些记忆", "Memories given to this prompt")}{items.length ? ` · ${items.length}` : ""}</h3>
      {answer === null ? <p className="mt-2 text-xs text-muted-foreground">{t("正在读取…", "Loading…")}</p>
        : answer === "error" ? <p className="mt-2 text-xs text-destructive">{t("读取失败，请刷新再试。", "Could not be read. Please reload.")}</p>
        : !answer.found ? <p className="mt-2 text-xs text-muted-foreground">{t("没有留下这次的记录：较早的提问，记录已按保留期清理；或当时没有触发自动送记忆。", "No record: it is past the retention period, or nothing was sent automatically.")}</p>
        : !items.length ? <p className="mt-2 text-xs text-muted-foreground">{t("这次没有送历史记忆。", "No memory was given to this prompt.")}</p>
        : <ul className="mt-2 divide-y divide-border">
            {items.map((item) => (
              <li key={item.id} className="py-2 text-sm leading-6">
                <p data-i18n-ignore="true" className="whitespace-pre-wrap break-words">{item.text}</p>
                <p data-i18n-ignore="true" className="text-xs text-muted-foreground">{[item.said_at ? new Date(item.said_at).toLocaleDateString(english ? "en-CA" : "zh-CN", { timeZone: "Asia/Shanghai" }) : null, item.reason].filter(Boolean).join(" · ")}</p>
              </li>
            ))}
          </ul>}
    </section>
  );
}
