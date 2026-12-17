import { afterEach, describe, expect, it, vi } from "vitest";

const files = vi.hoisted(() => ({ content: null as string | null }));
vi.mock("node:fs/promises", () => ({ readFile: vi.fn(async () => { if (files.content == null) throw new Error("ENOENT"); return files.content; }) }));
vi.mock("@/lib/ep-state-paths", () => ({ epStatePath: (...parts: string[]) => `/state/${parts.join("/")}` }));

import { GET } from "@/app/api/evolving-profile/ep7/[resource]/route";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const call = (resource: string) => GET(new Request("http://c/x"), { params: Promise.resolve({ resource }) });
afterEach(() => { vi.unstubAllGlobals(); files.content = null; });

describe("ep7 resource proxy", () => {
  it("serves tool-usage straight from the status service", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json({ available: true, total_calls: 3 }));
    vi.stubGlobal("fetch", fetchMock);
    const body = await (await call("tool-usage")).json();
    expect(body.total_calls).toBe(3);
    expect(String(fetchMock.mock.calls[0][0])).toContain("/api/ep7/tool-usage");
  });

  it("rejects resources that are not whitelisted", async () => {
    expect((await call("../secrets")).status).toBe(404);
  });

  it("adds registry wiring to switch rows", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ available: true, rows: [{ mechanism: "m1" }, { mechanism: "m2" }] })));
    files.content = JSON.stringify({ mechanisms: [{ id: "m1", wiring: { status: "unwired", effect_of_flipping: "无" } }] });
    const body = await (await call("switches")).json();
    expect(body.rows[0].wiring.status).toBe("unwired");
    expect(body.rows[1].wiring).toBeUndefined();
  });

  it("still returns the switch rows when the registry file cannot be read", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json({ available: true, rows: [{ mechanism: "m1" }] })));
    const body = await (await call("switches")).json();
    expect(body.rows).toHaveLength(1);
  });

  it("explains an old status service that lacks the endpoint", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("nope", { status: 404 })));
    expect((await (await call("tool-usage")).json()).available).toBe(false);
  });
});
