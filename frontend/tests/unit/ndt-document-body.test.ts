import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { draftVersionNeedsReadback, matchesDeliverableVersion } from "@/features/ndt/api";
import { DocumentBody } from "@/features/ndt/document-body";

// The shared renderer's KaTeX stylesheet requires a browser. This check isolates
// the editor contract; Markdown layout needs a separate browser inspection.
vi.mock("@/features/chat/markdown-renderer", () => ({
  MarkdownRenderer: ({ content, showControls, completeDocument }: { content: string; showControls?: boolean; completeDocument?: boolean }) =>
    createElement("div", { "data-document-content": content, "data-controls": String(showControls), "data-complete": String(completeDocument) }),
}));

describe("NDT document body", () => {
  it("keeps the saved body authoritative until version readback delivers that revision or a newer one", () => {
    const saved = { project_id: "project-a", deliverable_id: "report-a", version: 2, content_hash: "saved-sha" };
    const older = { ...saved, version: 1, content_hash: "older-sha" };
    const conflicting = { ...saved, content_hash: "conflicting-sha" };
    const newer = { ...saved, version: 3, content_hash: "newer-sha" };
    expect(draftVersionNeedsReadback(saved, undefined)).toBe(true);
    expect(draftVersionNeedsReadback(saved, older)).toBe(true);
    expect(draftVersionNeedsReadback(saved, conflicting)).toBe(true);
    expect(draftVersionNeedsReadback(saved, { ...newer, project_id: "other-project" })).toBe(true);
    expect(draftVersionNeedsReadback(saved, saved)).toBe(false);
    expect(draftVersionNeedsReadback(saved, newer)).toBe(false);
    expect(matchesDeliverableVersion(saved, newer)).toBe(false);
    expect(matchesDeliverableVersion(saved, saved)).toBe(true);
  });
  it("passes the complete report to the shared Markdown renderer in read-only mode", () => {
    const content = "# 检测报告\n\n## 检测结果\n\n| 测点 | 厚度 |\n| --- | --- |\n| A1 | 12.5 mm |";
    const html = renderToStaticMarkup(createElement(DocumentBody, {
      content,
    }));
    expect(html).toContain(`data-document-content="${content}"`);
    expect(html).toContain('data-controls="false"');
    expect(html).toContain('data-complete="true"');
    expect(html).toContain("复制正文");
    expect(html).not.toContain("正文已复制。");
    expect(html).not.toContain("<textarea");
  });

  it("keeps the complete original source in the editor, including duplicate headings and fenced text", () => {
    const content = "## 结果\n\n原始值：0.00 mm  \n\n```md\n## 不是章节\n```\n\n## 结果\n\nA & B <原文>\n";
    const html = renderToStaticMarkup(createElement(DocumentBody, { content, onChange: () => undefined, initialView: "edit" }));
    const encoded = content.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    expect(html).toContain(`>${encoded}</textarea>`);
    expect(html).toContain("编辑正文");
    expect(html).toContain("阅读预览");
    expect(html).toContain('aria-pressed="true"');
    expect(html).not.toContain("data-document-content");
  });

  it("offers a readable empty state and disables source changes while saving", () => {
    const html = renderToStaticMarkup(createElement(DocumentBody, {
      content: "", onChange: () => undefined, disabled: true,
    }));
    expect(html).toContain("正文尚未填写。");
    expect(html).toMatch(/<textarea[^>]*disabled=""/);
  });
});
