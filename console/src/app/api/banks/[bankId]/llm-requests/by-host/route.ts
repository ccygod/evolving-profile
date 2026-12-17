import { NextResponse } from "next/server";
import { localizeApiErrorPayload } from "@/lib/i18n/api-errors";
import { evolvingProfileClient } from "@/lib/evolving-client";

const PERIODS = new Set(["1d", "7d", "30d"]);

export async function GET(request: Request, { params }: { params: Promise<{ bankId: string }> }) {
  try {
    const { bankId } = await params;
    if (!bankId) {
      return NextResponse.json(
        localizeApiErrorPayload(request, {
          error: "bank_id is required",
          errorKey: "api.errors.validation.bankIdRequired",
        }),
        { status: 400 }
      );
    }

    const { searchParams } = new URL(request.url);
    const periodParam = searchParams.get("period");
    const period = periodParam && PERIODS.has(periodParam) ? (periodParam as "1d" | "7d" | "30d") : undefined;
    const operation = searchParams.get("operation") || undefined;

    const data = await evolvingProfileClient.getLlmRequestsByHost(bankId, { period, operation });
    return NextResponse.json(data, { status: 200 });
  } catch (error) {
    const status = (error as { statusCode?: number })?.statusCode;
    if (status && status >= 400 && status < 500) {
      const details = (error as { details?: unknown }).details;
      return NextResponse.json(
        localizeApiErrorPayload(request, {
          error: typeof details === "string" ? details : "Failed to get LLM requests by host",
          errorKey: "api.errors.llmRequests.stats",
        }),
        { status }
      );
    }
    console.error("Error getting LLM requests by host:", error);
    return NextResponse.json(
      localizeApiErrorPayload(request, {
        error: "Failed to get LLM requests by host",
        errorKey: "api.errors.llmRequests.stats",
      }),
      { status: 500 }
    );
  }
}
