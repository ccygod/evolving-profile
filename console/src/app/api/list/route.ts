import { NextRequest, NextResponse } from "next/server";
import { localizeApiErrorPayload } from "@/lib/i18n/api-errors";
import { dataplaneBankUrl, evolvingProfileClient, getDataplaneHeaders } from "@/lib/evolving-client";

export async function GET(request: NextRequest) {
  try {
    const searchParams = request.nextUrl.searchParams;
    const bankId = searchParams.get("bank_id") || searchParams.get("agent_id");

    if (!bankId) {
      return NextResponse.json(
        localizeApiErrorPayload(request, {
          error: "bank_id is required",
          errorKey: "api.errors.validation.bankIdRequired",
        }),
        { status: 400 }
      );
    }

    const limit = searchParams.get("limit") ? Number(searchParams.get("limit")) : undefined;
    const offset = searchParams.get("offset") ? Number(searchParams.get("offset")) : undefined;
    const type = searchParams.get("type") || searchParams.get("fact_type") || undefined;
    const q = searchParams.get("q") || undefined;
    const consolidationStateParam =
      searchParams.get("consolidation_state") || searchParams.get("consolidationState");
    const consolidationState =
      consolidationStateParam === "failed" ||
      consolidationStateParam === "pending" ||
      consolidationStateParam === "done"
        ? consolidationStateParam
        : undefined;
    const stateParam = searchParams.get("state");
    const state = stateParam === "valid" || stateParam === "invalidated" ? stateParam : undefined;
    const documentId = searchParams.get("document_id") || undefined;

    // 客户端库还没有 include_superseded 参数：要看被取代记录时直连数据面，其余走原有客户端。
    if (searchParams.get("include_superseded") === "true") {
      const params = new URLSearchParams({ include_superseded: "true" });
      if (limit !== undefined) params.set("limit", String(limit));
      if (offset !== undefined) params.set("offset", String(offset));
      if (type) params.set("type", type);
      if (q) params.set("q", q);
      if (consolidationState) params.set("consolidation_state", consolidationState);
      if (state) params.set("state", state);
      if (documentId) params.set("document_id", documentId);
      const direct = await fetch(dataplaneBankUrl(bankId, `/memories/list?${params}`), { headers: getDataplaneHeaders(), cache: "no-store" });
      return NextResponse.json(await direct.json(), { status: direct.status });
    }

    const response = await evolvingProfileClient.listMemories(bankId, {
      limit,
      offset,
      type,
      q,
      consolidationState,
      state,
      documentId,
    });

    return NextResponse.json(response, { status: 200 });
  } catch (error) {
    console.error("Error listing memory units:", error);
    return NextResponse.json(
      localizeApiErrorPayload(request, {
        error: "Failed to list memory units",
        errorKey: "api.errors.memories.list",
      }),
      { status: 500 }
    );
  }
}

// Note: Individual memory unit deletion is not yet supported by the API
// Use clearBankMemories to delete all memories for a bank instead
export async function DELETE(request: NextRequest) {
  return NextResponse.json(
    localizeApiErrorPayload(request, {
      error:
        "Individual memory unit deletion is not yet supported. Use clear all memories instead.",
      errorKey: "api.errors.generic.unsupportedIndividualMemoryDelete",
    }),
    { status: 501 } // Not Implemented
  );
}
