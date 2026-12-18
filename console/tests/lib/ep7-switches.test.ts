import { describe, expect, it } from "vitest";
import { describeHost, enableCommand, filterSwitches, gateLabel, isIneffectiveSwitch, mergeWiring, ratioText, rollbackCommand, sampleState, summarizeHostGroups, switchRows, EP7_RESOURCES, type DataGate, type SwitchRow } from "@/lib/ep7";

const row = (extra: Partial<SwitchRow>): SwitchRow => ({
  mechanism: "m1", mechanism_name: "示例机制", category: "读路径", class: "补偿类", type: "env", name: "EP_DEMO_FLAG", file: null, current: null, default: "0",
  is_set: false, source: null, aliases: [], how_off: "0（默认关）", note: null, does: null, compensates: null, restart: "新会话", enable_value: "1", ...extra,
});

describe("sample size labelling", () => {
  it("says insufficient with n, never draws a conclusion on tiny samples", () => {
    expect(sampleState(3)).toEqual({ insufficient: true, label: "样本不足（n=3）" });
    expect(sampleState(0).label).toBe("样本不足（n=0）");
    expect(sampleState(null).insufficient).toBe(true);
    expect(sampleState(undefined).label).toContain("n 未知");
    expect(sampleState(10)).toEqual({ insufficient: false, label: "n=10" });
    expect(sampleState(29, 30).insufficient).toBe(true);
    expect(sampleState(30, 30).insufficient).toBe(false);
  });
});

describe("switch filtering", () => {
  const rows = [row({}), row({ mechanism: "m2", class: "不变类", type: "config", name: "a.b", is_set: true, mechanism_name: "二号" }), row({ mechanism: "m3", type: "none", name: null })];
  it("filters by class, type, set-ness and free text", () => {
    expect(filterSwitches(rows, "all")).toHaveLength(3);
    expect(filterSwitches(rows, "set").map((r) => r.mechanism)).toEqual(["m2"]);
    expect(filterSwitches(rows, "补偿类")).toHaveLength(2);
    expect(filterSwitches(rows, "none").map((r) => r.mechanism)).toEqual(["m3"]);
    expect(filterSwitches(rows, "all", "二号").map((r) => r.mechanism)).toEqual(["m2"]);
    expect(filterSwitches(rows, "all", "ep_demo")).toHaveLength(1);
  });
});

describe("copy commands", () => {
  it("API env switch writes the env file with a backup and restarts the API", () => {
    const cmd = enableCommand(row({ name: "EVOLVING_PROFILE_API_DEMO_ENABLED", enable_value: "1" }))!;
    expect(cmd).toContain("evolving-profile-api.env");
    expect(cmd).toContain("EVOLVING_PROFILE_API_DEMO_ENABLED=1");
    expect(cmd).toContain(".bak-");
    expect(cmd).toContain("com.evolving-profile.api-shadow");
    expect(rollbackCommand(row({ name: "EVOLVING_PROFILE_API_DEMO_ENABLED" }))).toContain("sed -i '' '/^EVOLVING_PROFILE_API_DEMO_ENABLED=/d'");
  });
  it("host-side env switch is an export line plus guidance, no service restart", () => {
    const cmd = enableCommand(row({ name: "EP_FORWARD_INTENTS" }))!;
    expect(cmd).toContain("export EP_FORWARD_INTENTS=1");
    expect(cmd).not.toContain("launchctl");
  });
  it("unknown enable value stays a placeholder instead of guessing", () => {
    expect(enableCommand(row({ enable_value: null }))).toContain("EP_DEMO_FLAG=<值>");
    expect(enableCommand(row({ enable_value: "a; rm -rf /" }))).not.toContain("rm -rf");
  });
  it("config switch flips a boolean literal and backs up the file", () => {
    const cmd = enableCommand(row({ type: "config", name: "x.enabled", file: "config/utility.json", current: "false", default: "false" }))!;
    expect(cmd).toContain("'true'");
    expect(cmd).toContain(".bak-");
    expect(cmd).toContain("runtime/config/utility.json");
    expect(enableCommand(row({ type: "config", name: "x.mode", file: "config/utility.json", current: "annotate" }))).toContain("<JSON 值>");
    expect(rollbackCommand(row({ type: "config", name: "x", file: "config/utility.json" }))).toContain(".bak-*");
  });
  it("code constants and unwired switches have no command; python files are not rewritten", () => {
    expect(enableCommand(row({ type: "code", name: "MAX_X" }))).toBeNull();
    expect(enableCommand(row({ type: "none", name: null }))).toBeNull();
    expect(enableCommand(row({ type: "config", name: "k", file: "host-adapter/lib/kb_governance.py" }))).toBeNull();
    expect(rollbackCommand(row({ type: "none", name: null }))).toBeNull();
  });
});

