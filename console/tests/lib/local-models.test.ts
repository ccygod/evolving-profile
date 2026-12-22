import { describe, expect, it } from "vitest";
import { DENSE_IDLE_KEY, IDLE_KEY, LOCAL_MODEL_SWITCHES, localModelsEnv, parseFootprintMb, parseLocalModels, readLocalModels } from "@/lib/local-models";
import { parseModelEnvironment } from "@/lib/retrieval-model-identity";

describe("on-device model switches", () => {
  const settings = { gemma: true, qwen3: false, rerank: true, idle_minutes: 10 };

  it("writes an env file that reads back the same and wins over the base file", () => {
    const base = `${LOCAL_MODEL_SWITCHES.qwen3}=true\n${IDLE_KEY}=0\n`;
    expect(readLocalModels(parseModelEnvironment(base + localModelsEnv(settings)))).toEqual(settings);
  });

  it("applies the idle time to the supplementary retrieval models too", () => {
    expect(localModelsEnv(settings)).toContain(`${DENSE_IDLE_KEY}=10\n`);
  });

  it("treats missing keys as off", () => {
    expect(readLocalModels({})).toEqual({ gemma: false, qwen3: false, rerank: false, idle_minutes: 0 });
  });

  it("rejects anything but known switches and choices, so no other line reaches the env file", () => {
    expect(() => parseLocalModels({ ...settings, gemma: "true\nX=1" })).toThrow();
    expect(() => parseLocalModels({ ...settings, idle_minutes: 7 })).toThrow();
    expect(parseLocalModels({ ...settings, extra: "x" })).toEqual(settings);
  });

  it("reads the footprint tool's output", () => {
    expect(parseFootprintMb("python [1]: 64-bit    Footprint: 2.5 GB (16384 bytes per page)")).toBe(2560);
    expect(parseFootprintMb("nothing")).toBeNull();
  });
});
