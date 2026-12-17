import { NextRequest, NextResponse } from "next/server";
import { localizeApiErrorPayload } from "@/lib/i18n/api-errors";
import { sdk, lowLevelClient } from "@/lib/evolving-client";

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

    const type = searchParams.get("type") || searchParams.get("fact_type");
    const limit = searchParams.get("limit");
    const q = searchParams.get("q");
    const tags = searchParams.getAll("tags");
    // Forward an explicit match mode if the caller set one (e.g. "exact" for
    // observation-scope filtering, which also drives the global/untagged scope
    // when no tags are present). Otherwise default to all_strict when tags are
    // present (tag isolation), matching prior behavior.
    const tagsMatch = searchParams.get("tags_match") || (tags.length > 0 ? "all_strict" : undefined);
    const documentId = searchParams.get("document_id");
    const chunkId = searchParams.get("chunk_id");

    const response = await sdk.getGraph({
      client: lowLevelClient,
      path: { bank_id: bankId },
      query: {
        type: type || undefined,
        limit: limit ? Number(limit) : undefined,
        q: q || undefined,
        tags: tags.length > 0 ? tags : undefined,
        tags_match: tagsMatch,
        document_id: documentId || undefined,
        chunk_id: chunkId || undefined,
        // 衍生层过滤打开后，默认看不到已退役/被取代的观察；需要看取代历史的页面显式带上 include_superseded=true。
        include_superseded: searchParams.get("include_superseded") === "true" ? true : undefined,
      },
    });

    if (response.error || !response.data) {
      const http = (response as { response?: Response }).response;
      const error = response.error ?? { detail: http?.statusText };
      return NextResponse.json(error, { status: http?.status ?? 502 });
    }

    return NextResponse.json(response.data, { status: 200 });
  } catch (error) {
    console.error("Error fetching graph data:", error);
    return NextResponse.json(
      localizeApiErrorPayload(request, {
        error: "Failed to fetch graph data",
        errorKey: "api.errors.graph.fetch",
      }),
      { status: 500 }
    );
  }
}
