import { describe, expect, it } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { locales } from "@/i18n/config";
import { GUIDE_STEPS, GUIDE_VIEWS, guideStepTargets, guideSteps, guideViewFor, placeGuideCard } from "@/lib/page-guide";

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

describe("guide steps", () => {
  it("has a step table for every screen and nothing else", () => {
    expect(Object.keys(GUIDE_STEPS).sort()).toEqual([...GUIDE_VIEWS].sort());
  });
  it("walks each memory-bank page panel by panel, opening on the page and closing on the top bar", () => {
    for (const view of GUIDE_VIEWS) {
      const steps = guideSteps(view);
      expect(new Set(steps.map((s) => s.key)).size, view).toBe(steps.length);
      if (view === "welcome" || view === "login") continue;
      expect(steps[0].key).toBe("pageIntro");
      expect(steps[0].anchors[0]).toMatch(/^nav-/);
      expect(steps.at(-1)).toMatchObject({ key: "topBar", shared: true });
      // at least four steps that point inside the page itself
      const inside = steps.filter((s) => !s.shared && !s.key.startsWith("page"));
      expect(inside.length, view).toBeGreaterThanOrEqual(4);
      for (const s of inside) expect(s.anchors.at(-1), `${view}.${s.key}`).toBe("page-main");
    }
  });
});

describe("guide wording", () => {
  it.each(locales)("%s has a title and a body for every step of every screen", (locale) => {
    const guide = catalog(locale).pageGuide;
    for (const key of ["button", "buttonTitle", "prev", "next", "done", "close"]) expect(guide[key], key).toBeTruthy();
    expect(guide.progress).toContain("{current}");
    expect(guide.progress).toContain("{total}");
    expect(Object.keys(guide.views).sort()).toEqual([...GUIDE_VIEWS].sort());
    for (const view of GUIDE_VIEWS) {
      expect(guide.views[view].title, `${view}.title`).toBeTruthy();
      const own = guideSteps(view).filter((s) => !s.shared).map((s) => s.key);
      expect(Object.keys(guide.views[view].steps).sort(), view).toEqual([...own].sort());
      for (const step of guideSteps(view)) {
        const text = step.shared ? guide.shared[step.key] : guide.views[view].steps[step.key];
        expect(text?.title, `${view}.${step.key}.title`).toBeTruthy();
        expect(text?.body?.length, `${view}.${step.key}.body`).toBeGreaterThan(8);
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
  const sources = ["src/components", "src/app"].flatMap((dir) => {
    const walk = (d: string): string[] =>
      readdirSync(join(ROOT, d), { withFileTypes: true }).flatMap((e) =>
        e.isDirectory() ? walk(join(d, e.name)) : e.name.endsWith(".tsx") ? [readFileSync(join(ROOT, d, e.name), "utf-8")] : [],
      );
    return walk(dir);
  }).join("\n");
  // An anchor may be written as a literal attribute, passed through a `guide` prop, or built for sidebar items.
  const count = (name: string) =>
    sources.split(`data-guide="${name}"`).length - 1 + (sources.split(`guide="${name}"`).length - 1 - (sources.split(`data-guide="${name}"`).length - 1)) +
    (sources.split(`? undefined : "${name}"`).length - 1);
  it("every anchor a step points at exists in the source", () => {
    const names = new Set<string>();
    for (const view of GUIDE_VIEWS) for (const step of guideSteps(view)) for (const name of step.anchors) names.add(name);
    for (const name of names) {
      const navItem = name.startsWith("nav-") && sources.includes("data-guide={`nav-${item.id}`}");
      expect(navItem || count(name) >= 1, name).toBe(true);
    }
  });
  it("a panel anchor is defined once, so a step highlights one place", () => {
    for (const view of GUIDE_VIEWS) {
      if (view === "welcome" || view === "login") continue;
      for (const step of guideSteps(view)) {
        if (step.shared || step.key.startsWith("page")) continue;
        expect(count(step.anchors[0]), step.anchors[0]).toBe(1);
      }
    }
  });
  it("turns anchors into selectors, most specific first", () => {
    expect(guideStepTargets({ key: "x", anchors: ["a-b", "page-main"] })).toEqual(['[data-guide="a-b"]', '[data-guide="page-main"]']);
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
