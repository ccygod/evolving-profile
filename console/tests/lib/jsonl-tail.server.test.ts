import { afterEach, expect, it } from "vitest";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { readTailLines } from "@/lib/jsonl-tail.server";

const dirs: string[] = [];
afterEach(async () => { await Promise.all(dirs.splice(0).map((dir) => rm(dir, { recursive: true, force: true }))); });
async function write(text: string) {
  const dir = await mkdtemp(path.join(tmpdir(), "ep-tail-")); dirs.push(dir);
  const file = path.join(dir, "rows.jsonl"); await writeFile(file, text); return file;
}

it("returns the same lines as reading the whole file, whatever the chunk size", async () => {
  const rows = Array.from({ length: 40 }, (_, i) => JSON.stringify({ i, text: "虚构内容🎵".repeat(i % 7) }));
  for (const text of [rows.join("\n") + "\n", rows.join("\n"), "\n\n" + rows.join("\n\n") + "\n\n", "", "\n", rows[3]]) {
    const file = await write(text);
    for (const limit of [1, 5, 39, 40, 500]) for (const chunk of [1, 7, 64, 1 << 20]) {
      expect(await readTailLines(file, limit, chunk)).toEqual(text.split("\n").filter(Boolean).slice(-limit));
    }
  }
});

it("reports a missing file instead of pretending it is empty", async () => {
  await expect(readTailLines("/nonexistent/rows.jsonl", 5)).rejects.toThrow();
  expect(await readTailLines(await write("a\n"), 0)).toEqual([]);
});
