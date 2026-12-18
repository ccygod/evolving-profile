"use client";

import { useLocale } from "next-intl";
import { formatEpDateTime } from "@/lib/time-zone";

/**
 * 界面文案的双语选择：中文为准，其他语言一律给英文（与侧栏、链路页的 `english` 写法同一口径）。
 * 只用于界面上的固定文案；记忆正文、接口返回的说明文字不经过这里。
 */
export function isChineseLocale(locale: string | null | undefined): boolean {
  return /^(zh|yue)/i.test(String(locale ?? ""));
}

export type Tx = (zh: string, en: string) => string;

export function pickText(locale: string | null | undefined): Tx {
  const zh = isChineseLocale(locale);
  return (zhText, enText) => (zh ? zhText : enText);
}

/** 组件里用：`const tx = useTx(); tx("刷新", "Refresh")`。 */
export function useTx(): Tx {
  return pickText(useLocale());
}

/** 数字统一加千分位；非数字原样返回，空值给破折号。 */
export function formatCount(value: unknown, locale?: string): string {
  if (value == null || value === "") return "—";
  if (typeof value === "number" && Number.isFinite(value)) return value.toLocaleString(locale && isChineseLocale(locale) ? "zh-CN" : "en-US");
  return String(value);
}

/** ISO 时间统一成 `YYYY-MM-DD HH:mm`（Asia/Shanghai，不跟浏览器时区），解析不了就原样返回。 */
export function formatDateTime(value: unknown, withSeconds = false): string {
  return formatEpDateTime(value, withSeconds);
}
