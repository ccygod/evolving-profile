import path from "node:path";
import { describe, expect, it } from "vitest";
import { hostSourceRootCandidates, resolveHostSourceRoot } from "@/lib/host-source-root";

const files = (...present: string[]) => (file: string) => present.includes(file);

describe("host source root", () => {
  it("uses the configured directory when it really has the file", () => {
    const result = resolveHostSourceRoot("registry", { env: { EVOLVING_PROFILE_HOST_SOURCE_ROOT: "/cfg" } as NodeJS.ProcessEnv, cwd: "/app/standalone", stateRoot: "/state",
      exists: files("/cfg/config/host-integrations.v1.json") });
    expect(result).toMatchObject({ root: "/cfg", configuredMissing: false });
  });

  it("falls back to the installed runtime when the configured directory was deleted", () => {
    const result = resolveHostSourceRoot("registry", { env: { EVOLVING_PROFILE_HOST_SOURCE_ROOT: "/gone" } as NodeJS.ProcessEnv, cwd: "/app/standalone", stateRoot: "/state",
      exists: files("/state/runtime/config/host-integrations.v1.json") });
    expect(result.root).toBe("/state/runtime");
    expect(result.configuredMissing).toBe(true);
  });

  it("checks each need against its own file", () => {
    const exists = files("/state/runtime/host-adapter/evolving_profile_controller_mcp.py");
    expect(resolveHostSourceRoot("adapter", { env: {} as NodeJS.ProcessEnv, cwd: "/app/standalone", stateRoot: "/state", exists }).root).toBe("/state/runtime");
    expect(resolveHostSourceRoot("script", { env: {} as NodeJS.ProcessEnv, cwd: "/app/standalone", stateRoot: "/state", exists }).root).toBeNull();
  });

  it("reports what it tried when nothing is usable", () => {
    const result = resolveHostSourceRoot("script", { env: { EVOLVING_PROFILE_HOST_SOURCE_ROOT: "/gone" } as NodeJS.ProcessEnv, cwd: "/app/standalone", stateRoot: "/state", exists: () => false });
    expect(result.root).toBeNull();
    expect(result.tried).toEqual(["/gone", path.join("/state", "runtime"), "/app", "/app/standalone"]);
  });

  it("does not list the same directory twice", () => {
    expect(hostSourceRootCandidates({} as NodeJS.ProcessEnv, "/a/b", "/a")).toEqual(["/a/runtime", "/a", "/a/b"]);
    expect(hostSourceRootCandidates({ EVOLVING_PROFILE_HOST_SOURCE_ROOT: "/a" } as NodeJS.ProcessEnv, "/a/b", "/a")).toEqual(["/a", "/a/runtime", "/a/b"]);
  });
});
