import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { pollWhileVisible } from "@/lib/poll-while-visible";

describe("pollWhileVisible", () => {
  const listeners = new Set<() => void>();
  const page = {
    visibilityState: "visible",
    addEventListener: (_: string, fn: () => void) => void listeners.add(fn),
    removeEventListener: (_: string, fn: () => void) => void listeners.delete(fn),
  };
  const setVisibility = (value: string) => { page.visibilityState = value; listeners.forEach((fn) => fn()); };
  beforeEach(() => { vi.useFakeTimers(); vi.stubGlobal("window", globalThis); vi.stubGlobal("document", page); });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); listeners.clear(); });

  it("隐藏时不请求，切回可见补一次，停止后不再触发", () => {
    const run = vi.fn();
    const stop = pollWhileVisible(run, 5000);
    vi.advanceTimersByTime(10_000);
    expect(run).toHaveBeenCalledTimes(2);
    setVisibility("hidden");
    vi.advanceTimersByTime(60_000);
    expect(run).toHaveBeenCalledTimes(2);
    setVisibility("visible");
    expect(run).toHaveBeenCalledTimes(3);
    stop();
    vi.advanceTimersByTime(60_000);
    expect(run).toHaveBeenCalledTimes(3);
    expect(listeners.size).toBe(0);
  });
});
