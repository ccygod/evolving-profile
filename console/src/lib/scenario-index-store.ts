import { createHash } from "node:crypto";
import { stat } from "node:fs/promises";
import { epStatePath } from "./ep-state-paths";

type Row = Record<string, any>;
type Statement = { get(...values: unknown[]): any; iterate(...values: unknown[]): Iterable<any> };
type Database = { exec(sql: string): void; prepare(sql: string): Statement; close(): void };

/**
 * The scenario index as host-adapter/lib/context_index_store.py stores it. Returns null while context-index.json is
 * still (or again) the truth. The store itself says which one is, so the page never shows a JSON left behind by the
 * migration: when the store exists but cannot be read, the result is "unavailable", not the old file.
 */
export async function readScenarioIndexStore(): Promise<{ value: Row; digest: string } | null> {
  const file = epStatePath("context/context-index.sqlite");
  try {
    await stat(file);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
    return unavailable("unavailable_index_store_unreadable");
  }
  // Built into Node 22.13+, so there is no native package to ship; asked for at run time, so bundlers never see it.
  const sqlite = (process as any).getBuiltinModule?.("node:sqlite") as { DatabaseSync: new (file: string) => Database } | undefined;
  if (!sqlite) return unavailable("unavailable_index_store_needs_node_22_13");
  let db: Database | null = null;
  try {
    db = new sqlite.DatabaseSync(file);
    // query_only instead of a read-only connection: that one would leave -wal/-shm files behind.
    db.exec("PRAGMA query_only=1; PRAGMA busy_timeout=5000; BEGIN");
    if (!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='store'").get()) return null;
    const setting = (key: string) => {
      const row = db!.prepare("SELECT value FROM store WHERE key=?").get(key);
      return row ? JSON.parse(row.value) : null;
    };
    if (setting("authority") !== "sqlite") return null;
    const value: Row = {};
    for (const row of db.prepare("SELECT key,value FROM meta").iterate()) value[row.key] = JSON.parse(row.value);
    for (const kind of ["sessions", "projects"]) {
      value[kind] = [];
      for (const row of db.prepare(`SELECT data FROM ${kind} ORDER BY seq`).iterate()) value[kind].push(JSON.parse(row.data));
    }
    // The change counter moves with every content change, so it can stand in for hashing the content.
    return { value, digest: createHash("sha256").update(`${setting("store_id")}:${setting("revision")}`).digest("hex") };
  } catch {
    return unavailable("unavailable_index_store_unreadable");
  } finally {
    db?.close();
  }
}

const unavailable = (status: string) => ({ value: { status, sessions: [], projects: [] } as Row, digest: "unavailable" });
