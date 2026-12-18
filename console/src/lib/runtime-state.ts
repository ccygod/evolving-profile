/**
 * 设置页 / 记忆库配置页共用的"运行配置"读取结果校验。
 *
 * 接口失败、返回错误对象或字段缺失时，页面不能一直停在"正在读取"，更不能拿缺字段的数据去渲染后写回；
 * 统一在这里判定，给出可显示的失败原因。
 */
export type RuntimeStateResult = { ok: true; state: any } | { ok: false; reason: string };

const REQUIRED: Array<[string, (value: any) => boolean]> = [
  ["runtimeSettings", (value) => value && typeof value === "object" && !Array.isArray(value) && value.modules && typeof value.modules === "object"],
  ["model", (value) => value && typeof value === "object"],
  ["services", Array.isArray],
  ["hostIntegration", (value) => value && typeof value === "object"],
  ["backup", (value) => value && typeof value === "object"],
  ["context", (value) => value && typeof value === "object"],
];

export function validateRuntimeState(body: unknown): RuntimeStateResult {
  if (!body || typeof body !== "object" || Array.isArray(body)) return { ok: false, reason: "invalid_response" };
  const error = (body as any).error;
  if (typeof error === "string" && error) return { ok: false, reason: error.slice(0, 120) };
  for (const [key, check] of REQUIRED) if (!check((body as any)[key])) return { ok: false, reason: `missing_${key}` };
  return { ok: true, state: body };
}

export async function fetchRuntimeState(fetcher: typeof fetch = fetch, url = "/api/evolving-profile/runtime"): Promise<RuntimeStateResult> {
  try {
    const response = await fetcher(url, { cache: "no-store" });
    const body = await response.json().catch(() => null);
    if (!response.ok) return { ok: false, reason: (body && typeof body.error === "string" && body.error) ? body.error.slice(0, 120) : `http_${response.status}` };
    return validateRuntimeState(body);
  } catch (error) {
    return { ok: false, reason: error instanceof Error && error.name === "TimeoutError" ? "timeout" : "network_error" };
  }
}
