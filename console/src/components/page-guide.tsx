"use client";

import * as React from "react";
import { createPortal } from "react-dom";
import { useTranslations } from "next-intl";
import { GraduationCap, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  GUIDE_SEEN_KEY,
  guideStepTargets,
  guideSteps,
  placeGuideCard,
  type GuideRect,
  type GuideView,
} from "@/lib/page-guide";

const CARD_WIDTH = 360;
const PAD = 6;
const SHADE = "bg-slate-950/60";

function visibleRect(selectors: string[]): { el: HTMLElement; rect: GuideRect } | null {
  for (const selector of selectors) {
    const el = document.querySelector<HTMLElement>(selector);
    if (!el) continue;
    const box = el.getBoundingClientRect();
    if (box.width < 4 || box.height < 4) continue;
    return { el, rect: { top: box.top, left: box.left, width: box.width, height: box.height } };
  }
  return null;
}

/** Clip a rectangle to the viewport so a tall page body still gets a visible frame. */
function clipToViewport(rect: GuideRect): GuideRect {
  const top = Math.max(rect.top - PAD, 4);
  const left = Math.max(rect.left - PAD, 4);
  const bottom = Math.min(rect.top + rect.height + PAD, window.innerHeight - 4);
  const right = Math.min(rect.left + rect.width + PAD, window.innerWidth - 4);
  return { top, left, width: Math.max(right - left, 0), height: Math.max(bottom - top, 0) };
}

export function PageGuideOverlay({ view, onClose }: { view: GuideView; onClose: () => void }) {
  const t = useTranslations("pageGuide");
  const [index, setIndex] = React.useState(0);
  const [rect, setRect] = React.useState<GuideRect | null>(null);
  const [cardHeight, setCardHeight] = React.useState(240);
  const cardRef = React.useRef<HTMLDivElement>(null);
  const steps = guideSteps(view);
  const step = steps[Math.min(index, steps.length - 1)];
  const total = steps.length;
  const isLast = index === total - 1;
  const textKey = step.shared ? `shared.${step.key}` : `views.${view}.steps.${step.key}`;

  const measure = React.useCallback(() => {
    const found = visibleRect(guideStepTargets(step));
    setRect(found ? clipToViewport(found.rect) : null);
  }, [step]);

  // Bring the step's element on screen first, then frame it.
  React.useEffect(() => {
    const found = visibleRect(guideStepTargets(step));
    if (found) {
      const { top, height } = found.rect;
      const tall = height > window.innerHeight * 0.6;
      // Below the sticky top bar and fully on screen is good enough; otherwise bring it there.
      const comfortable = tall ? top >= 0 && top < window.innerHeight * 0.4 : top >= 64 && top + height <= window.innerHeight - 16;
      if (!comfortable) found.el.scrollIntoView({ block: tall ? "start" : "center" });
    }
    measure();
    const timer = window.setTimeout(measure, 180);
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [step, measure]);

  React.useEffect(() => {
    if (cardRef.current) setCardHeight(cardRef.current.offsetHeight);
    cardRef.current?.focus();
  }, [index, view]);

  React.useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
      else if (event.key === "ArrowRight") setIndex((i) => Math.min(i + 1, total - 1));
      else if (event.key === "ArrowLeft") setIndex((i) => Math.max(i - 1, 0));
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, total]);

  const placement = placeGuideCard(
    rect,
    { width: window.innerWidth, height: window.innerHeight },
    { width: CARD_WIDTH, height: cardHeight },
  );
  const cardStyle: React.CSSProperties =
    placement.mode === "anchored"
      ? { top: placement.top, left: placement.left }
      : placement.mode === "corner"
        ? { right: 20, bottom: 20 }
        : { top: "50%", left: "50%", transform: "translate(-50%, -50%)" };

  return createPortal(
    <div className="fixed inset-0 z-[120]" data-testid="page-guide-overlay">
      {/* Click-catcher: the page underneath stays visible but is not operated mid-tour. */}
      <div className="absolute inset-0" onClick={onClose} aria-hidden="true" />
      {rect ? (
        <>
          {/* Four shades around the target; one huge box-shadow renders unevenly on some GPUs. */}
          {[
            { top: 0, left: 0, right: 0, height: rect.top },
            { top: rect.top + rect.height, left: 0, right: 0, bottom: 0 },
            { top: rect.top, left: 0, width: rect.left, height: rect.height },
            { top: rect.top, left: rect.left + rect.width, right: 0, height: rect.height },
          ].map((style, i) => (
            <div key={i} aria-hidden="true" className={`pointer-events-none absolute ${SHADE}`} style={style} />
          ))}
          <div
            aria-hidden="true"
            data-testid="page-guide-spotlight"
            className="pointer-events-none absolute rounded-lg ring-2 ring-sky-400 ring-offset-0"
            style={rect}
          />
        </>
      ) : (
        <div aria-hidden="true" className={`pointer-events-none absolute inset-0 ${SHADE}`} />
      )}
      <div
        ref={cardRef}
        role="dialog"
        aria-modal="true"
        aria-label={t(`views.${view}.title`)}
        tabIndex={-1}
        data-testid="page-guide-card"
        className="absolute max-w-[calc(100vw-24px)] rounded-xl border border-border bg-card p-4 text-card-foreground shadow-2xl outline-none"
        style={{ width: CARD_WIDTH, ...cardStyle }}
      >
        <div className="mb-2 flex items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="text-[11px] font-semibold uppercase tracking-wider text-sky-600 dark:text-sky-400">
              {t(`views.${view}.title`)} · {t("progress", { current: index + 1, total })}
            </div>
            <h2 className="mt-1 text-base font-semibold leading-snug">{t(`${textKey}.title`)}</h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="-mr-1 -mt-1 rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
            title={t("close")}
            aria-label={t("close")}
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <p className="whitespace-pre-line text-sm leading-relaxed text-muted-foreground">{t(`${textKey}.body`)}</p>
        <div className="mt-4 flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5" aria-hidden="true">
            {steps.map((item, i) => (
              <span key={item.key} className={`h-1.5 rounded-full transition-all ${i === index ? "w-5 bg-sky-500" : "w-1.5 bg-muted-foreground/30"}`} />
            ))}
          </div>
          <div className="flex items-center gap-2">
            {index > 0 && (
              <Button variant="ghost" size="sm" onClick={() => setIndex(index - 1)} data-testid="page-guide-prev">
                {t("prev")}
              </Button>
            )}
            <Button size="sm" onClick={() => (isLast ? onClose() : setIndex(index + 1))} data-testid="page-guide-next">
              {isLast ? t("done") : t("next")}
            </Button>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}

