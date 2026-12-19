import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { PageGuideButton } from "@/components/page-guide";

const messages = (locale: string) =>
  JSON.parse(readFileSync(join(__dirname, "..", "..", "src", "messages", `${locale}.json`), "utf-8"));
const render = (locale: string) =>
  renderToStaticMarkup(
    createElement(NextIntlClientProvider, {
      locale,
      messages: messages(locale),
      timeZone: "Asia/Shanghai",
      children: createElement(PageGuideButton, { view: "data" }),
    } as never),
  );

describe("PageGuideButton", () => {
  it("renders a labelled button in the reader's language and stays closed until clicked", () => {
    const zh = render("zh-CN");
    expect(zh).toContain('data-testid="page-guide-button"');
    expect(zh).toContain("引导");
    expect(zh).not.toContain("page-guide-overlay");
    expect(render("en")).toContain("Guide");
    expect(render("ja")).toContain(messages("ja").pageGuide.button);
  });
  it("is mounted on the top bar and on the sign-in screen", () => {
    const read = (p: string) => readFileSync(join(__dirname, "..", "..", "src", p), "utf-8");
    expect(read("components/bank-selector.tsx")).toContain("<PageGuideButton view={guideView} />");
    expect(read("app/[locale]/login/page.tsx")).toContain('<PageGuideButton view="login" />');
  });
});
