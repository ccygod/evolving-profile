import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

const mocks = vi.hoisted(() => ({
  listMemories: vi.fn(),
  getLlmRequestsByHost: vi.fn(),
  getMentalModelPages: vi.fn(),
  sdkListMemories: vi.fn(),
  getGraph: vi.fn(),
  listAuditLogs: vi.fn(),
}));
vi.mock("@/lib/evolving-client", () => ({
  dataplaneBankUrl: (bank: string, path: string) => `http://plane/v1/default/banks/${encodeURIComponent(bank)}${path}`,
  getDataplaneHeaders: () => ({}),
  DATAPLANE_URL: "http://plane",
  evolvingProfileClient: { listMemories: mocks.listMemories, getLlmRequestsByHost: mocks.getLlmRequestsByHost, getMentalModelPages: mocks.getMentalModelPages },
  sdk: { listMemories: mocks.sdkListMemories, getGraph: mocks.getGraph, listAuditLogs: mocks.listAuditLogs },
  lowLevelClient: {},
}));
vi.mock("@/lib/i18n/api-errors", () => ({ localizeApiErrorPayload: (_r: unknown, payload: unknown) => payload }));

import { GET as visibility } from "@/app/api/evolving-profile/superseded-visibility/route";
import { GET as listRoute } from "@/app/api/list/route";
import { GET as graphRoute } from "@/app/api/graph/route";
import { GET as observations } from "@/app/api/banks/[bankId]/observations/route";
import { GET as pages } from "@/app/api/banks/[bankId]/mental-models/[mentalModelId]/pages/route";
import { GET as mmList } from "@/app/api/banks/[bankId]/mental-models/route";
import { GET as byHost } from "@/app/api/banks/[bankId]/llm-requests/by-host/route";
import { GET as audit } from "@/app/api/banks/[bankId]/audit-logs/route";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
afterEach(() => vi.unstubAllGlobals());
beforeEach(() => {
  Object.values(mocks).forEach((mock) => mock.mockReset());
  mocks.listMemories.mockResolvedValue({ items: [], total: 0, limit: 100, offset: 0 });
  mocks.sdkListMemories.mockResolvedValue({ data: { items: [] }, error: undefined });
  mocks.getGraph.mockResolvedValue({ data: { nodes: [], edges: [] }, error: undefined });
  mocks.listAuditLogs.mockResolvedValue({ data: { items: [], total: 0 }, error: undefined });
});

describe("derived-layer lifecycle: requests that must opt in to include_superseded", () => {
  it("visibility compares the default view with include_superseded=true, totals only", async () => {
    mocks.listMemories.mockImplementation(async (_bank: string, options: { includeSuperseded?: boolean }) => ({ total: options.includeSuperseded ? 12 : 9 }));
    const body = await (await visibility(new Request("http://c/x?bank_id=b1"))).json();
    expect(body).toEqual({ available: true, current: 9, with_superseded: 12, hidden: 3 });
    const calls = mocks.listMemories.mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls.every(([bank, options]) => bank === "b1" && options.limit === 0 && options.type === "observation")).toBe(true);
    expect(calls.some(([, options]) => options.includeSuperseded === true)).toBe(true);
    expect(calls.some(([, options]) => options.includeSuperseded === undefined)).toBe(true);
  });

  it("visibility reports unavailable instead of throwing", async () => {
    mocks.listMemories.mockRejectedValue(new Error("down"));
    expect((await (await visibility(new Request("http://c/x?bank_id=b1"))).json()).available).toBe(false);
    expect((await visibility(new Request("http://c/x"))).status).toBe(400);
  });

  it("graph and list forward include_superseded only when asked", async () => {
    await graphRoute(new NextRequest("http://c/g?bank_id=b1&include_superseded=true"));
    await graphRoute(new NextRequest("http://c/g?bank_id=b1"));
    expect(mocks.getGraph.mock.calls[0][0].query.include_superseded).toBe(true);
    expect(mocks.getGraph.mock.calls[1][0].query.include_superseded).toBeUndefined();
    expect(mocks.getGraph.mock.calls[0][0].path).toEqual({ bank_id: "b1" });
    await listRoute(new NextRequest("http://c/l?bank_id=b1&type=observation&include_superseded=true"));
    await listRoute(new NextRequest("http://c/l?bank_id=b1&type=observation"));
    expect(mocks.listMemories.mock.calls[0][1]).toMatchObject({ type: "observation", includeSuperseded: true });
    expect(mocks.listMemories.mock.calls[1][1].includeSuperseded).toBeUndefined();
  });

  it("graph keeps tag isolation and passes upstream error status through", async () => {
    await graphRoute(new NextRequest("http://c/g?bank_id=b1&tags=a&tags=b&limit=5"));
    expect(mocks.getGraph.mock.calls[0][0].query).toMatchObject({ tags: ["a", "b"], tags_match: "all_strict", limit: 5 });
    mocks.getGraph.mockResolvedValue({ data: undefined, error: { detail: "nope" }, response: { status: 404, statusText: "Not Found" } });
    const res = await graphRoute(new NextRequest("http://c/g?bank_id=b1"));
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ detail: "nope" });
  });

  it("observations list sends the flag through the generated client only when asked", async () => {
    mocks.sdkListMemories.mockResolvedValue({ data: { items: [{ id: "o1", text: "t", date: "2026-01-01", tags: [] }], total: 1 }, error: undefined });
    const withFlag = await (await observations(new Request("http://c/o?include_superseded=true"), { params: Promise.resolve({ bankId: "b1" }) })).json();
    expect(withFlag.items[0].id).toBe("o1");
    expect(mocks.sdkListMemories.mock.calls[0][0].query).toEqual({ type: "observation", limit: 1000, include_superseded: true });
    await observations(new Request("http://c/o"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(mocks.sdkListMemories.mock.calls[1][0].query.include_superseded).toBeUndefined();
  });
});

