import { describe, expect, it } from "vitest";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { NextRequest } from "next/server";
import { ENTRY_TOOLS, LEGACY_TO_ENTRY, entryOf, isFacadeChannelRow, withEntryNames } from "@/lib/ep-tool-names";
import { projectToolBranches } from "@/lib/topology-mapping";

describe("EP 7.0 four-entry tool names", () => {
  it("matches the adapter's legacy map exactly (43 legacy names)", () => {
    const source = readFileSync(path.join(__dirname, "../../../../host-adapter/lib/tool_facade_surface.py"), "utf8");
    const pairs = [...source.matchAll(/^\s+"([a-z_]+)": \("(ep_[a-z]+)",/gm)].map((m) => [m[1], m[2]]);
    expect(pairs.length).toBe(43);
    expect(Object.fromEntries(pairs)).toEqual(LEGACY_TO_ENTRY);
  });

  it("merges legacy names into entries and recognises channel rows", () => {
    expect(entryOf("mcp__evolving_profile_controller__user_recall")).toBe("ep_find");
    expect(entryOf("ep_read")).toBe("ep_read");
    expect(entryOf("some_tool")).toBe("some_tool");
    expect(entryOf("x", "ep_write")).toBe("ep_write");
    expect(isFacadeChannelRow({ record_type: "facade_channel" })).toBe(true);
    expect(isFacadeChannelRow({ tool: "ep_find:agent_recall" })).toBe(true);
    expect(isFacadeChannelRow({ tool: "ep_find" })).toBe(false);
    expect(withEntryNames(["user_recall"])).toEqual(["user_recall", "ep_find"]);
    expect(ENTRY_TOOLS).toEqual(["ep_find", "ep_read", "ep_status", "ep_write"]);
  });

  it("puts ep_find/ep_read calls on the recall and readback branches instead of an unknown tool", () => {
    const branches = projectToolBranches([
      { tool: "ep_find", at: "2026-11-01T00:00:00Z", tool_call_id: "a", returned_count: 3 },
      { tool: "ep_read", at: "2026-11-01T00:00:01Z", tool_call_id: "b", returned_count: 1 },
    ], false);
    expect(branches.has("user-memory-recall")).toBe(true);
    expect(branches.has("user-memory-read-source")).toBe(true);
  });
});

describe("tool-stats splits and merges legacy names and lists entry channels separately", () => {
  it("counts channel sub-records only under channels", async () => {
    const dir = mkdtempSync(path.join(tmpdir(), "tool-stats-"));
    const file = path.join(dir, "activity.jsonl");
    const at = new Date().toISOString();
    const rows = [
      { at, tool: "user_recall", via_alias: true, alias_of: "ep_find", tool_surface: "both", returned_count: 2, check_id: "c1" },
      { at, tool: "ep_find", via_alias: false, tool_surface: "facade", returned_count: 5, check_id: "c2" },
      { at, record_type: "facade_channel", tool: "ep_find:user_recall", channel_tool: "user_recall", parent_tool: "ep_find", returned_count: 5, latency_ms: 800, timed_out: false },
      { at, record_type: "facade_channel", tool: "ep_find:agent_recall", channel_tool: "agent_recall", parent_tool: "ep_find", returned_count: 0, latency_ms: 4000, timed_out: true },
    ];
    writeFileSync(file, rows.map((r) => JSON.stringify(r)).join("\n") + "\n");
    process.env.EVOLVING_PROFILE_MCP_TOOL_ACTIVITY_PATH = file;
    const { GET } = await import("@/app/api/evolving-profile/tool-stats/route");
    const body = await (await GET(new NextRequest("http://c/api/evolving-profile/tool-stats?hours=2"))).json();
    expect(body.total_calls).toBe(2);
    expect(body.legacy_name_calls).toBe(1);
    expect(body.tools.user_recall.via_alias).toBe(1);
    expect(body.tools.user_recall.entry).toBe("ep_find");
    expect(body.merged.ep_find).toMatchObject({ calls: 2, via_new_name: 1, via_legacy_name: 1, legacy_tools: { user_recall: 1 } });
    expect(body.channels.agent_recall).toMatchObject({ calls: 1, timed_out: 1, avg_ms: 4000 });
    expect(body.channels.user_recall).toMatchObject({ calls: 1, returned: 5, parents: { ep_find: 1 } });
    expect(body.tools["ep_find:user_recall"]).toBeUndefined();
    expect(body.by_surface).toEqual({ both: 1, facade: 1 });
  });
});
