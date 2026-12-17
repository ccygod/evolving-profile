import { beforeEach, describe, expect, it, vi } from "vitest";

// 路由经 proxyAwarePostJson（本机 Python urllib，认系统代理）发请求，不再走全局 fetch；
// 测试替换这一层，避免真的发网络请求（本机设了 HTTP_PROXY 时曾返回代理的 502）。
const probe = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("@/lib/provider-http", () => ({
  proxyAwarePostJson: probe.post,
  savedProviderKey: vi.fn(async () => "sk-saved-key"),
}));

import { POST } from "@/app/api/evolving-profile/provider-test/route";

beforeEach(() => probe.post.mockReset());

function request(payload: Record<string, unknown>) {
  return new Request("http://localhost/api/evolving-profile/provider-test", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
}

describe("Provider 连接测试", () => {
  it("不会把页面掩码写入 Authorization，并返回中文成功状态", async () => {
    probe.post.mockResolvedValue({ ok: true, status: 200, bodyText: "{}" });

    const response = await POST(request({ base_url: "http://provider.test/v1", model: "demo", api_key: "••••bggK" }));
    const body = await response.json();
    expect(response.status).toBe(200);
    expect(body).toMatchObject({ ok: true, detail: "模型对话测试通过" });
    const sentKey = probe.post.mock.calls[0][1] as string;
    expect(sentKey).toBe("sk-saved-key");
    expect(sentKey).not.toContain("•");
    expect(probe.post.mock.calls[0][0]).toBe("http://provider.test/v1/chat/completions");
  });

  it("拒绝非 ASCII 密钥并给出中文提示", async () => {
    const response = await POST(request({ base_url: "http://provider.test/v1", model: "demo", api_key: "密钥" }));
    const body = await response.json();
    expect(response.status).toBe(400);
    expect(body.error).toContain("API Key 含有非 ASCII 字符");
  });

  it("不把 ByteString 等底层英文异常直接返回给页面", async () => {
    // 代理层把底层异常折成 { ok:false, status:0, error }，路由再翻成中文提示
    probe.post.mockResolvedValue({ ok: false, status: 0, bodyText: "", error: "Cannot convert argument to a ByteString because the character at index 7 has a value of 8226 which is greater than 255." });

    const response = await POST(request({ base_url: "http://provider.test/v1", model: "demo", api_key: "sk-test" }));
    const body = await response.json();
    expect(response.status).toBe(502);
    expect(body.error).toBe("连接测试失败：页面中的掩码密钥不能直接发送，请重新输入真实 API Key。");
    expect(body.error).not.toContain("ByteString");
  });
});
