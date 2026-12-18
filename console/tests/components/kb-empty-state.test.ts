import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

vi.mock("next-intl", () => ({ useLocale: () => "zh-CN", useTranslations: () => (key: string) => key }));

import { FlywheelEmpty, KbOnboarding, RolesMissing, libraryRole, visibleKbTabs } from "@/components/knowledge-plane-view";
import { KnowledgeStructure } from "@/components/knowledge-structure";

const onboarding = {
  what: "把你的 Markdown 文件夹挂成知识库。",
  steps: ["选一个目录", "点初始化", "让 AI 查阅"],
  init_command: "ep kb init ~/notes",
  init_command_alt: "python3 -m kb init ~/notes",
  after: ["AI 提案自动生效", "你可以随时撤销"],
};
const nav = { peek: () => {}, browse: () => {}, goTab: () => {}, logs: () => {}, locate: () => {} };

describe("knowledge base empty state", () => {
  it("renders the onboarding panel with steps, command, alt command and the init form", () => {
    const html = renderToStaticMarkup(createElement(KbOnboarding, { onboarding, onDone: () => {} }));
    expect(html).toContain('data-testid="kb-onboarding"');
    for (const s of onboarding.steps) expect(html).toContain(s);
    expect(html).toContain("ep kb init ~/notes");
    expect(html).toContain("python3 -m kb init ~/notes");
    expect(html).toContain("复制");
    expect(html).toContain("在这个目录初始化");
    expect(html).toContain("English");
    expect(html).not.toMatch(/undefined|NaN/);
  });

  it("survives a missing onboarding payload", () => {
    const html = renderToStaticMarkup(createElement(KbOnboarding, { onboarding: null, onDone: () => {} }));
    expect(html).toContain('data-testid="kb-onboarding"');
    expect(html).not.toMatch(/undefined|NaN/);
  });

  it("hides every tab that needs a library when empty, keeps the rest", () => {
    const empty = visibleKbTabs(true).map((t) => t.key);
    expect(empty).toEqual(["overview", "structure", "flywheel", "logs", "settings"]);
    for (const hidden of ["browse", "graph", "search", "hot", "review", "health", "index", "quality", "governance", "links"]) expect(empty).not.toContain(hidden);
    expect(visibleKbTabs(false).length).toBeGreaterThan(empty.length);
    expect(visibleKbTabs(false).map((t) => t.key)).toContain("browse");
  });

  it("flywheel shows the empty-state copy instead of an error", () => {
    const html = renderToStaticMarkup(createElement(FlywheelEmpty));
    expect(html).toContain("建好第一个库后");
    expect(html).toContain("你只保留撤销");
    expect(html).not.toMatch(/undefined|NaN/);
  });

  it("structure tab shows only the generic mechanism when empty", () => {
    const html = renderToStaticMarkup(createElement(KnowledgeStructure, { graph: { nodes: [], edges: [], mounts: [] }, status: { empty: true }, nav }));
    expect(html).toContain("kb-structure-generic");
    expect(html).toContain("kb-lifecycle");
    expect(html).not.toContain("kb-structure-mount");
    expect(html).not.toContain("座书库");
    expect(html).not.toMatch(/undefined|NaN/);
  });

  it("flywheel prompts for missing roles with why and fix", () => {
    const html = renderToStaticMarkup(createElement(RolesMissing, { roles: { missing: [{ role: "guide", why: "没有说明书", fix: "在主库 meta/ 下新建" }] } }));
    expect(html).toContain("kb-roles-missing");
    expect(html).toContain("没有说明书");
    expect(html).toContain("在主库 meta/ 下新建");
    expect(renderToStaticMarkup(createElement(RolesMissing, { roles: { missing: [] } }))).toBe("");
  });
});

describe("library roles are derived from ownership, not library names", () => {
  const ownership = [
    { mount: "lib-a", name: "主库甲", role: "primary", write_mode: "inbox_review" },
    { mount: "lib-b", name: "参考乙", role: "reference", write_mode: "own_process", skill: "my-skill" },
    { mount: "lib-c", name: "参考丙", role: "reference", write_mode: "own_process" },
  ];
  it("primary library: methodology + auto-effective with undo", () => {
    const r = libraryRole({ id: "lib-a" }, ownership);
    expect(r.what).toContain("你的方法论、规则、领域长文");
    expect(r.who).toBe("AI 提案 → 自动生效，可撤销");
  });
  it("reference library with a skill names the skill; without one falls back to its own process", () => {
    expect(libraryRole({ id: "lib-b" }, ownership).who).toBe("由 my-skill 按库内规范写回");
    expect(libraryRole({ id: "lib-c" }, ownership).who).toBe("按库内自己的流程写回");
  });
  it("structure lists reference libraries by their real names, and only when present", () => {
    const graph = { nodes: [], edges: [], mounts: [{ id: "lib-a", name: "主库甲", role: "primary" }, { id: "lib-b", name: "参考乙", role: "reference" }] };
    const withRef = renderToStaticMarkup(createElement(KnowledgeStructure, { graph, status: { empty: false, ownership, roles: {} }, nav }));
    expect(withRef).toContain("参考库（参考乙、参考丙）");
    expect(withRef).toContain("2 座书库");
    const noRef = renderToStaticMarkup(createElement(KnowledgeStructure, { graph, status: { empty: false, ownership: [ownership[0]], roles: {} }, nav }));
    expect(noRef).not.toContain("参考库（");
  });
});
