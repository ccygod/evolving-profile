import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { CheckupBody } from "@/components/human-checkup-view";
import { answerText, checkupColor, sortCheckupItems, statusKey, type CheckupItem, type CheckupView } from "@/lib/human-checkup";
import { EP7_RESOURCES } from "@/lib/ep7";
import { GUIDE_STEPS, guideViewFor } from "@/lib/page-guide";

const messages = (locale: string) => JSON.parse(readFileSync(join(__dirname, "..", "..", "src", "messages", `${locale}.json`), "utf-8"));
const render = (element: unknown, locale = "zh-CN") =>
  renderToStaticMarkup(createElement(NextIntlClientProvider, { locale, messages: messages(locale), timeZone: "Asia/Shanghai", children: element } as never));

const item = (id: string, over: Partial<CheckupItem> = {}): CheckupItem => ({
  id, created_at: "2026-03-01T00:00:00+00:00", rule: "judge_disagreement", category: "uncertain", reason: "两个回答哪个更好，系统的裁判自己也说不准",
  priority: 2, status: "pending", wait_days: 4, prompt: `【第一部分：给你（Agent）的操作说明】${id}`,
  questions: [{ qid: "q1", type: "pick3", text: "同一个问题，两个回答哪个更好？回答甲：“虚构甲” 回答乙：“虚构乙”", options: [{ key: "A", text: "回答甲更好" }, { key: "B", text: "回答乙更好" }, { key: "C", text: "差不多" }] }],
  ...over,
});
const view = (over: Partial<CheckupView> = {}): CheckupView => ({
  available: true, enabled: true, count: 2, color: "orange", oldest_wait_days: 4, weekly_cap: 10, week_used: 2,
  items: [item("hc-a"), item("hc-b", { priority: 3, category: "incident", reason: "这条修订刚被系统自动退回过" })],
  history: [item("hc-old", { status: "done", answers: { q1: { choice: "C", note: "都行" } }, summary: "两边差不多，已写入人工配对标注", submitted_by: "codex" })],
  prompt_all: "【第一部分】全部", rules: [{ id: "calibration_sample", category: "calibration", enabled: false, priority: 1, when: "随机抽", exit: "常驻" }],
  ...over,
});

describe("human checkup helpers", () => {
  it("is a read-only ep7 resource with its own guide", () => {
    expect(EP7_RESOURCES).toContain("checkup");
    expect(guideViewFor("/zh-CN/banks/b1", "checkup")).toBe("humanCheckup");
    expect(GUIDE_STEPS.humanCheckup[0].anchors).toContain("nav-checkup");
  });
  it("colours: none when unknown or off, green at zero, red only when the service says so", () => {
    expect(checkupColor(null)).toBeNull();
    expect(checkupColor(view({ enabled: false }))).toBeNull();
    expect(checkupColor(view({ available: false }))).toBeNull();
    expect(checkupColor(view({ count: 0, color: "green" }))).toBe("green");
    expect(checkupColor(view())).toBe("orange");
    expect(checkupColor(view({ color: "red" }))).toBe("red");
  });
  it("sorts by priority then age, and reads answers", () => {
    expect(sortCheckupItems(view().items!).map((row) => row.id)).toEqual(["hc-b", "hc-a"]);
    expect(answerText(item("x").questions[0], { choice: "C" })).toBe("C. 差不多");
    expect(statusKey("weird")).toBe("pending");
  });
});

describe("human checkup page", () => {
  it("shows count, reasons, copy buttons and the colour rule", () => {
    const html = render(createElement(CheckupBody, { data: view() }));
    expect(html).toContain("等你判断");
    expect(html).toContain("这条修订刚被系统自动退回过");
    expect(html).toContain('data-testid="checkup-copy-all"');
    expect(html.match(/data-testid="checkup-copy-one"/g)).toHaveLength(2);
    expect(html).toContain("颜色规则");
    expect(html).toContain("已关闭");
    expect(html).not.toMatch(/审核|批准/);
  });
  it("says so when nothing waits or the feature is off", () => {
    expect(render(createElement(CheckupBody, { data: view({ count: 0, color: "green", items: [], prompt_all: null }) }))).toContain("现在没有需要你判断的事");
    expect(render(createElement(CheckupBody, { data: view({ enabled: false }) }))).toContain("EP_HUMAN_CHECKUP=off");
  });
  it("renders in every locale", () => {
    for (const locale of ["en", "ja", "ko", "de", "fr", "es", "pt", "zh-TW", "yue-Hant"]) {
      expect(render(createElement(CheckupBody, { data: view() }), locale)).toContain(messages(locale).humanCheckup.copyAll);
    }
  });
});
