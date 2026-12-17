/**
 * EP 7.0 client surface (second part): llm-requests/by-host and the lifecycle view on list.
 * No server required: the generated sdk functions are mocked.
 */

import { EvolvingProfileClient } from "../src";
import * as sdk from "../generated/sdk.gen";

function makeClient(): EvolvingProfileClient {
  return new EvolvingProfileClient({ baseUrl: "http://localhost:8888" });
}

describe("getLlmRequestsByHost", () => {
  let spy: jest.SpyInstance;
  const payload = {
    bank_id: "bank",
    period: "7d",
    start: "2026-12-10T00:00:00+00:00",
    groups: [
      { host_id: "claude-code", host_model_id: "m1", count: 3, errors: 0, input_tokens: 10, output_tokens: 5, total_tokens: 15 },
      { host_id: "background:consolidation", host_model_id: null, count: 1, errors: 1, input_tokens: 0, output_tokens: 0, total_tokens: 0 },
    ],
  };

  beforeEach(() => {
    spy = jest.spyOn(sdk, "llmRequestByHost").mockResolvedValue({ data: payload } as any);
  });

  afterEach(() => {
    spy.mockRestore();
  });

  test("passes period and operation as query parameters and returns the typed groups", async () => {
    const result = await makeClient().getLlmRequestsByHost("bank", { period: "1d", operation: "retain" });
    const call = spy.mock.calls[0][0] as any;
    expect(call.path).toEqual({ bank_id: "bank" });
    expect(call.query).toEqual({ period: "1d", operation: "retain" });
    expect(result.groups[0].host_id).toBe("claude-code");
    expect(result.groups[1].host_model_id).toBeNull();
  });

  test("an error response surfaces as an error", async () => {
    spy.mockResolvedValue({ error: { detail: "Bank 'x' not found" }, response: { status: 404 } } as any);
    await expect(makeClient().getLlmRequestsByHost("x")).rejects.toThrow(/getLlmRequestsByHost failed/);
  });
});

describe("listMemories lifecycle view", () => {
  let spy: jest.SpyInstance;

  beforeEach(() => {
    spy = jest.spyOn(sdk, "listMemories").mockResolvedValue({ data: { items: [], total: 0, limit: 10, offset: 0 } } as any);
  });

  afterEach(() => {
    spy.mockRestore();
  });

  test("includeSuperseded maps to include_superseded; absent by default", async () => {
    await makeClient().listMemories("bank");
    expect((spy.mock.calls[0][0] as any).query.include_superseded).toBeUndefined();
    await makeClient().listMemories("bank", { includeSuperseded: true });
    expect((spy.mock.calls[1][0] as any).query.include_superseded).toBe(true);
  });
});

describe("generated sdk carries the EP 7.0 query parameters", () => {
  test("audit list accepts synthetic, graph accepts include_superseded", async () => {
    const audit = jest.spyOn(sdk, "listAuditLogs").mockResolvedValue({ data: { items: [] } } as any);
    const graph = jest.spyOn(sdk, "getGraph").mockResolvedValue({ data: { nodes: [] } } as any);
    // Type-level: these object literals must type-check against the generated Options.
    await sdk.listAuditLogs({ path: { bank_id: "b" }, query: { synthetic: "exclude" } });
    await sdk.getGraph({ path: { bank_id: "b" }, query: { include_superseded: true } });
    expect((audit.mock.calls[0][0] as any).query.synthetic).toBe("exclude");
    expect((graph.mock.calls[0][0] as any).query.include_superseded).toBe(true);
    audit.mockRestore();
    graph.mockRestore();
  });
});
