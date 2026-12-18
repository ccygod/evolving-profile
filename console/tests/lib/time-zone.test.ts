import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { EP_TIME_ZONE, epDateKey, epLocaleString, formatEpDateTime, formatEpTime, shanghaiClockFor } from "@/lib/time-zone";
import { formatDateTime } from "@/lib/ui-text";
import { formatAbsoluteDateTime } from "@/lib/relative-time";

describe("console time zone", () => {
  it("formats an instant as Asia/Shanghai regardless of the process time zone", () => {
    // 2026-12-18T16:28:09Z is 2026-12-19 00:28:09 in Shanghai and 08:28 in Los Angeles.
    expect(formatEpDateTime("2026-12-18T16:28:09Z")).toBe("2026-12-19 00:28");
    expect(formatEpDateTime("2026-12-18T16:28:09Z", true)).toBe("2026-12-19 00:28:09");
    expect(formatEpTime("2026-12-18T16:28:09Z")).toBe("00:28");
    expect(formatDateTime("2026-12-18T16:28:09Z")).toBe("2026-12-19 00:28");
  });

  it("renders midnight as 00:xx, never 24:xx", () => {
    expect(formatEpDateTime("2026-12-18T16:00:00Z")).toBe("2026-12-19 00:00");
  });

  it("computes the calendar day in Shanghai, not UTC", () => {
    expect(epDateKey("2026-12-18T16:28:09Z")).toBe("2026-12-19");
    expect(epDateKey("2026-12-18T15:59:59Z")).toBe("2026-12-18");
    expect(epDateKey("not a date")).toBeNull();
  });

  it("keeps empty and unparsable values visible instead of inventing a time", () => {
    expect(formatEpDateTime(null)).toBe("—");
    expect(formatEpDateTime("")).toBe("—");
    expect(formatEpDateTime("昨天")).toBe("昨天");
    expect(epLocaleString("昨天")).toBe("昨天");
  });

  it("locale formatting is pinned to the same zone", () => {
    expect(epLocaleString("2026-12-18T16:28:09Z", "en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23" })).toBe("00:28");
    expect(formatAbsoluteDateTime("2026-12-18T16:28:09Z")).toBe("Dec 19, 2026 at 00:28");
    expect(EP_TIME_ZONE).toBe("Asia/Shanghai");
  });

  it("converts a system-zone schedule time into the Shanghai clock", () => {
    // 03:25 Los Angeles (UTC-8 in December) is 19:25 Shanghai.
    expect(shanghaiClockFor(3, 25, "America/Los_Angeles", new Date("2026-12-18T16:00:00Z"))).toBe("19:25");
    expect(shanghaiClockFor(3, 25, "Asia/Shanghai", new Date("2026-12-18T16:00:00Z"))).toBe("03:25");
    expect(shanghaiClockFor(3, 25, "Not/AZone", new Date())).toBeNull();
  });
});

// 防复发：控制台这三处用到的组件不许再直接调用不带时区的 Date#toLocale*String。
// 新组件要显示时间，走 `@/lib/time-zone`；确实是别的口径时在行内写 timeZone。
const SCOPED = [
  "components/operational-overview.tsx", "components/bank-operations-view.tsx", "components/bank-stats-view.tsx",
  "components/llm-requests-view.tsx", "components/audit-logs-view.tsx", "components/runtime-sections-view.tsx",
  "components/directive-detail-modal.tsx", "components/host-integration-settings.tsx", "components/switches-view.tsx",
  "components/memory-defense-section.tsx", "components/bank-profile-view.tsx", "lib/ui-text.ts", "lib/relative-time.ts",
];
describe("no naked local-time formatting in the overview, settings and configuration pages", () => {
  const naked = /(new Date\([^)]*\)|\bdate|\bd)\.toLocale(?:Date|Time)?String\(/;
  for (const file of SCOPED) {
    it(file, () => {
      const lines = readFileSync(join(__dirname, "../../src", file), "utf8").split("\n");
      const offenders = lines.flatMap((line, index) => naked.test(line) && !/timeZone/.test(lines.slice(index, index + 7).join(" ")) ? [`${file}:${index + 1}`] : []);
      expect(offenders).toEqual([]);
    });
  }
});
