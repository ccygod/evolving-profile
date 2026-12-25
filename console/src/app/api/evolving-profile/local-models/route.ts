import { NextResponse } from "next/server";
import { randomUUID } from "node:crypto";
import { execFile } from "node:child_process";
import { readFile, rename, unlink, writeFile } from "node:fs/promises";
import { promisify } from "node:util";
import { EP_API_ENV, EP_MANAGED_MAC_HOST, epStatePath } from "@/lib/ep-state-paths";
import { localModelsEnv, parseFootprintMb, parseLocalModels, readLocalModels } from "@/lib/local-models";
import { parseModelEnvironment } from "@/lib/retrieval-model-identity";

export const dynamic = "force-dynamic";

const OVERLAY = epStatePath("config/local-models.env");
const run = promisify(execFile);
const SERVICES = [
  { id: "api", label: "com.evolving-profile.api-shadow", health: `${process.env.EVOLVING_PROFILE_API_URL || "http://127.0.0.1:12088"}/health` },
  { id: "worker", label: "com.evolving-profile.worker", health: `${process.env.EVOLVING_PROFILE_WORKER_URL || "http://127.0.0.1:12089"}/health` },
] as const;
const target = (label: string) => `gui/${process.getuid?.() ?? 501}/${label}`;

const optional = (file: string) =>
  readFile(file, "utf8").catch((error) => {
    if (error.code === "ENOENT") return "";
    throw error;
  });

async function settings() {
  return readLocalModels(parseModelEnvironment(`${await optional(EP_API_ENV)}\n${await optional(OVERLAY)}`));
}

async function memoryMb(label: string): Promise<number | null> {
  try {
    const { stdout } = await run("launchctl", ["print", target(label)], { timeout: 5000 });
    const pid = /\bpid = (\d+)/.exec(stdout)?.[1];
    if (!pid) return null;
    return parseFootprintMb((await run("footprint", [pid], { timeout: 10000 })).stdout);
  } catch {
    return null;
  }
}

async function memory() {
  if (!EP_MANAGED_MAC_HOST) return {};
  return Object.fromEntries(await Promise.all(SERVICES.map(async (s) => [s.id, await memoryMb(s.label)])));
}

async function healthy(url: string) {
  const deadline = Date.now() + 60000;
  while (Date.now() < deadline) {
    try {
      if ((await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(2500) })).ok) return true;
    } catch {
      /* still loading its models */
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  return false;
}

export async function GET() {
  try {
    const [current, memory_mb] = await Promise.all([settings(), memory()]);
    return NextResponse.json({ settings: current, memory_mb });
  } catch {
    return NextResponse.json({ error: "local_models_unreadable" }, { status: 500 });
  }
}

export async function POST(request: Request) {
  let next;
  try {
    next = parseLocalModels(await request.json());
  } catch (error) {
    return NextResponse.json({ error: error instanceof Error ? error.message : "invalid_request" }, { status: 400 });
  }
  const temp = `${OVERLAY}.${randomUUID()}.tmp`;
  try {
    await writeFile(temp, localModelsEnv(next), { mode: 0o600, flag: "wx" });
    await rename(temp, OVERLAY);
  } catch {
    await unlink(temp).catch(() => undefined);
    return NextResponse.json({ error: "local_models_not_saved" }, { status: 500 });
  }
  if (process.env.EP_SUPERVISED === "1") return NextResponse.json({ settings: next, saved: true, applied: true });
  if (!EP_MANAGED_MAC_HOST) return NextResponse.json({ settings: next, saved: true, applied: false });
  let applied = true;
  for (const service of SERVICES) {
    try {
      await run("launchctl", ["kickstart", "-k", target(service.label)], { timeout: 15000 });
      applied = (await healthy(service.health)) && applied;
    } catch {
      applied = false;
    }
  }
  return NextResponse.json({ settings: next, saved: true, applied, memory_mb: await memory() });
}
