/** The on-device models a user may switch, and the env file the API and worker launchers read last. */
export const LOCAL_MODEL_SWITCHES = {
  gemma: "EVOLVING_PROFILE_API_RECALL_DENSE_V2",
  qwen3: "EVOLVING_PROFILE_API_RECALL_DENSE_V3",
  rerank: "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK",
} as const;
export const IDLE_KEY = "EVOLVING_PROFILE_API_RECALL_HEAD_RERANK_IDLE_UNLOAD_MINUTES";
/** The supplementary retrieval models follow the same idle setting. */
export const DENSE_IDLE_KEY = "EVOLVING_PROFILE_API_RECALL_DENSE_IDLE_UNLOAD_MINUTES";
export const IDLE_CHOICES = [0, 5, 10, 30, 60];

export type LocalModelId = keyof typeof LOCAL_MODEL_SWITCHES;
export type LocalModelSettings = Record<LocalModelId, boolean> & { idle_minutes: number };

const on = (value: string | undefined) => ["1", "true", "yes", "on"].includes((value ?? "").trim().toLowerCase());

export function readLocalModels(env: Record<string, string>): LocalModelSettings {
  const minutes = Number(env[IDLE_KEY] ?? 0);
  return {
    gemma: on(env[LOCAL_MODEL_SWITCHES.gemma]),
    qwen3: on(env[LOCAL_MODEL_SWITCHES.qwen3]),
    rerank: on(env[LOCAL_MODEL_SWITCHES.rerank]),
    idle_minutes: Number.isInteger(minutes) && minutes > 0 ? minutes : 0,
  };
}

export function parseLocalModels(input: any): LocalModelSettings {
  for (const id of Object.keys(LOCAL_MODEL_SWITCHES)) {
    if (typeof input?.[id] !== "boolean") throw new Error(`invalid_local_model_switch:${id}`);
  }
  if (!IDLE_CHOICES.includes(input.idle_minutes)) throw new Error("invalid_idle_minutes");
  return { gemma: input.gemma, qwen3: input.qwen3, rerank: input.rerank, idle_minutes: input.idle_minutes };
}

export function localModelsEnv(settings: LocalModelSettings): string {
  const lines = Object.entries(LOCAL_MODEL_SWITCHES).map(([id, key]) => `${key}=${settings[id as LocalModelId]}`);
  return [...lines, `${IDLE_KEY}=${settings.idle_minutes}`, `${DENSE_IDLE_KEY}=${settings.idle_minutes}`].join("\n") + "\n";
}

/** `footprint` prints e.g. "python [123]: 64-bit    Footprint: 1015 MB (16384 bytes per page)". */
export function parseFootprintMb(output: string): number | null {
  const match = /Footprint:\s*([\d.]+)\s*(KB|MB|GB)/.exec(output);
  if (!match) return null;
  return Math.round(Number(match[1]) * { KB: 1 / 1024, MB: 1, GB: 1024 }[match[2] as "KB" | "MB" | "GB"]);
}
