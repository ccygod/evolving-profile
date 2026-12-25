import { EP_API_ENV, epStatePath } from "@/lib/ep-state-paths";
import { execFile, spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { mkdir, readFile, rename, unlink, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

const LOCAL_EP_PYTHON = path.join(homedir(), ".evolving-profile/runtime/python-3.11/bin/python");
const PYTHON_BIN = process.env.EVOLVING_PROFILE_PYTHON || (existsSync(LOCAL_EP_PYTHON) ? LOCAL_EP_PYTHON : "python3");

async function effectiveApiKey(): Promise<string> {
  try {
    const text = await readFile(EP_API_ENV, "utf8");
    const row = text.split(/\r?\n/).find((line) => line.startsWith("EVOLVING_PROFILE_API_LLM_API_KEY="));
    return row?.slice(row.indexOf("=") + 1).trim() || "";
  } catch {
    return "";
  }
}

function normalizeUrl(url: string | undefined | null): string {
  return String(url || "").trim().replace(/\/+$/, "");
}

export async function savedProviderKey(slot: unknown, baseUrl?: string): Promise<string> {
  try {
    const settings = JSON.parse(await readFile(epStatePath("config/runtime-settings.json"), "utf8"));
    const providers = settings.providers ?? {};
    if (slot === "primary") {
      return String(providers.primary?.api_key ?? "");
    }
    if (slot !== undefined && slot !== null && slot !== "" && !Number.isNaN(Number(slot))) {
      return String((providers.fallbacks ?? [])[Number(slot)]?.api_key ?? "");
    }
    const targetUrl = normalizeUrl(baseUrl);
    if (targetUrl) {
      if (normalizeUrl(providers.primary?.base_url) === targetUrl && providers.primary?.api_key) {
        return String(providers.primary.api_key);
      }
      for (const fb of providers.fallbacks ?? []) {
        if (normalizeUrl(fb?.base_url) === targetUrl && fb?.api_key) {
          return String(fb.api_key);
        }
      }
    }
  } catch {
    // Fall back to env below if runtime-settings.json is unavailable.
  }
  return effectiveApiKey();
}

export interface ProxyGetResult {
  ok: boolean;
  status: number;
  bodyText: string;
  error?: string;
}

const PY_HTTP_SCRIPT = `
import json, sys, urllib.error, urllib.request
req_data = json.loads(sys.stdin.read())
url = req_data["url"]
method = req_data.get("method") or "GET"
api_key = req_data.get("api_key") or ""
timeout_s = max(1.0, float(req_data.get("timeout_ms") or 10000) / 1000.0)
headers = {"Accept": "application/json", "User-Agent": "OpenAI/Python 1.0"}
data = None
if method == "POST":
    headers["Content-Type"] = "application/json"
    data = json.dumps(req_data.get("payload")).encode("utf-8")
if api_key:
    headers["Authorization"] = f"Bearer {api_key}"
req = urllib.request.Request(url, data=data, headers=headers, method=method)
try:
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        body = resp.read().decode("utf-8", "replace")
        print(json.dumps({"ok": True, "status": resp.status, "bodyText": body}))
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", "replace") if exc.fp else ""
    print(json.dumps({"ok": False, "status": exc.code, "bodyText": body, "error": f"HTTP {exc.code}"}))
except Exception as exc:
    print(json.dumps({"ok": False, "status": 0, "bodyText": "", "error": f"{type(exc).__name__}: {exc}"}))
`;

function runProxyAwareRequest(
  requestInput: { url: string; method: "GET" | "POST"; api_key: string; payload?: unknown; timeout_ms: number },
  timeoutMs: number,
): Promise<ProxyGetResult> {
  return new Promise((resolve) => {
    const child = spawn(PYTHON_BIN, ["-c", PY_HTTP_SCRIPT], {
      stdio: ["pipe", "pipe", "pipe"],
      env: process.env,
    });
    let stdout = "";
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill("SIGKILL");
      resolve({ ok: false, status: 0, bodyText: "", error: "TimeoutError: aborted" });
    }, timeoutMs + 2000);

    child.stdout.on("data", (chunk) => {
      stdout += String(chunk);
    });
    child.stderr.on("data", (chunk) => {
      stderr += String(chunk);
    });
    child.on("error", (err) => {
      clearTimeout(timer);
      resolve({ ok: false, status: 0, bodyText: "", error: `ECONNREFUSED: ${err.message}` });
    });
    child.on("close", () => {
      clearTimeout(timer);
      try {
        const parsed = JSON.parse(stdout.trim());
        resolve({
          ok: Boolean(parsed.ok),
          status: Number(parsed.status || 0),
          bodyText: String(parsed.bodyText || ""),
          error: parsed.error ? String(parsed.error) : undefined,
        });
      } catch {
        resolve({
          ok: false,
          status: 0,
          bodyText: "",
          error: stderr.trim() || "fetch failed",
        });
      }
    });
    child.stdin.write(JSON.stringify(requestInput));
    child.stdin.end();
  });
}

