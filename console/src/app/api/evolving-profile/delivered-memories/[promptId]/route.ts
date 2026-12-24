import { NextRequest, NextResponse } from "next/server";
import { readFile } from "node:fs/promises";
import { deliveredMemories } from "@/lib/delivered-memories.server";
import { epStatePath } from "@/lib/ep-state-paths";

export const dynamic = "force-dynamic";

const RECEIPTS = process.env.EVOLVING_PROFILE_HOOK_RECEIPTS_PATH || epStatePath("audit/hook-output-receipts/production");
const INGRESS = process.env.EVOLVING_PROFILE_PROMPT_INGRESS_PATH || epStatePath("audit/prompt-ingress.jsonl");

export async function GET(_request: NextRequest, context: { params: Promise<{ promptId: string }> }) {
  const { promptId } = await context.params;
  const fingerprint = promptId.split(":", 1)[0];
  try {
    for (const line of (await readFile(INGRESS, "utf8")).split("\n").reverse()) {
      if (!line.includes(fingerprint)) continue;
      const row = JSON.parse(line);
      if (`${row.prompt_fingerprint}:${row.at}` === promptId) return NextResponse.json(await deliveredMemories(RECEIPTS, row));
    }
  } catch (error) {
    return NextResponse.json({ error: String((error as Error).message) }, { status: 500 });
  }
  return NextResponse.json({ found: false, at: null, items: [] });
}
