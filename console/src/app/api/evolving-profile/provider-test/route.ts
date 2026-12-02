import { proxyAwarePostJson, savedProviderKey } from "@/lib/provider-http";
import { NextResponse } from "next/server";

function friendlyError(error: unknown) {
  const message = error instanceof Error ? error.message : String(error ?? "");
  if (/ByteString|greater than 255|character at index/i.test(message)) {
    return "连接测试失败：页面中的掩码密钥不能直接发送，请重新输入真实 API Key。";
  }
  if (/ECONNREFUSED|ENOTFOUND|EAI_AGAIN|URLError|fetch failed|network|timeout|timed out|aborted/i.test(message)) {
    return "连接测试失败：无法连接到该 Provider，请检查 Base URL、代理服务和端口。";
  }
  if (/401|403|unauthorized|forbidden|invalid.*(key|token)|authentication/i.test(message)) {
    return "连接测试失败：API Key 无效或没有访问权限，请检查密钥和模型配置。";
  }
  return "连接测试失败：Provider 返回了无法识别的错误，请检查配置后重试。";
}

function extractUpstreamError(bodyText: string): string {
  if (!bodyText) return "";
  try {
    const parsed = JSON.parse(bodyText);
    const msg = String(parsed?.error?.message || parsed?.message || "").trim();
    return msg.length > 180 ? `${msg.slice(0, 177)}...` : msg;
  } catch {
    return "";
  }
}

function statusError(status: number, model: string, bodyText: string) {
  const detail = extractUpstreamError(bodyText);
  const suffix = detail ? `：${detail}` : "";
  if (status === 401 || status === 403) {
    return `连接测试失败：API Key 无效或没有访问权限（HTTP ${status}）${suffix}`;
  }
  if (status === 404) {
    return `连接测试失败：接口或模型不存在（HTTP 404），请检查 Base URL 和模型名${suffix}`;
  }
  if (status === 429) {
    return `连接测试失败：触发频率或配额限制（HTTP 429）${suffix}`;
  }
  if (status >= 500) {
    return `连接测试失败：模型 ${model} 当前不可用（HTTP ${status}）${suffix}`;
  }
  return `连接测试失败：Provider 拒绝了模型调用（HTTP ${status}）${suffix}`;
}

export async function POST(request: Request) {
  try {
    const value = await request.json();
    const baseUrl = String(value.base_url || "").replace(/\/$/, "");
    const model = String(value.model || "");
    if (!baseUrl || !model) return NextResponse.json({ ok: false, error: "需要填写 Base URL 和模型名称" }, { status: 400 });
    const suppliedKey = String(value.api_key || "");
    const apiKey = suppliedKey.startsWith("••••") ? await savedProviderKey(value.slot, baseUrl) : suppliedKey;
    if (apiKey && [...apiKey].some((character) => character.charCodeAt(0) > 255)) {
      return NextResponse.json({ ok: false, error: "API Key 含有非 ASCII 字符，请填写真实 API Key；页面中的掩码不能直接发送。" }, { status: 400 });
    }
    const probeUrl = `${baseUrl}/chat/completions`;
    let res = await proxyAwarePostJson(
      probeUrl,
      apiKey,
      { model, messages: [{ role: "user", content: "ping" }], max_tokens: 1, temperature: 0 },
      15000,
    );
    if (!res.ok && res.status === 400 && /max_completion_tokens|max_tokens/i.test(res.bodyText)) {
      res = await proxyAwarePostJson(
        probeUrl,
        apiKey,
        { model, messages: [{ role: "user", content: "ping" }], max_completion_tokens: 16 },
        15000,
      );
    }
    if (!res.ok) {
      if (res.status > 0) {
        return NextResponse.json(
          { ok: false, status: res.status, model, error: statusError(res.status, model, res.bodyText) },
          { status: 502 },
        );
      }
      return NextResponse.json({ ok: false, error: friendlyError(res.error) }, { status: 502 });
    }
    return NextResponse.json({ ok: true, status: res.status, model, detail: "模型对话测试通过" }, { status: 200 });
  } catch (error) {
    return NextResponse.json({ ok: false, error: friendlyError(error) }, { status: 502 });
  }
}