export function proxyAwareGetJson(url: string, apiKey: string, timeoutMs = 10000): Promise<ProxyGetResult> {
  return runProxyAwareRequest({ url, method: "GET", api_key: apiKey, timeout_ms: timeoutMs }, timeoutMs);
}

export function proxyAwarePostJson(
  url: string,
  apiKey: string,
  payload: unknown,
  timeoutMs = 15000,
): Promise<ProxyGetResult> {
  return runProxyAwareRequest({ url, method: "POST", api_key: apiKey, payload, timeout_ms: timeoutMs }, timeoutMs);
}

export interface ProviderSyncResult {
  env_synced: boolean;
  services_restarted: boolean;
  changed: boolean;
  error?: string;
}

function upsertEnvLines(originalText: string, updates: Record<string, string>): string {
  const lines = originalText.split(/\r?\n/);
  const seen = new Set<string>();
  const out = lines.map((line) => {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#") || !line.includes("=")) return line;
    const eq = line.indexOf("=");
    const key = line.slice(0, eq).trim();
    if (Object.prototype.hasOwnProperty.call(updates, key)) {
      seen.add(key);
      return `${key}=${updates[key]}`;
    }
    return line;
  });
  for (const [key, val] of Object.entries(updates)) {
    if (!seen.has(key)) {
      out.push(`${key}=${val}`);
    }
  }
  const trailingNewline = originalText.endsWith("\n") || originalText === "" ? "\n" : "";
  return out.join("\n").replace(/\n+$/, "") + trailingNewline;
}

export async function syncProvidersToEnvAndRestart(providers: any, envPath: string): Promise<ProviderSyncResult> {
  try {
    const updates: Record<string, string> = {};
    const primary = providers?.primary;
    const primBase = normalizeUrl(primary?.base_url);
    const primModel = String(primary?.model || "").trim();
    const primKey = String(primary?.api_key || "").trim();
    if (primBase && primModel) {
      updates.EVOLVING_PROFILE_API_LLM_PROVIDER = "openai";
      updates.EVOLVING_PROFILE_API_LLM_BASE_URL = primBase;
      updates.EVOLVING_PROFILE_API_LLM_MODEL = primModel;
      if (primKey && !primKey.startsWith("••••")) {
        updates.EVOLVING_PROFILE_API_LLM_API_KEY = primKey;
      }
    }

    const fallbacks = Array.isArray(providers?.fallbacks) ? providers.fallbacks : [];
    let fbIndex = 1;
    for (const fb of fallbacks) {
      const fbBase = normalizeUrl(fb?.base_url);
      const fbModel = String(fb?.model || "").trim();
      const fbKey = String(fb?.api_key || "").trim();
      if (!fbBase || !fbModel) continue;
      updates[`EVOLVING_PROFILE_API_LLM_${fbIndex}_PROVIDER`] = "openai";
      updates[`EVOLVING_PROFILE_API_LLM_${fbIndex}_BASE_URL`] = fbBase;
      updates[`EVOLVING_PROFILE_API_LLM_${fbIndex}_MODEL`] = fbModel;
      if (fbKey && !fbKey.startsWith("••••")) {
        updates[`EVOLVING_PROFILE_API_LLM_${fbIndex}_API_KEY`] = fbKey;
      }
      fbIndex += 1;
    }

    if (Object.keys(updates).length === 0) {
      return { env_synced: false, services_restarted: false, changed: false };
    }

    let originalText = "";
    try {
      originalText = await readFile(envPath, "utf8");
    } catch {
      originalText = "";
    }
    const nextText = upsertEnvLines(originalText, updates);
    if (nextText === originalText) {
      return { env_synced: true, services_restarted: false, changed: false };
    }

    await mkdir(path.dirname(envPath), { recursive: true });
    const tempPath = `${envPath}.${randomUUID()}.tmp`;
    try {
      await writeFile(tempPath, nextText, { mode: 0o600, flag: "wx" });
      await rename(tempPath, envPath);
    } finally {
      await unlink(tempPath).catch(() => undefined);
    }

    // An installation made by scripts/install.py is run by v6/services.py, which restarts on a changed file.
    if (process.env.EP_SUPERVISED === "1") return { env_synced: true, services_restarted: true, changed: true };

    const uid = typeof process.getuid === "function" ? process.getuid() : 501;
    let restarted = false;
    try {
      await execFileAsync("/bin/launchctl", ["kickstart", "-k", `gui/${uid}/com.evolving-profile.api-shadow`], { timeout: 10000 });
      await execFileAsync("/bin/launchctl", ["kickstart", "-k", `gui/${uid}/com.evolving-profile.worker`], { timeout: 10000 });
      restarted = true;
    } catch (err) {
      return {
        env_synced: true,
        services_restarted: false,
        changed: true,
        error: err instanceof Error ? err.message : String(err),
      };
    }
    return { env_synced: true, services_restarted: restarted, changed: true };
  } catch (err) {
    return {
      env_synced: false,
      services_restarted: false,
      changed: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}
