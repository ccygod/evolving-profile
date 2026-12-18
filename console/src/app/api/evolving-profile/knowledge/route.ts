import { NextRequest, NextResponse } from "next/server";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { EP_RUNTIME_PYTHON, epStatePath } from "@/lib/ep-state-paths";

// Knowledge plane (知识平面): one route, one Python dispatcher, one audit log.
// Reads are GET-safe; anything that writes (review, config, index) must be POST.
const execFileAsync = promisify(execFile);
const ADAPTER_DIR = epStatePath("runtime/host-adapter");

const READ_ACTIONS = new Set([
  "status", "overview", "search", "read", "browse", "graph", "commit_detail", "doc", "doc_at", "mount_test", "health", "index_status",
  "schedule_status", "quality", "links", "review_list", "logs", "config_get", "qmd_compare", "usage", "prompt_activity", "meta_review",
  "coverage", "flywheel", "review_pending", "roles",
]);
const WRITE_ACTIONS = new Set([
  "index_build", "vectors_reset", "schedule_apply", "reveal", "golden_save", "golden_delete", "golden_run", "review_accept", "review_reject", "review_restore",
  "review_defer", "review_undo", "propose", "logs_clear", "config_set", "config_reset", "init_starter",
]);
const SLOW_ACTIONS = new Set(["index_build", "vectors_reset", "golden_run", "health", "review_accept", "review_undo", "links", "init_starter"]);

async function run(action: string, args: Record<string, unknown>) {
  const code = [
    "import json, sys",
    `sys.path.insert(0, ${JSON.stringify(ADAPTER_DIR)})`,
    "from lib.knowledge_plane import dispatch",
    "print(json.dumps(dispatch(sys.argv[1], json.loads(sys.argv[2])), ensure_ascii=False, default=str))",
  ].join("\n");
  const { stdout } = await execFileAsync(EP_RUNTIME_PYTHON, ["-c", code, action, JSON.stringify(args)], {
    timeout: SLOW_ACTIONS.has(action) ? 900_000 : 60_000,
    maxBuffer: 64 * 1024 * 1024,
    env: { ...process.env, HF_HUB_OFFLINE: "1", TRANSFORMERS_OFFLINE: "1" },
  });
  const lines = stdout.trim().split("\n");
  return JSON.parse(lines[lines.length - 1]);
}

function respond(value: any) {
  const failed = value && typeof value === "object" && value.ok === false;
  return NextResponse.json(value, { status: failed ? 422 : 200 });
}

export async function GET(request: NextRequest) {
  const action = request.nextUrl.searchParams.get("action") || "status";
  if (!READ_ACTIONS.has(action)) return NextResponse.json({ ok: false, error: `read_action_not_allowed:${action}` }, { status: 400 });
  let args: Record<string, unknown> = {};
  try { args = JSON.parse(request.nextUrl.searchParams.get("args") || "{}"); } catch { /* keep empty */ }
  try { return respond(await run(action, args)); }
  catch (error) { return NextResponse.json({ ok: false, error: error instanceof Error ? error.message : String(error) }, { status: 500 }); }
}

export async function POST(request: NextRequest) {
  let body: any = {};
  try { body = await request.json(); } catch { /* empty */ }
  const action = String(body?.action || "");
  if (!READ_ACTIONS.has(action) && !WRITE_ACTIONS.has(action)) {
    return NextResponse.json({ ok: false, error: `unknown_action:${action}` }, { status: 400 });
  }
  const args = body?.args && typeof body.args === "object" ? { ...body.args } : {};
  if (["review_accept", "review_reject", "review_restore", "review_defer", "review_undo", "propose", "config_set", "config_reset", "init_starter", "logs_clear", "schedule_apply", "vectors_reset"].includes(action)) {
    // The browser can only act as "console", except importing an EP-promoted candidate.
    args.host = action === "propose" && args.host === "ep" ? "ep" : "console";
  }
  try { return respond(await run(action, args)); }
  catch (error) { return NextResponse.json({ ok: false, error: error instanceof Error ? error.message : String(error) }, { status: 500 }); }
}
