import { NextResponse } from "next/server";
import { evolvingProfileClient } from "@/lib/evolving-client";

export const dynamic = "force-dynamic";

// 只读：同一个“观察”列表分别按默认视图和 include_superseded=true 各取一次总数，
// 差值就是被衍生层过滤隐藏的已退役/被取代观察。两次都是 limit=0，只取总数，不拉内容。
async function total(bankId: string, includeSuperseded: boolean): Promise<number> {
  const body = await evolvingProfileClient.listMemories(bankId, {
    type: "observation",
    limit: 0,
    includeSuperseded: includeSuperseded ? true : undefined,
    signal: AbortSignal.timeout(8000),
  });
  return Number(body.total ?? 0);
}

export async function GET(request: Request) {
  const bankId = new URL(request.url).searchParams.get("bank_id");
  if (!bankId) return NextResponse.json({ available: false, reason: "缺少 bank_id" }, { status: 400 });
  try {
    const [current, withSuperseded] = await Promise.all([total(bankId, false), total(bankId, true)]);
    return NextResponse.json({ available: true, current, with_superseded: withSuperseded, hidden: Math.max(0, withSuperseded - current) });
  } catch (error) {
    const status = (error as { statusCode?: number })?.statusCode;
    return NextResponse.json({ available: false, reason: `数据面不可达：${status ? `HTTP ${status}` : error instanceof Error ? error.message : "error"}` });
  }
}
