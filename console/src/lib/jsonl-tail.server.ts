// Last lines of an append-only JSONL file without reading the rest of it.
import { open } from "node:fs/promises";

const CHUNK_BYTES = 1024 * 1024;

/** The last `limit` non-empty lines, oldest first. Throws when the file cannot be read. */
export async function readTailLines(filePath: string, limit: number, chunkBytes = CHUNK_BYTES): Promise<string[]> {
  if (limit <= 0) return [];
  const file = await open(/*turbopackIgnore: true*/ filePath, "r");
  try {
    let position = (await file.stat()).size, lineStarts = 0, following: number | undefined;
    const chunks: Buffer[] = [];
    while (position > 0 && lineStarts < limit) {
      const length = Math.min(chunkBytes, position);
      position -= length;
      const chunk = Buffer.alloc(length);
      let filled = 0;
      while (filled < length) {
        const { bytesRead } = await file.read(chunk, filled, length - filled, position + filled);
        if (!bytesRead) throw new Error("file shrank while it was read");
        filled += bytesRead;
      }
      // Bytes, not text: a chunk may start inside a multi-byte character, never inside a newline.
      for (let at = chunk.indexOf(10); at >= 0; at = chunk.indexOf(10, at + 1)) {
        const next = at + 1 < length ? chunk[at + 1] : following;
        if (next !== undefined && next !== 10) lineStarts += 1;
      }
      following = chunk[0];
      chunks.push(chunk);
    }
    return Buffer.concat(chunks.reverse()).toString("utf8").split("\n").filter(Boolean).slice(-limit);
  } finally { await file.close(); }
}
