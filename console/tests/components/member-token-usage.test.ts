import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { BudgetMemberSplit, ProviderUsage } from "@/components/member-token-usage";
import { groupForSlot, memberUsageOf, shareText, usageRows, usageSplit } from "@/lib/member-usage";

const group = (key: string, slot: number | null, role: string, over: Record<string, unknown> = {}) => ({
  key, slot, role, label: key, name: null, model: "m", status: "active", disabled_reason: null,
  input_tokens: 0, output_tokens: 0, total_tokens: 0, calls: 0, failed: 0, fallback_calls: 0, estimated_calls: 0, ...over,
});
const windowOf = (groups: unknown[]) => ({ start_day: "2026-12-18", end_day: "2026-12-18", groups, total: {}, by_model: [] });
const budget = (over: Record<string, unknown> = {}) => ({
  available: true,
  member_usage: {
    available: true, complete: true, today: "2026-12-18", at: "2026-12-18T06:00:00+00:00", sources: { db: { available: true }, offledger: { available: true } }, chain: [],
    windows: {
      today: windowOf([
        group("primary", 0, "primary", { input_tokens: 1234567, output_tokens: 89012, total_tokens: 1323579, calls: 3210, failed: 2 }),
        group("fallback_1", 1, "fallback", { status: "disabled", disabled_reason: "已停用（地址不是接口地址）" }),
        group("fallback_2", 2, "fallback", { input_tokens: 5000, output_tokens: 500, total_tokens: 5500, calls: 7, fallback_calls: 7 }),
        group("legacy_unclassified", null, "other", { total_tokens: 700, calls: 4 }),
      ]),
      d7: windowOf([group("primary", 0, "primary", { total_tokens: 9999999 }), group("fallback_1", 1, "fallback", { status: "disabled", disabled_reason: "已停用（地址不是接口地址）" }), group("fallback_2", 2, "fallback")]),
      d14: windowOf([group("primary", 0, "primary")]),
    },
    ...over,
  },
});
const state = (data: unknown, extra: Record<string, unknown> = {}) => ({ data, error: null, loading: false, reload: async () => {}, ...extra }) as never;
const render = (locale: string, element: unknown) =>
  renderToStaticMarkup(createElement(NextIntlClientProvider, { locale, messages: {}, timeZone: "Asia/Shanghai", children: element } as never));

describe("member usage helpers", () => {
  it("treats missing, unavailable or partial data as unknown, never as zero", () => {
    expect(memberUsageOf(null)).toBeNull();
    expect(memberUsageOf({ available: false })).toBeNull();
    expect(memberUsageOf({ member_usage: { available: false, reason: "x" } })).toBeNull();
    const broken = budget();
    (broken.member_usage.windows.today.groups[0] as Record<string, unknown>).total_tokens = null;
    expect(memberUsageOf(broken)).toBeNull();
  });
  it("splits today's total into primary, fallback, outside the chain and unclassified", () => {
    const usage = memberUsageOf(budget());
    expect(usageSplit(usage)).toEqual({ primary: 1323579, fallback: 5500, other: 0, legacy: 700, total: 1329779 });
    expect(groupForSlot(usage, "today", 2)?.calls).toBe(7);
    expect(groupForSlot(usage, "today", 9)).toBeNull();
    expect(shareText(0, 0)).toBe("—");
  });
});

describe("provider usage on the provider cards", () => {
  it.each(["zh-CN", "en"])("shows input, output, total and calls with thousands separators in %s", (locale) => {
    const html = render(locale, createElement(ProviderUsage, { state: state(budget()), slot: 0 }));
    expect(html).toContain("1,234,567");
    expect(html).toContain("89,012");
    expect(html).toContain("1,323,579");
    expect(html).toContain("3,210");
    expect(html).toContain("9,999,999");
    if (locale === "en") expect(html).not.toMatch(/[㐀-鿿]/u);
  });
  it("shows the disabled fallback as disabled with its usage of zero", () => {
    const html = render("zh-CN", createElement(ProviderUsage, { state: state(budget()), slot: 1 }));
    expect(html).toContain("已停用（地址不是接口地址）");
    expect(html).toContain('data-testid="provider-disabled"');
  });
  it("says unknown, not zero, when the status service cannot be read", () => {
    for (const bad of [state(null, { error: "HTTP 502" }), state({ available: false, reason: "状态服务不可达" }), state({ member_usage: { available: false } })]) {
      const html = render("zh-CN", createElement(ProviderUsage, { state: bad, slot: 0 }));
      expect(html).toContain("用量未知");
      expect(html).toContain('data-state="unknown"');
      expect(html).not.toContain("1,323,579");
      expect(html).not.toMatch(/>0</);
    }
  });
  it("explains a card that is new and not saved yet", () => {
    expect(render("en", createElement(ProviderUsage, { state: state(budget()), slot: null }))).toContain("not saved yet");
  });
  it("warns when part of the ledger could not be read", () => {
    const html = render("en", createElement(ProviderUsage, { state: state(budget({ complete: false, sources: { db: { available: false, reason: "connect" }, offledger: { available: true } } })), slot: 0 }));
    expect(html).toContain("may be low");
    expect(html).toContain("API: connect");
  });
});

describe("daily budget split", () => {
  it("shows how much of today's total went to the primary and to the fallbacks", () => {
    const html = render("zh-CN", createElement(BudgetMemberSplit, { state: state(budget()) }));
    expect(html).toContain("今天用量构成");
    expect(html).toContain("1,323,579");
    expect(html).toContain("5,500");
    expect(html).toContain("未归类（旧记录）");
    expect(html).toContain("上海时间");
    expect(html).toContain("dark:");
  });
  it("lists the primary and every fallback on its own row, with provider name and model", () => {
    const three = budget();
    three.member_usage.windows.today = windowOf([
      group("primary", 0, "primary", { name: "prov-a", model: "model-a", total_tokens: 900 }),
      group("fallback_1", 1, "fallback", { name: "prov-b", model: "model-b", status: "disabled" }),
      group("fallback_2", 2, "fallback", { name: "prov-c", model: "model-c", total_tokens: 60 }),
      group("fallback_3", 3, "fallback", { name: "prov-d", model: "model-d", total_tokens: 40 }),
      group("fallback_unspecified", null, "fallback", { total_tokens: 0 }),
    ]) as never;
    const rows = usageRows(memberUsageOf(three))!;
    expect(rows.map((row) => [row.kind, row.slot, row.value])).toEqual([["primary", 0, 900], ["fallback", 1, 0], ["fallback", 2, 60], ["fallback", 3, 40]]);
    const html = render("zh-CN", createElement(BudgetMemberSplit, { state: state(three) }));
    for (const text of ["主供应商", "备用供应商 1", "备用供应商 2", "备用供应商 3", "prov-a · model-a", "prov-d · model-d", "已停用"]) expect(html).toContain(text);
    expect(html).not.toContain("分不出第几个");
    const english = render("en", createElement(BudgetMemberSplit, { state: state(three) }));
    expect(english).toContain("Fallback 3");
    expect(english).not.toMatch(/[㐀-鿿]/u);
  });
  it("shows unknown when usage cannot be read", () => {
    const html = render("en", createElement(BudgetMemberSplit, { state: state(null, { error: "HTTP 500" }) }));
    expect(html).toContain("unknown");
    expect(html).not.toMatch(/[㐀-鿿]/u);
  });
});
