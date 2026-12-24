"use client";
import { useState } from "react";
import { DocumentChunkModal } from "@/components/document-chunk-modal";
import { inlineUiText } from "@/lib/inline-i18n";

type Reference = { quote?: string; event_at?: string; document_id?: string; chunk_id?: string };

/** What the person said that a preference rests on. A quote kept twice (one per memory) is shown once. */
export function quotesOf(refs: Reference[]): Reference[] {
  const seen = new Set<string>();
  return refs.filter((ref) => {
    const quote = ref.quote?.trim();
    if (!quote || seen.has(quote)) return false;
    seen.add(quote);
    return true;
  });
}

export function PreferenceEvidence({ refs }: { refs: Reference[] }) {
  const [chunk, setChunk] = useState<string | null>(null);
  const quotes = quotesOf(refs);
  if (!quotes.length) return null;
  return (
    <div>
      <h4 className="text-xs font-semibold">{inlineUiText("依据的原话")}</h4>
      <ul className="mt-1 space-y-2">
        {quotes.map((ref) => (
          <li key={ref.quote} className="border-l-2 border-border pl-3 text-xs leading-5">
            <p data-i18n-ignore="true" className="whitespace-pre-wrap break-words">{ref.quote}</p>
            <p className="text-muted-foreground">
              {ref.event_at ? <span data-i18n-ignore="true">{new Date(ref.event_at).toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai" })}</span> : null}
              {ref.chunk_id ? <button type="button" className="ml-2 underline underline-offset-2" onClick={() => setChunk(ref.chunk_id ?? null)}>{inlineUiText("看前后文")}</button> : null}
            </p>
          </li>
        ))}
      </ul>
      {chunk ? <DocumentChunkModal type="chunk" id={chunk} onClose={() => setChunk(null)} /> : null}
    </div>
  );
}
