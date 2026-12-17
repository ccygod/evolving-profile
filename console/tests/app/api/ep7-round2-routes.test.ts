import { afterEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

vi.mock("@/lib/evolving-client", () => ({
  dataplaneBankUrl: (bank: string, path: string) => `http://plane/v1/default/banks/${encodeURIComponent(bank)}${path}`,
  getDataplaneHeaders: () => ({}),
  DATAPLANE_URL: "http://plane",
  evolvingProfileClient: { listMemories: vi.fn().mockResolvedValue({ items: [], total: 0, limit: 100, offset: 0 }) },
  sdk: { listMemories: vi.fn().mockResolvedValue({ data: { items: [] }, error: undefined }) },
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

describe("derived-layer lifecycle: requests that must opt in to include_superseded", () => {
  it("visibility compares the default view with include_superseded=true, totals only", async () => {
    const fetchMock = vi.fn(async (url: string) => json({ total: String(url).includes("include_superseded=true") ? 12 : 9 }));
    vi.stubGlobal("fetch", fetchMock);
    const body = await (await visibility(new Request("http://c/x?bank_id=b1"))).json();
    expect(body).toEqual({ available: true, current: 9, with_superseded: 12, hidden: 3 });
    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(urls.every((url) => url.includes("limit=0") && url.includes("type=observation"))).toBe(true);
    expect(urls.some((url) => url.includes("include_superseded=true"))).toBe(true);
  });

  it("visibility reports unavailable instead of throwing", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("down")));
    expect((await (await visibility(new Request("http://c/x?bank_id=b1"))).json()).available).toBe(false);
    expect((await visibility(new Request("http://c/x"))).status).toBe(400);
  });

  it("graph and list forward include_superseded only when asked", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json({ items: [], total: 0, nodes: [], edges: [] }));
    vi.stubGlobal("fetch", fetchMock);
    await graphRoute(new NextRequest("http://c/g?bank_id=b1&include_superseded=true"));
    await graphRoute(new NextRequest("http://c/g?bank_id=b1"));
    expect(String(fetchMock.mock.calls[0][0])).toContain("include_superseded=true");
    expect(String(fetchMock.mock.calls[1][0])).not.toContain("include_superseded");
    await listRoute(new NextRequest("http://c/l?bank_id=b1&type=observation&include_superseded=true"));
    const direct = String(fetchMock.mock.calls[2][0]);
    expect(direct).toContain("/memories/list?");
    expect(direct).toContain("include_superseded=true");
    expect(direct).toContain("type=observation");
  });

  it("observations list goes direct with the flag, through the client without it", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json({ items: [{ id: "o1", text: "t", date: "2026-01-01", tags: [] }], total: 1 }));
    vi.stubGlobal("fetch", fetchMock);
    const withFlag = await (await observations(new Request("http://c/o?include_superseded=true"), { params: Promise.resolve({ bankId: "b1" }) })).json();
    expect(withFlag.items[0].id).toBe("o1");
    expect(String(fetchMock.mock.calls[0][0])).toContain("include_superseded=true");
    fetchMock.mockClear();
    await observations(new Request("http://c/o"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("new read-only proxies", () => {
  it("mental model pages: table of contents, one page, and bad page numbers", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json({ id: "mm", total_pages: 2, toc: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const ctx = { params: Promise.resolve({ bankId: "b1", mentalModelId: "mm 1" }) };
    await pages(new Request("http://c/p"), ctx);
    expect(String(fetchMock.mock.calls[0][0])).toMatch(/mental-models\/mm%201\/pages$/);
    await pages(new Request("http://c/p?page=2"), ctx);
    expect(String(fetchMock.mock.calls[1][0])).toMatch(/pages\?page=2$/);
    expect((await pages(new Request("http://c/p?page=0"), ctx)).status).toBe(400);
    expect((await pages(new Request("http://c/p?page=../x"), ctx)).status).toBe(400);
    expect(fetchMock).toHaveBeenCalledTimes(2);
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
    const fetchMock = vi.fn().mockResolvedValue(json({ period: "30d", groups: [{ host_id: "h", count: 1 }] }));
    vi.stubGlobal("fetch", fetchMock);
    const body = await (await byHost(new Request("http://c/h?period=30d"), { params: Promise.resolve({ bankId: "b1" }) })).json();
    expect(body.groups).toHaveLength(1);
    expect(String(fetchMock.mock.calls[0][0])).toContain("/llm-requests/by-host?period=30d");
  });

  it("audit list passes the synthetic filter through", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json({ items: [], total: 0 }));
    vi.stubGlobal("fetch", fetchMock);
    await audit(new Request("http://c/a?synthetic=exclude&limit=20"), { params: Promise.resolve({ bankId: "b1" }) });
    expect(String(fetchMock.mock.calls[0][0])).toContain("synthetic=exclude");
  });
});
