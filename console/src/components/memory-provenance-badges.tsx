"use client";

import type { ProvenanceBadge, ProvenanceTone } from "@/lib/memory-provenance";
import { cn } from "@/lib/utils";

// 记忆的来源与生命周期小标签：详情弹窗与记忆表格行共用，明暗两套配色。
export const PROVENANCE_TONE_CLASS: Record<ProvenanceTone, string> = {
  neutral: "border-border bg-muted text-foreground",
  info: "border-sky-500/20 bg-sky-500/10 text-sky-700 dark:text-sky-300",
  warn: "border-amber-500/25 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  muted: "border-border bg-muted text-muted-foreground",
};

export function ProvenanceBadges({ badges, size = "sm", className, testId = "memory-provenance" }: { badges: ProvenanceBadge[]; size?: "xs" | "sm"; className?: string; testId?: string }) {
  if (!badges.length) return null;
  return <div className={cn("flex flex-wrap gap-1", className)} data-testid={testId} data-i18n-ignore="true">
    {badges.map((badge) => <span key={badge.key} title={badge.hint} data-badge={badge.key}
      className={cn("inline-flex items-center whitespace-nowrap rounded-full border font-medium", size === "xs" ? "px-1.5 py-px text-[10px]" : "px-2 py-0.5 text-[10px]", PROVENANCE_TONE_CLASS[badge.tone] ?? PROVENANCE_TONE_CLASS.neutral)}>
      {badge.label}
    </span>)}
  </div>;
}
