import { createElement, type ComponentProps } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type * as StreamdownModule from "streamdown";
import { describe, expect, it, vi } from "vitest";

import { MarkdownRenderer } from "@/features/chat/markdown-renderer";

vi.mock("streamdown", async (importOriginal) => {
  const actual = await importOriginal<typeof StreamdownModule>();
  return {
    ...actual,
    Streamdown: (props: ComponentProps<typeof actual.Streamdown>) =>
      createElement("div", { "data-controls": String(props.controls === true), "data-repair": String(props.parseIncompleteMarkdown) },
        createElement(actual.Streamdown, props)),
  };
});

describe("Markdown action controls", () => {
  it("keeps chat controls enabled by default and allows document readers to hide them", () => {
    expect(renderToStaticMarkup(createElement(MarkdownRenderer, { content: "正文" }))).toContain('data-controls="true"');
    expect(renderToStaticMarkup(createElement(MarkdownRenderer, { content: "正文", showControls: false }))).toContain('data-controls="false"');
  });

  it("continues hiding controls during streaming even when requested", () => {
    expect(renderToStaticMarkup(createElement(MarkdownRenderer, { content: "正文", isStreaming: true, showControls: true }))).toContain('data-controls="false"');
  });

  it("renders finalized document headings and literal unmatched syntax without stream repair", () => {
    const content = "## 检测结果\n\n## 检测结果\n\n```text\n## 示例标题\n```\n\n## 检测结论\n\n**未闭合的原文";
    const document = renderToStaticMarkup(createElement(MarkdownRenderer, { content, completeDocument: true, showControls: false }));
    const streaming = renderToStaticMarkup(createElement(MarkdownRenderer, { content, isStreaming: true }));
    expect(document).toContain('data-repair="false"');
    expect(streaming).toContain('data-repair="true"');
    expect(Array.from(document.matchAll(/<h2\b[^>]*>([^<]+)<\/h2>/g), (match) => match[1])).toEqual(["检测结果", "检测结果", "检测结论"]);
    expect(document).toContain("**未闭合的原文");
    expect(streaming).not.toContain("**未闭合的原文");
  });

  it.each([false, true])("preserves numeric ranges and ordinary Markdown during streaming=%s", (isStreaming) => {
    const content = "龄期(7~900)d，强度(12~55)MPa。\n\n~~撤回文字~~\n\n|对象|范围|\n|---|---|\n|试件|2~8|\n\n$$x^2$$";
    const html = renderToStaticMarkup(createElement(MarkdownRenderer, { content, isStreaming }));
    expect(html).toContain("龄期(7~900)d，强度(12~55)MPa。");
    expect(html.match(/<del[ >]/g)).toHaveLength(1);
    expect(html).toContain("撤回文字</del>");
    expect(html).toContain("<table");
    expect(html).toContain("2~8");
    expect(html).toContain("katex");
  });
});
