import { describe, expect, it } from "vitest";
import { fetchRuntimeState, validateRuntimeState } from "@/lib/runtime-state";

const good = { runtimeSettings: { modules: {} }, model: {}, services: [], hostIntegration: {}, backup: {}, context: {} };
const reply = (status: number, body: unknown) => (async () => new Response(JSON.stringify(body), { status })) as unknown as typeof fetch;

describe("runtime state validation", () => {
  it("accepts a complete payload", () => {
    expect(validateRuntimeState(good)).toEqual({ ok: true, state: good });
  });
  it("rejects an error object, an empty object and non-objects instead of rendering them", () => {
    expect(validateRuntimeState({ error: "runtime_failed" })).toEqual({ ok: false, reason: "runtime_failed" });
    expect(validateRuntimeState({})).toEqual({ ok: false, reason: "missing_runtimeSettings" });
    expect(validateRuntimeState(null)).toEqual({ ok: false, reason: "invalid_response" });
    expect(validateRuntimeState([])).toEqual({ ok: false, reason: "invalid_response" });
    expect(validateRuntimeState({ ...good, services: undefined })).toEqual({ ok: false, reason: "missing_services" });
  });
  it("turns HTTP failures, bad JSON and network errors into a reason", async () => {
    expect(await fetchRuntimeState(reply(500, { error: "boom" }))).toEqual({ ok: false, reason: "boom" });
    expect(await fetchRuntimeState(reply(502, "<html>"))).toEqual({ ok: false, reason: "http_502" });
    expect(await fetchRuntimeState((async () => { throw new TypeError("fetch failed"); }) as unknown as typeof fetch)).toEqual({ ok: false, reason: "network_error" });
    expect((await fetchRuntimeState(reply(200, good))).ok).toBe(true);
  });
});
