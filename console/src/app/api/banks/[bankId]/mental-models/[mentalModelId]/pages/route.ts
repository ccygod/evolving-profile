import { NextResponse } from "next/server";
import { evolvingProfileClient } from "@/lib/evolving-client";

export const dynamic = "force-dynamic";

// 只读：心智模型按页读取。不带 page 返回目录，带 page 返回该页正文与条目。
export async function GET(request: Request, { params }: { params: Promise<{ bankId: string; mentalModelId: string }> }) {
  try {
    const { bankId, mentalModelId } = await params;
    const page = new URL(request.url).searchParams.get("page");
    if (page !== null && !/^[1-9][0-9]*$/.test(page)) {
      return NextResponse.json({ error: "page must be a positive integer" }, { status: 400 });
    }
    const body = await evolvingProfileClient.getMentalModelPages(bankId, mentalModelId, { page: page ? Number(page) : undefined });
    return NextResponse.json(body, { status: 200 });
  } catch (error) {
    const status = (error as { statusCode?: number })?.statusCode;
    if (status && status >= 400 && status < 500) {
      const details = (error as { details?: unknown }).details;
      return NextResponse.json({ error: typeof details === "string" ? details : "Failed to read mental model pages" }, { status });
    }
    console.error("Error reading mental model pages:", error);
    return NextResponse.json({ error: "Failed to read mental model pages" }, { status: 500 });
  }
}
