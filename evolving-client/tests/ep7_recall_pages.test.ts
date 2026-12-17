/**
 * EP 7.0 client surface: recall include_superseded / as_of, the coverage field on the response,
 * the ep_* lifecycle keys in result metadata, and the mental-model pages endpoint.
 * No server required: the generated sdk functions are mocked.
 */

import { EvolvingProfileClient, epMetadata, isSuperseded } from "../src";
import type { MentalModelPagesResult } from "../src";
import * as sdk from "../generated/sdk.gen";

function makeClient(): EvolvingProfileClient {
  return new EvolvingProfileClient({ baseUrl: "http://localhost:8888" });
}

describe("recall 7.0 options", () => {
  let spy: jest.SpyInstance;

  beforeEach(() => {
    spy = jest.spyOn(sdk, "recallMemories").mockResolvedValue({ data: { results: [] } } as any);
  });

  afterEach(() => {
    spy.mockRestore();
  });

  const body = () => (spy.mock.calls[0][0] as any).body;

  test("defaults send neither flag", async () => {
    await makeClient().recall("bank", "q");
    expect(body().include_superseded).toBeUndefined();
    expect(body().as_of).toBeUndefined();
  });

  test("includeSuperseded and asOf map to the request body", async () => {
    await makeClient().recall("bank", "q", { includeSuperseded: true, asOf: "2026-06-01T00:00:00Z" });
    expect(body().include_superseded).toBe(true);
    expect(body().as_of).toBe("2026-06-01T00:00:00Z");
  });

  test("asOf accepts a Date", async () => {
    await makeClient().recall("bank", "q", { asOf: new Date("2026-06-01T00:00:00Z") });
    expect(body().as_of).toBe("2026-06-01T00:00:00.000Z");
  });

  test("coverage on the response is passed through untouched", async () => {
    spy.mockResolvedValue({ data: { results: [], coverage: { scope_size: 90000, exhaustive: false } } } as any);
    const response = await makeClient().recall("bank", "q");
    expect(response.coverage).toEqual({ scope_size: 90000, exhaustive: false });
  });
});

describe("ep_* result metadata", () => {
  test("only ep_ keys are returned, typed", () => {
    const meta = epMetadata({
      metadata: { ep_superseded_by: "m2", ep_source_authority: "user_stated", other: "x" },
    });
    expect(meta).toEqual({ ep_superseded_by: "m2", ep_source_authority: "user_stated" });
  });

  test("missing metadata is an empty object", () => {
    expect(epMetadata({})).toEqual({});
    expect(epMetadata({ metadata: null })).toEqual({});
  });

  test("isSuperseded follows ep_superseded_by", () => {
    expect(isSuperseded({ metadata: { ep_superseded_by: "m2" } })).toBe(true);
    expect(isSuperseded({ metadata: { ep_valid_from: "2026-01-01" } })).toBe(false);
  });
});

describe("getMentalModelPages", () => {
  let spy: jest.SpyInstance;
  const toc: MentalModelPagesResult = {
    id: "mm1",
    name: "n",
    total_pages: 2,
    total_chars: 15000,
    entries: { sections: 3, entries: 5, list_items: 8 },
    toc: [{ page: 1, chars: 9000, sections: [{ id: "s1", heading: "A" }], continued: false }],
  };

  beforeEach(() => {
    spy = jest.spyOn(sdk, "getMentalModelPages").mockResolvedValue({ data: toc } as any);
  });

  afterEach(() => {
    spy.mockRestore();
  });

  test("without page asks for the table of contents", async () => {
    const result = await makeClient().getMentalModelPages("bank", "mm1");
    const call = spy.mock.calls[0][0] as any;
    expect(call.path).toEqual({ bank_id: "bank", mental_model_id: "mm1" });
    expect(call.query).toBeUndefined();
    expect(result.toc?.[0].page).toBe(1);
  });

  test("with page sends it as a query parameter", async () => {
    spy.mockResolvedValue({ data: { ...toc, toc: undefined, page: 2, markdown: "# B" } } as any);
    const result = await makeClient().getMentalModelPages("bank", "mm1", { page: 2 });
    expect((spy.mock.calls[0][0] as any).query).toEqual({ page: 2 });
    expect(result.markdown).toBe("# B");
  });

  test("an out-of-range page surfaces as an error, not an empty result", async () => {
    spy.mockResolvedValue({ error: { detail: "page 9 out of range 1..2" }, response: { status: 404 } } as any);
    await expect(makeClient().getMentalModelPages("bank", "mm1", { page: 9 })).rejects.toThrow(/getMentalModelPages failed/);
  });
});
