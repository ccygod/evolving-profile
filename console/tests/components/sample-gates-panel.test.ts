import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { SampleGatesList } from "@/components/sample-gates-panel";
import { EP7_RESOURCES, sampleGateCount, sampleGateWhen, sampleGateWidth, sortSampleGates, type SampleGate } from "@/lib/ep7";

const gate = (id: string, over: Partial<SampleGate> = {}): SampleGate => ({
  id, prd: "K1", title: "夜间配对重放", what_it_unlocks: "配对结果可以当净值证据", current: 50, threshold: 200, unit: "对",
  state: "collecting", blocked_reason: null, rate_per_day: 10, eta_date: "2027-01-03", eta_note: null,
  next_step: "看板自动出数", auto_action: "无需动作", detail: null, ...over,
});
const render = (element: unknown) =>
  renderToStaticMarkup(createElement(NextIntlClientProvider, { locale: "zh", messages: {}, timeZone: "Asia/Shanghai", children: element } as never));

describe("sample gate helpers", () => {
  it("is a read-only resource", () => {
    expect(EP7_RESOURCES).toContain("gates");
  });
  it("draws a bar only when both numbers are known", () => {
    expect(sampleGateWidth(gate("a"))).toBe(25);
    expect(sampleGateWidth(gate("a", { current: 0 }))).toBe(0);
    expect(sampleGateWidth(gate("a", { current: 1 }))).toBe(2);
    expect(sampleGateWidth(gate("a", { current: 900 }))).toBe(100);
    expect(sampleGateWidth(gate("a", { threshold: null }))).toBeNull();
    expect(sampleGateWidth(gate("a", { current: null }))).toBeNull();
  });
  it("never shows a made-up number", () => {
    expect(sampleGateCount(gate("a", { current: null }))).toBe("读不到数据");
    expect(sampleGateCount(gate("a", { threshold: null, current: 7 }))).toBe("7 对（没有门槛）");
    expect(sampleGateCount(gate("a"))).toBe("50 / 200 对");
  });
  it("says when, or why not", () => {
    expect(sampleGateWhen(gate("a"))).toBe("预计 2027-01-03 到线");
    expect(sampleGateWhen(gate("a", { state: "reached", eta_date: null }))).toBe("已到线");
    expect(sampleGateWhen(gate("a", { state: "blocked", eta_date: null, blocked_reason: "重放没在跑" }))).toBe("卡住了：重放没在跑");
    expect(sampleGateWhen(gate("a", { eta_date: null, eta_note: "历史记录还不满一天" }))).toBe("历史记录还不满一天");
  });
  it("puts reached first, then by expected date, stuck and count-only last", () => {
    const rows = sortSampleGates([gate("u", { state: "unknown" }), gate("b", { state: "blocked" }), gate("late", { eta_date: "2027-02-01" }),
      gate("r", { state: "reached" }), gate("soon", { eta_date: "2026-12-30" })]);
    expect(rows.map((row) => row.id)).toEqual(["r", "soon", "late", "b", "u"]);
  });
});

describe("sample gates panel", () => {
  it("renders one line per gate with progress, date or reason, and what happens next", () => {
    const html = render(createElement(SampleGatesList, { data: {
      summary: { total: 2, reached: 0, blocked: 1, next_eta: { id: "a", prd: "K1", title: "夜间配对重放", eta_date: "2027-01-03" } },
      gates: [gate("a"), gate("b", { prd: "K7", title: "注入策略路由", state: "blocked", eta_date: null, blocked_reason: "注入路径还没有调用策略路由" })],
    } }));
    expect(html).toContain('data-testid="sample-gate-a"');
    expect(html).toContain("50 / 200 对");
    expect(html).toContain("预计 2027-01-03 到线");
    expect(html).toContain("卡住了：注入路径还没有调用策略路由");
    expect(html).toContain("到线后：");
    expect(html).toContain("width:25%");
    expect(html).not.toMatch(/审核|批准/);
  });
  it("shows an empty state instead of zeros when there is no data", () => {
    expect(render(createElement(SampleGatesList, { data: { gates: [] } }))).toContain("还没有样本门槛数据");
  });
});
