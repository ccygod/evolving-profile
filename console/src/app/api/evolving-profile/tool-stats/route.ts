import { NextRequest, NextResponse } from "next/server";
import { readFile } from "node:fs/promises";
import { epStatePath } from "@/lib/ep-state-paths";
import { bareToolName, entryOf, isEntryTool, isFacadeChannelRow } from "@/lib/ep-tool-names";

export const dynamic = "force-dynamic";
const TOOL_ACTIVITY_PATH = process.env.EVOLVING_PROFILE_MCP_TOOL_ACTIVITY_PATH || epStatePath("audit/mcp-tool-activity.jsonl");
let cache: { key: string; at: number; body: any } | null = null;

type Bucket = { calls: number; returned: number; total_ms: number; timed: number; jev_failed: number; last_at: string | null };
type Channel = { calls: number; returned: number; timed_out: number; failed: number; empty: number; total_ms: number; timed: number; parents: Record<string, number> };

// Aggregates real MCP tool calls per tool over a time window (default 24h).
// tools: split view by the name the host called (legacy names and ep_* entries separately; via_alias marks legacy names).
// merged: legacy names folded into the entry they map to. channels: ep_* per-channel sub-records (record_type=facade_channel),
// which are details of one entry call and never counted as calls in tools/merged.
export async function GET(request: NextRequest) {
  const hours = Math.min(24 * 30, Math.max(1, Number(request.nextUrl.searchParams.get("hours") || 24)));
  const key = String(hours);
  if (cache && cache.key === key && Date.now() - cache.at < 15000) return NextResponse.json(cache.body);
  const since = Date.now() - hours * 3600 * 1000;
  const tools: Record<string, Bucket & { via_alias: number }> = {};
  const merged: Record<string, { calls: number; via_new_name: number; via_legacy_name: number; legacy_tools: Record<string, number> }> = {};
  const channels: Record<string, Channel> = {};
  const surfaces: Record<string, number> = {};
  let total = 0, legacyCalls = 0, prompts = new Set<string>();
  try {
    for (const line of (await readFile(TOOL_ACTIVITY_PATH, "utf8")).split("\n")) {
      if (!line) continue;
      // Cheap pre-filter on the leading timestamp before parsing the full JSON row.
      const m = /^\{"at": "([^"]+)"/.exec(line);
      if (m && Date.parse(m[1]) < since) continue;
      let row: any; try { row = JSON.parse(line); } catch { continue; }
      const at = Date.parse(row.at); if (Number.isNaN(at) || at < since || !row.tool) continue;
      if (isFacadeChannelRow(row)) {
        const name = String(row.channel_tool || String(row.tool).split(":").pop());
        const c = (channels[name] ??= { calls: 0, returned: 0, timed_out: 0, failed: 0, empty: 0, total_ms: 0, timed: 0, parents: {} });
        const returned = Number(row.returned_count ?? 0) || 0;
        c.calls++; c.returned += returned;
        if (row.timed_out) c.timed_out++; else if (row.failed) c.failed++; else if (!returned) c.empty++;
        if (typeof row.latency_ms === "number") { c.total_ms += row.latency_ms; c.timed++; }
        const parent = String(row.parent_tool || "?"); c.parents[parent] = (c.parents[parent] ?? 0) + 1;
        continue;
      }
      const name = bareToolName(row.tool) || row.tool;
      const t = (tools[name] ??= { calls: 0, returned: 0, total_ms: 0, timed: 0, jev_failed: 0, last_at: null, via_alias: 0 });
      t.calls++; total++; t.returned += Number(row.returned_count ?? 0) || 0;
      const started = Date.parse(row.invocation_started_at || row.at);
      if (!Number.isNaN(started)) { t.total_ms += Math.max(0, at - started); t.timed++; }
      if (row.jev_review && row.jev_review.status && row.jev_review.status !== "ok") t.jev_failed++;
      if (!t.last_at || row.at > t.last_at) t.last_at = row.at;
      if (row.check_id) prompts.add(row.check_id);
      const entry = entryOf(name, row.alias_of);
      const legacy = !isEntryTool(name) && entry !== name;
      if (legacy || row.via_alias) { t.via_alias++; legacyCalls++; }
      const g = (merged[entry] ??= { calls: 0, via_new_name: 0, via_legacy_name: 0, legacy_tools: {} });
      g.calls++;
      if (legacy) { g.via_legacy_name++; g.legacy_tools[name] = (g.legacy_tools[name] ?? 0) + 1; } else g.via_new_name++;
      const surface = String(row.tool_surface || "unrecorded"); surfaces[surface] = (surfaces[surface] ?? 0) + 1;
    }
  } catch { /* file missing: empty stats */ }
  const body = { schema: "evolving-profile.tool-stats.v2", hours, total_calls: total, prompts_with_calls: prompts.size,
    legacy_name_calls: legacyCalls, by_surface: surfaces,
    tools: Object.fromEntries(Object.entries(tools).map(([k, v]) => [k, { calls: v.calls, returned: v.returned, avg_ms: v.timed ? Math.round(v.total_ms / v.timed) : null, jev_failed: v.jev_failed, last_at: v.last_at, via_alias: v.via_alias, entry: entryOf(k) }])),
    merged,
    channels: Object.fromEntries(Object.entries(channels).map(([k, v]) => [k, { calls: v.calls, returned: v.returned, timed_out: v.timed_out, failed: v.failed, empty: v.empty, avg_ms: v.timed ? Math.round(v.total_ms / v.timed) : null, parents: v.parents }])) };
  cache = { key, at: Date.now(), body };
  return NextResponse.json(body);
}
