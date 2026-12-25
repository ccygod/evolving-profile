import { NextResponse } from "next/server";
import { readFile } from "node:fs/promises";
import { EP7_RESOURCES, mergeWiring, type SwitchWiring } from "@/lib/ep7";
import { epStatePath } from "@/lib/ep-state-paths";

// 状态服务的开关行目前不带登记表里的 wiring（接线状态）；这里从部署的登记表文件补上，
// 状态服务以后自己带了就以它为准（mergeWiring 不覆盖已有值）。读不到文件时原样返回。
async function readRegistry(): Promise<{ mechanisms?: Array<{ id?: string; wiring?: SwitchWiring | null }> } | null> {
  for (const rel of ["runtime/config/mechanism-registry.json", "config/mechanism-registry.json"]) {
    try { return JSON.parse(await readFile(epStatePath(rel), "utf8")); } catch { /* 试下一个位置 */ }
  }
  return null;
}

export const dynamic = "force-dynamic";

// EP 7.0 只读投影：把状态服务的 /api/ep7/<资源> 原样转给页面。
// 只允许 GET 和白名单里的资源；状态服务不可用时返回 available:false，页面显示原因而不是报错。
export async function GET(_request: Request, context: { params: Promise<{ resource: string }> }) {
  const { resource } = await context.params;
  if (!(EP7_RESOURCES as readonly string[]).includes(resource)) {
    return NextResponse.json({ error: "Unknown EP 7.0 projection" }, { status: 404 });
  }
  const statusUrl = process.env.EVOLVING_PROFILE_STATUS_API_URL || "http://127.0.0.1:12098";
  try {
    const response = await fetch(new URL(`/api/ep7/${resource}`, statusUrl), { cache: "no-store", signal: AbortSignal.timeout(8000) });
    if (response.status === 404) {
      return NextResponse.json({ available: false, reason: "状态服务还没有升级到带 EP 7.0 投影接口的版本（需要更新并重启 status-shadow）" });
    }
    if (resource === "switches" && response.ok) {
      try {
        const body = JSON.parse(await response.text());
        if (Array.isArray(body?.rows)) body.rows = mergeWiring(body.rows, await readRegistry());
        return NextResponse.json(body, { status: 200 });
      } catch {
        return NextResponse.json({ available: false, reason: "开关接口返回的内容无法解析" });
      }
    }
    return new NextResponse(await response.text(), {
      status: response.ok ? 200 : 502,
      headers: { "Content-Type": response.headers.get("Content-Type") ?? "application/json" },
    });
  } catch (error) {
    return NextResponse.json({ available: false, reason: `状态服务不可达：${error instanceof Error ? error.name : "error"}` });
  }
}
