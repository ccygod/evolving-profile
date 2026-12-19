import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { CheckupBody } from "@/components/human-checkup-view";
import { answerText, checkupColor, frequencyKey, sortCheckupItems, statusKey, type CheckupItem, type CheckupView } from "@/lib/human-checkup";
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
  week_questions: 3, weekly_question_cap: 15, max_questions_per_claim: 10, frequency_enabled: true,
  claim: { ids: ["hc-b"], questions: 1, left_items: 1, left_questions: 1 },
  prompt_all: "【第一部分】全部", rules: [
    { id: "calibration_sample", category: "calibration", enabled: false, priority: 1, when: "随机抽 4%，每周最多 2 条", exit: "抽查结果连续 20 次都和系统一致，抽样比例减半", expire_days: 14,
      frequency: { level: 0, levels: [1, 0.5], ratio: 1, streak: 3, step: 20, can_step_down: true } },
    { id: "taste_rule", category: "user_only", enabled: true, priority: 2, when: "自动修订的文字涉及口味与取舍（含“偏好”、“喜欢”之一）", exit: "你连续 20 次都认为改得对，就改成只问一半", expire_days: 14,
      frequency: { level: 3, levels: [1, 0.5, 0.25, 0], ratio: 0, streak: 0, step: 20, can_step_down: false } },
    { id: "delayed_review", category: "delayed", enabled: true, priority: 1, when: "一条自动修订生效满 14 天", exit: "—", expire_days: 14,
      frequency: { level: 1, levels: [1, 0.5, 0.25, 0], ratio: 0.5, streak: 7, step: 20, can_step_down: true } },
  ],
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
  it("maps the frequency ratio to a label key", () => {
    expect(frequencyKey(1)).toEqual({ key: "all" });
    expect(frequencyKey(0.5)).toEqual({ key: "half" });
    expect(frequencyKey(0.25)).toEqual({ key: "quarter" });
    expect(frequencyKey(0)).toEqual({ key: "calibrationOnly" });
    expect(frequencyKey(0.1)).toEqual({ key: "percent", pct: 10 });
    expect(frequencyKey(undefined)).toEqual({ key: "all" });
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
  it("shows items and questions this week, what is left for next time, frequency levels and new types", () => {
    const html = render(createElement(CheckupBody, { data: view({ items: [item("hc-a", { questions: [{ qid: "q1", type: "pick4", text: "回想最近几次", options: [{ key: "A", text: "一直是这样" }, { key: "B", text: "只是那一次" }, { key: "C", text: "以前常这样，但以后想改" }, { key: "D", text: "不对" }] }] })] }) }));
    expect(html).toContain("2/10 条 · 3/15 题");
    expect(html).toContain("还剩 1 条（1 道）留到下次再清");
    expect(html).toContain("只走校准抽样");
    expect(html).toContain("只问一半");
    expect(html).toContain("连续一致 7/20");
    expect(html).toContain("14 天没测就过期");
    expect(html).toContain("延迟回看");
    expect(html.match(/data-testid="checkup-rule-frequency"/g)).toHaveLength(3);
  });
  it("rule table text carries no config key names", () => {
    const html = render(createElement(CheckupBody, { data: view() }));
    const names = ["window_days", "min_changes", "max_sources", "tie_band", "taste_markers", "global_doc_markers", "rate", "max_per_week", "idle_days", "batch"];
    for (const name of names) expect(html).not.toContain(name);
    // 配置文件里的 when / exit：去掉 {参数} 占位（服务端会换成实际数值）后，不应再露出参数英文名
    const config = JSON.parse(readFileSync(join(__dirname, "..", "..", "..", "config", "human-checkup.json"), "utf-8"));
    for (const rule of config.rules) {
      const params = Object.keys(rule.params ?? {});
      for (const field of ["when", "exit"]) {
        const text = String(rule[field]);
        const placeholders = [...text.matchAll(/\{([a-z_]+)\}/g)].map((m) => m[1]);
        for (const key of placeholders) expect([...params, "step", "recover_window", "recover_disagree"]).toContain(key);
        const bare = text.replace(/\{[a-z_]+\}/g, "");
        for (const name of [...names, ...params]) expect(bare).not.toContain(name);
      }
    }
  });
  it("renders in every locale", () => {
    for (const locale of ["en", "ja", "ko", "de", "fr", "es", "pt", "zh-TW", "yue-Hant"]) {
      const html = render(createElement(CheckupBody, { data: view() }), locale);
      expect(html).toContain(messages(locale).humanCheckup.copyAll);
      expect(html).toContain(messages(locale).humanCheckup.freq.calibrationOnly);
    }
  });
});
