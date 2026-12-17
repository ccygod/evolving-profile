import { NextResponse } from "next/server";
import { dataplaneBankUrl, getDataplaneHeaders } from "@/lib/evolving-client";

export const dynamic = "force-dynamic";

// 只读：心智模型按页读取。不带 page 返回目录，带 page 返回该页正文与条目。
export async function GET(request: Request, { params }: { params: Promise<{ bankId: string; mentalModelId: string }> }) {
  try {
    const { bankId, mentalModelId } = await params;
    const page = new URL(request.url).searchParams.get("page");
    if (page !== null && !/^[1-9][0-9]*$/.test(page)) {
      return NextResponse.json({ error: "page must be a positive integer" }, { status: 400 });
    }
    const query = page ? `?page=${page}` : "";
    const response = await fetch(dataplaneBankUrl(bankId, `/mental-models/${encodeURIComponent(mentalModelId)}/pages${query}`), {
      headers: getDataplaneHeaders(), cache: "no-store",
    });
    const body = await response.json().catch(() => ({ detail: response.statusText }));
    if (!response.ok) {
      return NextResponse.json({ error: typeof body?.detail === "string" ? body.detail : "Failed to read mental model pages" }, { status: response.status });
    }
    return NextResponse.json(body, { status: 200 });
  } catch (error) {
    console.error("Error reading mental model pages:", error);
    return NextResponse.json({ error: "Failed to read mental model pages" }, { status: 500 });
  }
}
