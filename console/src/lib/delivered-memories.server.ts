import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { samePromptBinding } from "@/lib/prompt-binding";

type Json = Record<string, any>;
export type DeliveredMemory = { id: string; type: string | null; text: string; said_at: string | null; reason: string | null };

export function deliveredFromReceipt(receipt: Json): DeliveredMemory[] {
  return (Array.isArray(receipt.injected_items) ? receipt.injected_items : []).map((item: Json) => ({
    id: String(item.id ?? ""), type: item.type ?? null, text: String(item.text_preview ?? item.text ?? ""),
    said_at: item.mentioned_at ?? item.occurred_start ?? null, reason: item.admission?.reason ?? null,
  }));
}

/** The receipt of one prompt. Only files that name its turn are parsed: all of them together are over 100 MB. */
export async function deliveredMemories(directory: string, ingress: Json): Promise<{ found: boolean; at: string | null; items: DeliveredMemory[] }> {
  const marks = [ingress.hook_invocation_id, ingress.turn_id].filter((value) => typeof value === "string" && value.length >= 8);
  let files: string[] = [];
  try { files = (await readdir(directory)).filter((file) => file.endsWith(".json")); } catch { /* no receipts yet */ }
  let best: Json | null = null;
  for (const file of marks.length ? files : []) {
    try {
      const raw = await readFile(path.join(directory, file), "utf8");
      if (!marks.some((mark) => raw.includes(mark))) continue;
      const receipt = JSON.parse(raw);
      if (samePromptBinding(ingress, receipt) && (!best || String(receipt.at ?? "") > String(best.at ?? ""))) best = receipt;
    } catch { /* removed or half written: look at the others */ }
  }
  return best ? { found: true, at: best.at ?? null, items: deliveredFromReceipt(best) } : { found: false, at: null, items: [] };
}
