import { mkdtemp, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { quotesOf } from "@/components/preference-evidence";
import { deliveredMemories } from "@/lib/delivered-memories.server";

const ingress = { session_id: "session-1", turn_id: "turn-0001", hook_invocation_id: "hook-000001" };

describe("memories given to a prompt", () => {
  it("shows those of its own turn, with the day and the reason", async () => {
    const folder = await mkdtemp(path.join(tmpdir(), "receipts-"));
    const receipt = (extra: object) => JSON.stringify({ ...ingress, at: "2030-01-01T00:00:00Z", ...extra });
    await writeFile(path.join(folder, "a.json"), receipt({ injected_items: [{ id: "m1", type: "world", text_preview: "会议改到周五", mentioned_at: "2030-01-01T00:00:00Z", admission: { reason: "相关" } }] }));
    await writeFile(path.join(folder, "b.json"), receipt({ turn_id: "turn-0002", hook_invocation_id: "hook-000002", injected_items: [{ id: "other" }] }));
    await writeFile(path.join(folder, "c.json"), "{ half written turn-0001");
    expect(await deliveredMemories(folder, ingress)).toEqual({
      found: true, at: "2030-01-01T00:00:00Z", items: [{ id: "m1", type: "world", text: "会议改到周五", said_at: "2030-01-01T00:00:00Z", reason: "相关" }],
    });
  });

  it("tells a missing record from an empty one", async () => {
    const folder = await mkdtemp(path.join(tmpdir(), "receipts-"));
    expect((await deliveredMemories(folder, ingress)).found).toBe(false);
    expect((await deliveredMemories(path.join(folder, "missing"), ingress)).found).toBe(false);
    await writeFile(path.join(folder, "a.json"), JSON.stringify({ ...ingress, injected_items: [] }));
    expect(await deliveredMemories(folder, ingress)).toMatchObject({ found: true, items: [] });
  });
});

describe("quotes behind a preference", () => {
  it("shows each once and leaves out references without words", () => {
    expect(quotesOf([{ quote: "说中文" }, { quote: "说中文 " }, {}, { quote: "别用英文" }]).map((ref) => ref.quote)).toEqual(["说中文", "别用英文"]);
  });
});
