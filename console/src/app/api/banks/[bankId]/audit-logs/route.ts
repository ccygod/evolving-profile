import { NextResponse } from "next/server";
import { localizeApiErrorPayload } from "@/lib/i18n/api-errors";
import { sdk, lowLevelClient } from "@/lib/evolving-client";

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

    // Forward the supported query params through the generated client.
    const { searchParams } = new URL(request.url);
    const num = (name: string) => {
      const raw = searchParams.get(name);
      return raw !== null && raw !== "" && Number.isFinite(Number(raw)) ? Number(raw) : undefined;
    };
    const syntheticParam = searchParams.get("synthetic");
    const response = await sdk.listAuditLogs({
      client: lowLevelClient,
      path: { bank_id: bankId },
      query: {
        action: searchParams.get("action") || undefined,
        transport: searchParams.get("transport") || undefined,
        start_date: searchParams.get("start_date") || undefined,
        end_date: searchParams.get("end_date") || undefined,
        limit: num("limit"),
        offset: num("offset"),
        synthetic: syntheticParam === "exclude" || syntheticParam === "only" ? syntheticParam : undefined,
      },
    });

    if (response.error || !response.data) {
      const detail = (response.error as { detail?: unknown } | undefined)?.detail;
      return NextResponse.json(
        localizeApiErrorPayload(request, {
          error: typeof detail === "string" ? detail : "Failed to list audit logs",
          errorKey: "api.errors.auditLogs.list",
        }),
        { status: response.response?.status ?? 502 }
      );
    }
    const data = response.data;

    return NextResponse.json(data, { status: 200 });
  } catch (error) {
    console.error("Error listing audit logs:", error);
    return NextResponse.json(
      localizeApiErrorPayload(request, {
        error: "Failed to list audit logs",
        errorKey: "api.errors.auditLogs.list",
      }),
      { status: 500 }
    );
  }
}
