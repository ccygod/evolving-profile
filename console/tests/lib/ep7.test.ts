import { describe, expect, it } from "vitest";
import { EP7_RESOURCES, daysUntil, filterMechanisms, groupDeltas, pct, trendRows, type EvalRun, type Mechanism } from "@/lib/ep7";
import { CHAIN_NODES, CHAIN_VIEWS, chainView } from "@/lib/ep7-chain";
import { normalizeDataSubTab } from "@/lib/data-subtab";

const group = (rate: number) => ({ cases: 10, pass: Math.round(rate * 10), rate, ci95: [0.2, 0.9] as [number, number] });
const run = (label: string, rate: number, comparable = true): EvalRun => ({
  file: `${label}.json`, at: "2026-12-17T01:00:00", label, commit: "abc", questions: comparable ? 200 : 8, conclusion: "blocked", comparable,
  overall: group(rate), groups: { dev: group(rate), holdout: group(rate - 0.1) },
  baseline: { system_rate: rate, baseline_rate: 0.07, net: 10, verdict: "pass" },
  payload_chars: { p50: 1, p95: 2 }, latency_ms: { p50: 1, p95: 2 }, payload_tokens_est: { p50: 1, p95: 2 }, anchors_failed: [], trap_alarms: 0,
});
const mech = (id: string, kind: string, expires: string | null, extra: Partial<Mechanism> = {}): Mechanism => ({
  id, name: id, category: "c", kind, class: kind === "model_workaround" ? "补偿类" : "不变类", judgement: null, compensates: null, does: null, verified_basis: null,
  switch: { type: "config", key: "k", off: null }, default_on_tiers: [], last_verified: null, expires, expired: false, dormant: false, sunset_advice: null, ...extra,
});

describe("evaluation helpers", () => {
  it("draws only full runs by default and keeps group columns", () => {
    const rows = trendRows([run("a", 0.6), run("smoke", 0.1, false), run("b", 0.7)]);
    expect(rows.map((row) => row.label)).toEqual(["a", "b"]);
    expect(rows[1]).toMatchObject({ index: 2, overall: 0.7, dev: 0.7, baseline: 0.07 });
    expect(trendRows([run("a", 0.6), run("smoke", 0.1, false)], true)).toHaveLength(2);
  });

  it("reports percentage-point deltas against the previous run", () => {
    const deltas = groupDeltas(run("b", 0.7), run("a", 0.6));
    expect(deltas.find((row) => row.group === "dev")?.delta).toBe(10);
    expect(groupDeltas(run("b", 0.7), undefined)[0].delta).toBeNull();
    expect(groupDeltas(undefined, undefined)).toEqual([]);
  });

  it("formats missing rates as a dash", () => {
    expect(pct(null)).toBe("—");
    expect(pct(0.7273)).toBe("72.7%");
  });
});

describe("mechanism registry filters", () => {
  const today = new Date("2026-12-17T00:00:00Z");
  const rows = [
    mech("a", "model_workaround", "2027-03-17"),
    mech("b", "safety_invariant", null),
    mech("c", "model_workaround", "2026-12-20"),
    mech("d", "model_workaround", "2026-11-01", { expired: true, sunset_advice: { action: "dormant", reason: "x" } }),
    mech("e", "resource_limit", null, { dormant: true }),
  ];
  it("splits compensating and invariant classes", () => {
    expect(filterMechanisms(rows, "补偿类", today).map((row) => row.id)).toEqual(["a", "c", "d"]);
    expect(filterMechanisms(rows, "不变类", today).map((row) => row.id)).toEqual(["b", "e"]);
    expect(filterMechanisms(rows, "all", today)).toHaveLength(5);
  });
  it("lists expiring and advised mechanisms", () => {
    expect(filterMechanisms(rows, "expiring", today).map((row) => row.id)).toEqual(["c", "d"]);
    expect(filterMechanisms(rows, "advice", today).map((row) => row.id)).toEqual(["d", "e"]);
  });
  it("counts days until expiry", () => {
    expect(daysUntil("2026-12-20", today)).toBe(3);
    expect(daysUntil(null, today)).toBeNull();
  });
});

describe("EP 7.0 chain map", () => {
  it("covers every stage of the 7.0 chain in order", () => {
    const main = CHAIN_NODES.filter((node) => node.kind === "main");
    expect(main.map((node) => node.id)).toEqual(["write", "supersession", "retrieval", "delivery", "receipt", "outcome", "eval", "registry", "tiers"]);
    expect(main.map((node) => node.step)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9]);
  });
  it("links every node to an existing console view and a whitelisted resource", () => {
    for (const node of CHAIN_NODES) {
      expect(CHAIN_VIEWS.has(chainView(node.href) ?? "")).toBe(true);
      expect((EP7_RESOURCES as readonly string[]).includes(node.resource)).toBe(true);
    }
  });
  it("only points data nodes at a data sub tab that exists", () => {
    for (const node of CHAIN_NODES.filter((item) => chainView(item.href) === "data")) {
      const sub = new URLSearchParams(node.href.slice(1).split("#")[0]).get("subTab");
      expect(normalizeDataSubTab(sub)).toBe(sub);
    }
  });
  it("exposes only read paths: no write routes in the resource list", () => {
    expect(EP7_RESOURCES.every((name) => /^[a-z-]+$/.test(name))).toBe(true);
  });
});
