/**
 * Page guide ("引导") model: which guide a screen shows and which element each
 * step points at. The wording lives in the `pageGuide` message namespace so all
 * locales stay in step; this file only holds structure, never copy.
 */

export const GUIDE_VIEWS = [
  "data",
  "agentMemory",
  "knowledge",
  "recall",
  "documents",
  "flow",
  "evaluation",
  "evolution",
  "switches",
  "toolUsage",
  "profile",
  "welcome",
  "login",
] as const;
export type GuideView = (typeof GUIDE_VIEWS)[number];

export const GUIDE_STEP_KEYS = ["s1", "s2", "s3", "s4"] as const;
export type GuideStepKey = (typeof GUIDE_STEP_KEYS)[number];

/** `?view=` values of the bank page, mapped to a guide. */
const VIEW_PARAM_TO_GUIDE: Record<string, GuideView> = {
  data: "data",
  "agent-memory": "agentMemory",
  knowledge: "knowledge",
  recall: "recall",
  documents: "documents",
  flow: "flow",
  // Old bookmarks: both screens were folded into the flow page.
  quality: "flow",
  reflect: "flow",
  eval: "evaluation",
  evolution: "evolution",
  switches: "switches",
  "tool-usage": "toolUsage",
  profile: "profile",
};

/** Sidebar item each bank-page guide belongs to (the `?view=` value). */
const GUIDE_TO_NAV: Partial<Record<GuideView, string>> = {
  data: "data",
  agentMemory: "agent-memory",
  knowledge: "knowledge",
  recall: "recall",
  documents: "documents",
  flow: "flow",
  evaluation: "eval",
  evolution: "evolution",
  switches: "switches",
  toolUsage: "tool-usage",
  profile: "profile",
};

/**
 * Pick the guide for the current location. `pathname` may carry a locale
 * prefix and a base path; only the route shape matters.
 */
export function guideViewFor(pathname: string | null | undefined, viewParam: string | null | undefined): GuideView {
  const path = pathname ?? "";
  if (/\/login(\/|$)/.test(path)) return "login";
  if (!/\/banks\/[^/]+/.test(path)) return "welcome";
  // The bank page opens on its settings screen when no view is given.
  if (!viewParam) return "profile";
  return VIEW_PARAM_TO_GUIDE[viewParam] ?? "profile";
}

const anchor = (name: string) => `[data-guide="${name}"]`;

/**
 * Candidate selectors for one step, most specific first. The overlay uses the
 * first one that is actually visible and falls back to a centered card, so a
 * collapsed sidebar or a screen without tabs never breaks the tour.
 */
export function guideStepTargets(view: GuideView, step: GuideStepKey): string[] {
  if (view === "login") return step === "s3" ? [anchor("guide-button")] : [anchor("login-card")];
  if (view === "welcome") {
    if (step === "s2") return [anchor("bank-switch")];
    if (step === "s4") return [anchor("guide-button")];
    return [anchor("page-main")];
  }
  const nav = GUIDE_TO_NAV[view];
  if (step === "s1") return nav ? [anchor(`nav-${nav}`), anchor("page-main")] : [anchor("page-main")];
  if (step === "s2") return [anchor("page-tabs"), anchor("page-main")];
  return [anchor("page-main")];
}

export interface GuideRect {
  top: number;
  left: number;
  width: number;
  height: number;
}

export interface GuideCardPlacement {
  mode: "anchored" | "corner" | "center";
  top?: number;
  left?: number;
}

/**
 * Where the explanation card goes for a highlighted rectangle. Large targets
 * (a whole page body) keep the card in the bottom corner so it does not hide
 * what it describes; small ones get the card next to them.
 */
export function placeGuideCard(
  rect: GuideRect | null,
  viewport: { width: number; height: number },
  card: { width: number; height: number },
  gap = 14,
): GuideCardPlacement {
  if (!rect) return { mode: "center" };
  const big = rect.width > viewport.width * 0.6 || rect.height > viewport.height * 0.6;
  if (big || viewport.width < card.width + 2 * gap) return { mode: "corner" };
  const clampLeft = (left: number) => Math.max(gap, Math.min(left, viewport.width - card.width - gap));
  const clampTop = (top: number) => Math.max(gap, Math.min(top, viewport.height - card.height - gap));
  const right = rect.left + rect.width + gap;
  if (right + card.width + gap <= viewport.width) return { mode: "anchored", left: right, top: clampTop(rect.top) };
  const below = rect.top + rect.height + gap;
  if (below + card.height + gap <= viewport.height) return { mode: "anchored", left: clampLeft(rect.left), top: below };
  const above = rect.top - gap - card.height;
  if (above >= gap) return { mode: "anchored", left: clampLeft(rect.left), top: above };
  const leftSide = rect.left - gap - card.width;
  if (leftSide >= gap) return { mode: "anchored", left: leftSide, top: clampTop(rect.top) };
  return { mode: "corner" };
}

export const GUIDE_SEEN_KEY = "ep.pageGuide.seen";