describe("new read-only proxies", () => {
  it("mental model pages: table of contents, one page, and bad page numbers", async () => {
    mocks.getMentalModelPages.mockResolvedValue({ id: "mm", total_pages: 2, toc: [] });
    const ctx = { params: Promise.resolve({ bankId: "b1", mentalModelId: "mm 1" }) };
    await pages(new Request("http://c/p"), ctx);
    expect(mocks.getMentalModelPages.mock.calls[0]).toEqual(["b1", "mm 1", { page: undefined }]);
    await pages(new Request("http://c/p?page=2"), ctx);
    expect(mocks.getMentalModelPages.mock.calls[1]).toEqual(["b1", "mm 1", { page: 2 }]);
    expect((await pages(new Request("http://c/p?page=0"), ctx)).status).toBe(400);
    expect((await pages(new Request("http://c/p?page=../x"), ctx)).status).toBe(400);
    expect(mocks.getMentalModelPages).toHaveBeenCalledTimes(2);
  });

  it("mental model pages: an out-of-range page keeps its 404 and detail", async () => {
    mocks.getMentalModelPages.mockRejectedValue(Object.assign(new Error("x"), { statusCode: 404, details: "page out of range" }));
    const res = await pages(new Request("http://c/p?page=999"), { params: Promise.resolve({ bankId: "b1", mentalModelId: "mm" }) });
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "page out of range" });
  });

  it("mental model list accepts a metadata-only detail level and ignores unknown ones", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json({ items: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const ctx = { params: Promise.resolve({ bankId: "b1" }) };
    await mmList(new Request("http://c/m?detail=metadata"), ctx);
    await mmList(new Request("http://c/m?detail=evil"), ctx);
    expect(String(fetchMock.mock.calls[0][0])).toContain("detail=metadata");
    expect(String(fetchMock.mock.calls[1][0])).not.toContain("detail=");
  });

  it("by-host forwards period and returns the groups", async () => {
    mocks.getLlmRequestsByHost.mockResolvedValue({ period: "30d", groups: [{ host_id: "h", count: 1 }] });
    const body = await (await byHost(new Request("http://c/h?period=30d"), { params: Promise.resolve({ bankId: "b1" }) })).json();
    expect(body.groups).toHaveLength(1);
    expect(mocks.getLlmRequestsByHost.mock.calls[0]).toEqual(["b1", { period: "30d", operation: undefined }]);
    await byHost(new Request("http://c/h?period=evil"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(mocks.getLlmRequestsByHost.mock.calls[1][1].period).toBeUndefined();
  });

  it("audit list passes the synthetic filter through", async () => {
    await audit(new Request("http://c/a?synthetic=exclude&limit=20"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(mocks.listAuditLogs.mock.calls[0][0].query).toMatchObject({ synthetic: "exclude", limit: 20 });
    await audit(new Request("http://c/a?synthetic=only"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(mocks.listAuditLogs.mock.calls[1][0].query.synthetic).toBe("only");
    await audit(new Request("http://c/a?synthetic=bogus"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(mocks.listAuditLogs.mock.calls[2][0].query.synthetic).toBeUndefined();
  });
});