describe("data gates", () => {
  const gate = (extra: Partial<DataGate>): DataGate => ({ id: "router_shadow", name: "n", current: 3, threshold: 200, unit: "条", enables: "", progress: 0.015, reached: false, ...extra });
  it("labels progress, absent files and boolean gates", () => {
    expect(gateLabel(gate({}))).toBe("3 / 200 条");
    expect(gateLabel(gate({ current: null }))).toBe("无数据文件");
    expect(gateLabel(gate({ id: "thompson_gate", current: 0, threshold: 1 }))).toBe("未打开");
  });
});

describe("host attribution", () => {
  it("names legacy rows and background work", () => {
    expect(describeHost(null).kind).toBe("legacy");
    expect(describeHost("background:consolidation")).toEqual({ label: "后台任务 · consolidation", kind: "background" });
    expect(describeHost("claude-code")).toEqual({ label: "claude-code", kind: "host" });
  });
  it("sums tokens, shares and attributed fraction", () => {
    const summary = summarizeHostGroups([
      { host_id: "claude-code", host_model_id: "m", count: 3, errors: 1, input_tokens: 60, output_tokens: 40, total_tokens: 100 },
      { host_id: null, host_model_id: null, count: 1, errors: 0, input_tokens: 150, output_tokens: 50, total_tokens: 200 },
    ]);
    expect(summary.totalTokens).toBe(300);
    expect(summary.calls).toBe(4);
    expect(summary.attributedShare).toBe(0.75);
    expect(summary.rows[1].share).toBeCloseTo(0.667, 2);
    expect(summarizeHostGroups([]).attributedShare).toBeNull();
  });
});

describe("wiring status of switches", () => {
  const registry = { mechanisms: [
    { id: "m1", wiring: { status: "unwired" as const, effect_of_flipping: "无", note: "没有读取方" } },
    { id: "m2", wiring: { status: "partial" as const, effect_of_flipping: "只有写路径生效" } },
    { id: "m3", wiring: { status: "wired" as const } },
    { id: "m4", wiring: { status: "bogus" as never } },
  ] };
  it("merges the registry wiring by mechanism id without overwriting what the status service sent", () => {
    const rows = mergeWiring([row({ mechanism: "m1" }), row({ mechanism: "m2" }), row({ mechanism: "m4" }), row({ mechanism: "m5" }),
      row({ mechanism: "m3", wiring: { status: "unwired" } })], registry);
    expect(rows.map((r) => r.wiring?.status ?? null)).toEqual(["unwired", "partial", null, null, "unwired"]);
    expect(mergeWiring([row({})], null)[0].wiring).toBeUndefined();
  });
  it("treats only unwired as ineffective, filters on it, and gives no enable command for it", () => {
    const rows = mergeWiring([row({ mechanism: "m1" }), row({ mechanism: "m2" }), row({ mechanism: "m3" })], registry);
    expect(rows.filter(isIneffectiveSwitch).map((r) => r.mechanism)).toEqual(["m1"]);
    expect(filterSwitches(rows, "ineffective").map((r) => r.mechanism)).toEqual(["m1"]);
    expect(enableCommand(rows[0])).toBeNull();
    expect(enableCommand(rows[1])).toContain("EP_DEMO_FLAG");
    expect(rollbackCommand(rows[0])).toContain("EP_DEMO_FLAG");
  });
});

describe("tool usage helpers", () => {
  it("is registered as a status resource", () => {
    expect(EP7_RESOURCES).toContain("tool-usage");
  });
  it("formats ratios and ranks switch paths", () => {
    expect(ratioText(0, 0)).toBe("—");
    expect(ratioText(1, 3)).toBe("33%");
    expect(ratioText(1, 40)).toBe("2.5%");
    expect(switchRows({ "a→b": 2, "c→d": 5 })).toEqual([["c→d", 5], ["a→b", 2]]);
    expect(switchRows(undefined)).toEqual([]);
  });
});

import { switchNameGroups } from "@/lib/ep7";
describe("switch name groups", () => {
  it("reads the legacy aliases array as synonyms", () => {
    expect(switchNameGroups({ aliases: ["EP_OLD", "EP_LEGACY"] })).toEqual({ synonyms: ["EP_OLD", "EP_LEGACY"], related: [] });
  });
  it("reads split synonyms and related parameters", () => {
    expect(switchNameGroups({ aliases: [], synonyms: ["EP_OLD"], related_params: ["EP_LIMIT", "EP_OLD"] })).toEqual({ synonyms: ["EP_OLD"], related: ["EP_LIMIT"] });
    expect(switchNameGroups({ aliases: { synonyms: ["a"], related: ["b"] } })).toEqual({ synonyms: ["a"], related: ["b"] });
    expect(switchNameGroups({ aliases: null })).toEqual({ synonyms: [], related: [] });
  });
});
