import { describe, expect, it } from "vitest";
import { memoryProvenanceBadges } from "@/lib/memory-provenance";

const labels = (memory: Parameters<typeof memoryProvenanceBadges>[0]) => memoryProvenanceBadges(memory).map((badge) => badge.label);

describe("memoryProvenanceBadges", () => {
  it("returns nothing for a memory without markers", () => {
    expect(labels({ metadata: { source: "x" } })).toEqual([]);
    expect(labels(null)).toEqual([]);
  });

  it("labels the stored source authority and flags weak ones", () => {
    const badges = memoryProvenanceBadges({ metadata: { ep_source_authority: "assistant_unconfirmed", ep_source_authority_basis: "metadata:source_role_assistant" } });
    expect(badges[0]).toMatchObject({ label: "助手陈述·用户未确认", tone: "warn" });
    expect(badges[0].hint).toContain("source_role_assistant");
    expect(labels({ metadata: { ep_source_authority: "user_stated" } })).toEqual(["用户本人陈述"]);
  });

  it("falls back to the assistant role when no authority was stored", () => {
    expect(labels({ metadata: { source_role: "assistant" } })).toEqual(["助手陈述·用户未确认"]);
    expect(labels({ metadata: { statement_kind: "assistant_proposal" } })).toEqual(["助手陈述·用户未确认"]);
  });

  it("marks host compaction summaries as second-hand", () => {
    expect(labels({ metadata: { ep_host_generated_source: "true" } })).toEqual(["来源是宿主压缩摘要"]);
    expect(labels({ metadata: { ep_host_generated_source: "false" } })).toEqual([]);
  });

  it("keeps superseded and conflict apart", () => {
    const superseded = memoryProvenanceBadges({ metadata: { ep_superseded_at: "2026-12-01T00:00:00Z" }, superseded_by_id: "new-1", supersession_scope: "preference" });
    expect(superseded).toHaveLength(1);
    expect(superseded[0]).toMatchObject({ key: "superseded", label: "已被取代", tone: "muted" });
    expect(superseded[0].hint).toContain("2026-12-01");
    expect(superseded[0].hint).toContain("new-1");
    const conflict = memoryProvenanceBadges({ metadata: { ep_conflict_with: "a, b", ep_conflict_reason: "同一对象取值不同" } });
    expect(conflict).toHaveLength(1);
    expect(conflict[0]).toMatchObject({ key: "conflict", label: "冲突（两条都保留）", tone: "warn" });
    expect(conflict[0].hint).toContain("a、b");
  });

  it("shows what a new value replaced and a review flag", () => {
    expect(labels({ metadata: { ep_supersedes: "x,y", ep_needs_review: "true" } })).toEqual(["取代了 2 条旧值", "待复核"]);
  });
});
