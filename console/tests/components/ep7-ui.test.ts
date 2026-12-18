import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

const intl = vi.hoisted(() => ({ locale: "zh-CN" }));
vi.mock("next-intl", () => ({ useLocale: () => intl.locale, useTranslations: () => (key: string) => key }));

import { Badge, Empty, Gate, Loading, PageHeader, Stat, TONE_BADGE, TruncatedNotice, Unavailable } from "@/components/ep7-ui";
import { ProvenanceBadges } from "@/components/memory-provenance-badges";
import { formatCount, formatDateTime, isChineseLocale, pickText } from "@/lib/ui-text";
import { memoryProvenanceBadges } from "@/lib/memory-provenance";
import type { Ep7State } from "@/lib/use-ep7";

const render = (element: ReturnType<typeof createElement>, locale = "zh-CN") => {
  intl.locale = locale;
  return renderToStaticMarkup(element);
};
const state = <T,>(patch: Partial<Ep7State<T>>): Ep7State<T> => ({ data: null, error: null, loading: false, reload: async () => undefined, ...patch });

describe("ui-text helpers", () => {
  it("treats zh and yue locales as Chinese and everything else as English", () => {
    expect(isChineseLocale("zh-CN")).toBe(true);
    expect(isChineseLocale("zh-TW")).toBe(true);
    expect(isChineseLocale("yue-Hant")).toBe(true);
    expect(isChineseLocale("en")).toBe(false);
    expect(isChineseLocale("ja")).toBe(false);
    expect(pickText("de")("中", "EN")).toBe("EN");
    expect(pickText("zh-CN")("中", "EN")).toBe("中");
  });

  it("adds thousands separators and keeps non-numbers", () => {
    expect(formatCount(34489)).toBe("34,489");
    expect(formatCount("legacy")).toBe("legacy");
    expect(formatCount(null)).toBe("—");
    expect(formatCount(undefined)).toBe("—");
  });

  it("formats ISO time as Shanghai YYYY-MM-DD HH:mm and leaves unparsable values alone", () => {
    expect(formatDateTime("2026-12-18T03:13:00+08:00")).toBe("2026-12-18 03:13");
    expect(formatDateTime("2026-12-17T19:13:09Z", true)).toBe("2026-12-18 03:13:09");
    // 没带时区的串按 UTC 理解，和接口约定一致
    expect(formatDateTime("2026-12-18T03:13:00")).toBe("2026-12-18 11:13");
    expect(formatDateTime("not a date")).toBe("not a date");
    expect(formatDateTime(null)).toBe("—");
  });
});

describe("ep7-ui shared parts", () => {
  it("formats numeric stat values and colours tones in both schemes", () => {
    const html = render(createElement(Stat, { label: "记忆", value: 88482, tone: "warn" }));
    expect(html).toContain("88,482");
    expect(html).toContain("text-amber-600");
    expect(html).toContain("dark:text-amber-400");
  });

  it("gives every badge tone a dark-mode variant", () => {
    for (const tone of ["ok", "warn", "bad", "info"] as const) expect(TONE_BADGE[tone]).toMatch(/dark:/);
    expect(render(createElement(Badge, { tone: "bad", children: "x" }))).toContain("dark:text-red-300");
  });

  it("localizes loading, empty-state, unavailable and refresh copy", () => {
    expect(render(createElement(Loading))).toContain("加载中…");
    expect(render(createElement(Loading), "en")).toContain("Loading…");
    expect(render(createElement(Unavailable, {}), "en")).toContain("The data source could not be read");
    expect(render(createElement(Empty, { children: "空" }))).toContain('data-testid="ep7-empty"');
    const header = render(createElement(PageHeader, { title: "评测", intro: "说明", onReload: () => undefined }), "en");
    expect(header).toContain("Refresh");
    expect(header).toContain("<h1");
  });

  it("shows a partial-data notice with counts when a projection is truncated", () => {
    expect(render(createElement(TruncatedNotice, { shown: 44, total: 88 }))).toContain("显示 44 / 共 88");
    expect(render(createElement(TruncatedNotice, { shown: 44, total: 88 }), "en")).toContain("showing 44 of 88");
    const gated = render(createElement(Gate, { state: state({ data: { available: true, truncated: true } }), children: () => createElement("p", null, "body") }));
    expect(gated).toContain('data-testid="ep7-truncated"');
    expect(gated).toContain("<p>body</p>");
    const whole = render(createElement(Gate, { state: state({ data: { available: true } }), children: () => createElement("p", null, "body") }));
    expect(whole).not.toContain("ep7-truncated");
  });

  it("offers retry on request failures instead of a blank area", () => {
    const html = render(createElement(Gate, { state: state<{ available?: boolean }>({ error: "HTTP 502" }), children: () => null }), "en");
    expect(html).toContain("Request failed");
    expect(html).toContain("HTTP 502");
    expect(html).toContain("Retry");
  });
});

describe("memory provenance badges", () => {
  const memory = { metadata: { ep_source_authority: "assistant_unconfirmed", ep_conflict_with: "m-2" }, superseded_by_id: "m-9" };

  it("keeps Chinese labels by default and offers English through tx", () => {
    expect(memoryProvenanceBadges(memory).map((badge) => badge.label)).toEqual(["助手陈述·用户未确认", "已被取代", "冲突（两条都保留）"]);
    expect(memoryProvenanceBadges(memory, pickText("en")).map((badge) => badge.label)).toEqual(["Assistant statement · unconfirmed", "Superseded", "Conflict (both kept)"]);
  });

  it("renders nothing without badges and a compact row with them", () => {
    expect(render(createElement(ProvenanceBadges, { badges: [] }))).toBe("");
    const html = render(createElement(ProvenanceBadges, { badges: memoryProvenanceBadges(memory), size: "xs", testId: "memory-row-provenance" }));
    expect(html).toContain('data-testid="memory-row-provenance"');
    expect(html).toContain('data-badge="superseded"');
    expect(html).toContain("dark:text-amber-300");
  });
});