/**
 * The "引导" button every screen carries. It explains the screen it is on:
 * what the page is for, what is on it, how to use it and what to keep in mind.
 */
export function PageGuideButton({ view, className }: { view: GuideView; className?: string }) {
  const t = useTranslations("pageGuide");
  const [open, setOpen] = React.useState(false);
  const [unseen, setUnseen] = React.useState(false);

  React.useEffect(() => {
    try {
      setUnseen(window.localStorage.getItem(GUIDE_SEEN_KEY) !== "1");
    } catch {
      setUnseen(false);
    }
  }, []);

  const start = () => {
    setOpen(true);
    setUnseen(false);
    try {
      window.localStorage.setItem(GUIDE_SEEN_KEY, "1");
    } catch {
      /* private mode: the hint dot simply comes back next visit */
    }
  };

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        onClick={start}
        data-guide="guide-button"
        data-testid="page-guide-button"
        title={t("buttonTitle")}
        aria-label={t("buttonTitle")}
        className={`relative h-9 gap-1.5 px-2.5 ${className ?? ""}`}
      >
        <GraduationCap className="h-4 w-4" />
        <span className="hidden sm:inline">{t("button")}</span>
        {unseen && <span className="absolute -right-1 -top-1 h-2.5 w-2.5 rounded-full bg-sky-500 ring-2 ring-background" aria-hidden="true" />}
      </Button>
      {open && <PageGuideOverlay view={view} onClose={() => setOpen(false)} />}
    </>
  );
}
