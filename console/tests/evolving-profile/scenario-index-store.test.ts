import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { mkdir, mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

const { DatabaseSync } = (process as any).getBuiltinModule("node:sqlite");
let root = "", json = "", file = "";
const session = (id: string, title: string) => ({ context_id: `session:${id}`, session_id: id, title, status: "model_reviewed", summary: { compact: title } });

beforeEach(async () => {
  root = await mkdtemp(path.join(tmpdir(), "ep-index-store-"));
  vi.stubEnv("EVOLVING_PROFILE_STATE_ROOT", root); vi.stubEnv("EVOLVING_PROFILE_BANK_ID", "bank-a"); vi.resetModules();
  await mkdir(path.join(root, "context"));
  json = path.join(root, "context/context-index.json"); file = path.join(root, "context/context-index.sqlite");
  await writeFile(json, JSON.stringify({ status: "ready", updated_at: "old", sessions: [session("a", "from json")], projects: [] }));
});
afterEach(async () => { vi.unstubAllEnvs(); await rm(root, { recursive: true, force: true }); });

function store(authority: string) {
  const db = new DatabaseSync(file);
  db.exec(`PRAGMA journal_mode=WAL;
    CREATE TABLE store(key TEXT PRIMARY KEY,value TEXT); CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE sessions(seq INTEGER PRIMARY KEY,data TEXT); CREATE TABLE projects(seq INTEGER PRIMARY KEY,data TEXT)`);
  const set = db.prepare("INSERT INTO store VALUES(?,?)");
  set.run("authority", JSON.stringify(authority)); set.run("store_id", JSON.stringify("s")); set.run("revision", "1");
  db.prepare("INSERT INTO meta VALUES('status',?)").run(JSON.stringify("ready"));
  db.prepare("INSERT INTO meta VALUES('updated_at',?)").run(JSON.stringify("new"));
  db.prepare("INSERT INTO sessions VALUES(2,?)").run(JSON.stringify(session("b", "second")));
  db.prepare("INSERT INTO sessions VALUES(1,?)").run(JSON.stringify(session("a", "from store")));
  return db;
}
const snapshot = async () => (await import("@/lib/scenario-data")).readScenarioSnapshot("bank-a");

it("uses the JSON until the store has taken over", async () => {
  expect((await snapshot()).index.sessions[0].title).toBe("from json");
  await writeFile(file, "");                                    // an import that was interrupted before it began
  expect((await snapshot()).index.sessions[0].title).toBe("from json");
  await rm(file); store("json").close();                        // rolled back
  expect((await snapshot()).index.sessions[0].title).toBe("from json");
});

it("reads the store in order, and its version follows the change counter", async () => {
  const db = store("sqlite");
  const first = await snapshot();
  expect(first.index.sessions.map((row: any) => row.title)).toEqual(["from store", "second"]);
  expect(first.index.updated_at).toBe("new");
  expect((await snapshot()).version).toBe(first.version);
  db.exec("UPDATE store SET value='2' WHERE key='revision'");   // still open: the write is only in the WAL
  expect((await snapshot()).version).not.toBe(first.version);
  db.close();
  await snapshot();
  expect((await readdir(path.join(root, "context"))).sort()).toEqual(["context-index.json", "context-index.sqlite"]);
});

it("reports an unreadable store instead of showing the JSON left by the migration", async () => {
  await writeFile(file, "not a database".repeat(500));
  const value = await snapshot();
  expect(value.index.sessions).toEqual([]);
  expect(value.index.status).toBe("unavailable_index_store_unreadable");
});
