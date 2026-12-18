import { expect, it } from "vitest";
import { scenarioBreakdownRows } from "@/components/runtime-sections-view";

it("uses the overview classification and reports unknown instead of zero", () => {
  const rows = scenarioBreakdownRows({ sessionBreakdown: { status: "observed", total: 1104, reviewed: 600, pending: 2, waitingSource: 1, failed: 12, notApplicable: 466, protected: 1, unknown: 23 } })!;
  expect(Object.fromEntries(rows.map(([k, , v]) => [k, v]))).toEqual({ total: 1104, reviewed: 600, pending: 3, failed: 12, notApplicable: 466, protected: 1, unknown: 23 });
  expect(scenarioBreakdownRows({ sessionBreakdown: { status: "unavailable" } })).toBeNull();
  expect(scenarioBreakdownRows({})).toBeNull();
});
