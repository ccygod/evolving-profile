import { NextResponse } from "next/server";
import { dataplaneBankUrl, getDataplaneHeaders } from "@/lib/evolving-client";

export const dynamic = "force-dynamic";

// 只读：同一个“观察”列表分别按默认视图和 include_superseded=true 各取一次总数，
// 差值就是被衍生层过滤隐藏的已退役/被取代观察。两次都是 limit=0，只取总数，不拉内容。
async function total(bankId: string, extra: string): Promise<number> {
  const response = await fetch(dataplaneBankUrl(bankId, `/memories/list?type=observation&limit=0${extra}`), {
    headers: getDataplaneHeaders(), cache: "no-store", signal: AbortSignal.timeout(8000),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const body = (await response.json()) as { total?: number };
  return Number(body.total ?? 0);
}

export async function GET(request: Request) {
  const bankId = new URL(request.url).searchParams.get("bank_id");
  if (!bankId) return NextResponse.json({ available: false, reason: "缺少 bank_id" }, { status: 400 });
  try {
    const [current, withSuperseded] = await Promise.all([total(bankId, ""), total(bankId, "&include_superseded=true")]);
    return NextResponse.json({ available: true, current, with_superseded: withSuperseded, hidden: Math.max(0, withSuperseded - current) });
  } catch (error) {
    return NextResponse.json({ available: false, reason: `数据面不可达：${error instanceof Error ? error.message : "error"}` });
  }
}
