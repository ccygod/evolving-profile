import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { locales } from "@/i18n/config";
import { GUIDE_STEP_KEYS, GUIDE_VIEWS, guideStepTargets, guideViewFor, placeGuideCard } from "@/lib/page-guide";

const ROOT = join(__dirname, "..", "..");
const catalog = (locale: string) =>
  JSON.parse(readFileSync(join(ROOT, "src", "messages", `${locale}.json`), "utf-8")) as Record<string, any>;

describe("guideViewFor", () => {
  it("maps every sidebar view of the bank page to its own guide", () => {
    const sidebar = readFileSync(join(ROOT, "src", "components", "sidebar.tsx"), "utf-8");
    const ids = [...sidebar.matchAll(/\{ id: "([a-z-]+)", label:/g)].map((m) => m[1]);
    expect(ids.length).toBeGreaterThanOrEqual(11);
    const guides = ids.map((id) => guideViewFor(`/zh-CN/banks/demo`, id));
    expect(new Set(guides).size).toBe(ids.length);
    for (const guide of guides) expect(GUIDE_VIEWS).toContain(guide);
  });
  it("keeps old bookmarks and unknown views on a real guide", () => {
    expect(guideViewFor("/en/banks/demo", "quality")).toBe("flow");
    expect(guideViewFor("/en/banks/demo", "reflect")).toBe("flow");
    expect(guideViewFor("/en/banks/demo", null)).toBe("profile");
    expect(guideViewFor("/en/banks/demo", "no-such-view")).toBe("profile");
  });
  it("recognises the screens outside a bank, with or without a locale or base path", () => {
    expect(guideViewFor("/zh-CN/login", null)).toBe("login");
    expect(guideViewFor("/console/login", "data")).toBe("login");
    expect(guideViewFor("/en/dashboard", null)).toBe("welcome");
    expect(guideViewFor("/", null)).toBe("welcome");
    expect(guideViewFor(null, null)).toBe("welcome");
  });
});

describe("guide wording", () => {
  it.each(locales)("%s explains every screen in four steps", (locale) => {
    const guide = catalog(locale).pageGuide;
    for (const key of ["button", "buttonTitle", "prev", "next", "done", "close"]) expect(guide[key], key).toBeTruthy();
    expect(guide.progress).toContain("{current}");
    expect(guide.progress).toContain("{total}");
    expect(Object.keys(guide.views).sort()).toEqual([...GUIDE_VIEWS].sort());
    for (const view of GUIDE_VIEWS) {
      expect(guide.views[view].title, `${view}.title`).toBeTruthy();
      for (const step of GUIDE_STEP_KEYS) {
        expect(guide.views[view][step].title, `${view}.${step}.title`).toBeTruthy();
        expect(guide.views[view][step].body.length, `${view}.${step}.body`).toBeGreaterThan(8);
      }
    }
  });
  it("never tells the user to approve knowledge-base content", () => {
    for (const locale of ["zh-CN", "zh-TW", "yue-Hant"]) {
      const text = JSON.stringify(catalog(locale).pageGuide.views.knowledge);
      expect(text).not.toMatch(/等你审核|待你审核|请你审核|等你審核|待你審核|請你審核/);
    }
  });
});

describe("guide anchors", () => {
  it("every anchor a step points at exists in the source", () => {
    const sources = ["src/components", "src/app"].flatMap((dir) => {
      const walk = (d: string): string[] =>
        readdirSync(join(ROOT, d), { withFileTypes: true }).flatMap((e) =>
          e.isDirectory() ? walk(join(d, e.name)) : e.name.endsWith(".tsx") ? [readFileSync(join(ROOT, d, e.name), "utf-8")] : [],
        );
      return walk(dir);
    }).join("\n");
    const names = new Set<string>();
    for (const view of GUIDE_VIEWS)
      for (const step of GUIDE_STEP_KEYS)
        for (const selector of guideStepTargets(view, step)) names.add(selector.match(/data-guide="([^"]+)"/)![1]);
    for (const name of names) {
      const literal = sources.includes(`data-guide="${name}"`);
      const navItem = name.startsWith("nav-") && sources.includes("data-guide={`nav-${item.id}`}");
      expect(literal || navItem, name).toBe(true);
    }
  });
  it("always falls back to something on the page", () => {
    for (const view of GUIDE_VIEWS) for (const step of GUIDE_STEP_KEYS) expect(guideStepTargets(view, step).length).toBeGreaterThan(0);
  });
});

describe("placeGuideCard", () => {
  const viewport = { width: 1280, height: 800 };
  const card = { width: 360, height: 240 };
  it("centers the card when nothing is highlighted", () => {
    expect(placeGuideCard(null, viewport, card).mode).toBe("center");
  });
  it("keeps the card out of the way of a page-sized target", () => {
    expect(placeGuideCard({ top: 60, left: 240, width: 1030, height: 730 }, viewport, card).mode).toBe("corner");
  });
  it("puts the card beside a small target and inside the viewport", () => {
    const beside = placeGuideCard({ top: 120, left: 8, width: 216, height: 36 }, viewport, card);
    expect(beside).toMatchObject({ mode: "anchored", left: 238 });
    const nearRight = placeGuideCard({ top: 10, left: 1180, width: 80, height: 36 }, viewport, card);
    expect(nearRight.mode).toBe("anchored");
    expect(nearRight.left! + card.width).toBeLessThanOrEqual(viewport.width);
    const nearBottom = placeGuideCard({ top: 760, left: 8, width: 216, height: 36 }, viewport, card);
    expect(nearBottom.top! + card.height).toBeLessThanOrEqual(viewport.height);
  });
  it("uses the corner on a screen too narrow for the card", () => {
    expect(placeGuideCard({ top: 10, left: 10, width: 80, height: 30 }, { width: 360, height: 700 }, card).mode).toBe("corner");
  });
});
