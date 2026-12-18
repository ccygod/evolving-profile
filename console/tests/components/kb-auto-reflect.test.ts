import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { join } from "node:path";

vi.mock("next-intl", () => ({ useLocale: () => "zh-CN", useTranslations: () => (key: string) => key }));

import { AutoReflectPanel, autoReflectHeadline } from "@/components/knowledge-plane-view";

const friction = { count: 7, threshold: 5, ripe: true, by_kind: { gap: 3, correction: 4 } };
const run = {
  id: "ar-1", at: "2026-12-18T04:31:00+08:00", trigger: "schedule", status: "applied", signal_count: 7, tokens: { total: 12000 },
  skipped_notes: [{ note: "n-00000009", why: "单次纠正，证据不足" }], drafter: { model: "gpt-x" }, reviewer: { model: "qwen-y" }, pairing: { same_family: false, label: "异家族互审" },
  batches: [
    { target_kb_id: "kb-meta-003", title: "收窄查重条目", summary: "NARROW g-01", status: "applied", commit: "abc1234", undoable: true, undone: false,
      sources: ["note:n-00000001"], review: { verdict: "approve", reason: "依据充分", by: { model: "qwen-y" } },
      checks: { evidence: { basis: "not_required" }, mechanical: { ok: true }, live_rules: [3, 3] },
      golden: { before: { hit_at_3_count: 5 }, after: { hit_at_3_count: 5 } } },
    { target_kb_id: "kb-20261213-004", title: "新增一条", summary: "ADD g-03", status: "review_rejected", reason: "互审驳回：证据不够",
      review: { verdict: "reject", reason: "证据不够", by: { model: "qwen-y" } } },
  ],
};
const ar = { enabled: true, undo_window_hours: 168, applied_open: 1, runs: [run], last_run: run,
  next: { state: "unchanged", text: "信号和上次自动复盘时一样（上次没有可生效的修订），有新信号或 2026-12-25 后再试。" } };

describe("knowledge base auto reflect panel", () => {
  it("states facts instead of asking the user to start or review anything", () => {
    const text = autoReflectHeadline(friction, ar);
    expect(text).toContain("攒了 7 条没处理的摩擦信号（没覆盖 3、用户纠正 4）");
    expect(text).toContain("生效 1 批，未生效 1 批");
    expect(text).toContain("可在下方一键撤销");
    expect(text).not.toContain("复盘一下知识库");
    expect(text).not.toContain("审核");
  });

  it("lists what ran, who drafted and reviewed, gate results and an undo button", () => {
    const html = renderToStaticMarkup(createElement(AutoReflectPanel, { friction, ar, onUndo: async () => undefined }));
    expect(html).toContain("自动复盘记录");
    expect(html).toContain("起草 gpt-x → 互审 qwen-y");
    expect(html).toContain("互审驳回，未生效");
    expect(html).toContain("机械检查 通过");
    expect(html).toContain("回归题 前3命中 5 → 5");
    expect(html).toContain("n-00000001");
    expect(html).toContain("撤销");
    expect(html).toContain("7 天内可一键撤销");
    expect(html).not.toContain("同家族互审");
    expect(html).toContain("判定暂不处理的信号 1 条");
  });

  it("labels same-family review honestly and hides undo once undone", () => {
    const same = { ...run, pairing: { same_family: true }, batches: [{ ...run.batches[0], undone: true, undoable: false }] };
    const html = renderToStaticMarkup(createElement(AutoReflectPanel, { friction, ar: { ...ar, runs: [same], last_run: same, applied_open: 0 } }));
    expect(html).toContain("同家族互审");
    expect(html).toContain("已撤销");
  });

  it("no longer tells the user to say anything in a chat", () => {
    const source = readFileSync(join(__dirname, "../../src/components/knowledge-plane-view.tsx"), "utf8");
    expect(source).not.toContain("在任意 AI 对话里说");
    expect(source).not.toContain("该复盘了");
  });
});
