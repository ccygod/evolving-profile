import { afterEach, describe, expect, it, vi } from "vitest";
import { GET } from "@/app/api/evolving-profile/ep7/[resource]/route";

const call = (resource: string) => GET(new Request("http://localhost/x"), { params: Promise.resolve({ resource }) });

describe("EP 7.0 projection proxy", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("rejects resources outside the whitelist", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    expect((await call("../../api/status")).status).toBe(404);
    expect((await call("guidance")).status).toBe(404);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("forwards a whitelisted resource to the status service with GET only", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ available: true, runs: [] }), { headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetchMock);
    const response = await call("eval");
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ available: true, runs: [] });
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain("/api/ep7/eval");
    expect(init.method).toBeUndefined();
  });

  it("turns an old status service (404) or an unreachable one into available:false", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("nope", { status: 404 })));
    const old = await (await call("evolution")).json();
    expect(old.available).toBe(false);
    expect(old.reason).toContain("状态服务");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("down")));
    expect((await (await call("budget")).json()).available).toBe(false);
  });
});
