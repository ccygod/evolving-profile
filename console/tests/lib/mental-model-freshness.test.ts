import { describe, expect, it } from "vitest";
import { freshnessRemark, type MentalModelFreshness } from "@/lib/mental-model-freshness";

const judged = (state: MentalModelFreshness["state"], new_evidence = 0): MentalModelFreshness => ({
  state, new_evidence, notice: null, evidence_needed: 10, refresh_due: false,
});

describe("freshnessRemark", () => {
  it("calls a page out of date only when a source of it changed", () => {
    expect(freshnessRemark({ is_stale: true, freshness: judged("source_changed") })).toBe("来源已变，可能过时");
    expect(freshnessRemark({ is_stale: false, freshness: judged("new_evidence", 12) })).toBe("有 12 条相关新记忆");
    expect(freshnessRemark({ is_stale: false, freshness: judged("current", 3) })).toBe("");
  });
  it("under the original policy says what is_stale means there", () => {
    expect(freshnessRemark({ is_stale: true })).toBe("有新记忆未纳入");
    expect(freshnessRemark({ is_stale: false })).toBe("");
  });
});
