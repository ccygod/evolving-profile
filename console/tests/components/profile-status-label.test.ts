import { describe, expect, it } from "vitest";
import { profileStatusLabel } from "@/components/runtime-sections-view";

const current = { profile_id: "embedding-default", model: "m1", provider: "onnx", mode: "local", dimensions: 384, local_path: "/p", status: "configured" };

describe("embedding and reranker profile status label", () => {
  it("labels the profile that is actually in effect as in use, whatever status the file stored", () => {
    expect(profileStatusLabel({ ...current, status: "archived_configured" }, current, "zh-CN")).toBe("当前使用");
    expect(profileStatusLabel({ ...current, status: "archived_configured" }, current, "en")).toBe("In use");
  });
  it("does not call another profile in use just because the model name matches", () => {
    expect(profileStatusLabel({ ...current, profile_id: "other" }, current, "zh-CN")).toBe("备选档案");
    expect(profileStatusLabel({ ...current, profile_id: "other", status: "configured" }, current, "en")).toBe("Alternate profile");
  });
  it("says so when the current profile is switched off", () => {
    expect(profileStatusLabel({ ...current }, { ...current, enabled: false }, "zh-CN")).toBe("当前档案（未启用）");
  });
  it("keeps real states such as draft or inactive", () => {
    expect(profileStatusLabel({ ...current, profile_id: "x", model: "m2", status: "draft" }, current, "zh-CN")).not.toBe("备选档案");
  });
});

import { looksLikeDocumentationUrl } from "@/components/runtime-sections-view";
describe("provider base URL sanity check", () => {
  it("flags a console documentation page used as an endpoint", () => {
    expect(looksLikeDocumentationUrl("https://docs.bailian.console.aliyun.com/zh/model-studio/get-api-key")).toBe(true);
    expect(looksLikeDocumentationUrl("https://example.com/docs/quickstart")).toBe(true);
  });
  it("accepts real OpenAI-compatible endpoints and empty values", () => {
    expect(looksLikeDocumentationUrl("https://api.sudocode.chat/v1")).toBe(false);
    expect(looksLikeDocumentationUrl("https://llm-x.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")).toBe(false);
    expect(looksLikeDocumentationUrl("https://docs.example.com/v1")).toBe(false);
    expect(looksLikeDocumentationUrl("")).toBe(false);
    expect(looksLikeDocumentationUrl("not a url")).toBe(false);
  });
});
