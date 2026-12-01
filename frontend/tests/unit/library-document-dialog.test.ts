import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type {
  ChunkDraft,
  Document,
  Hit,
} from "@/features/knowledge/library-api";
import {
  LibraryDocumentDialog,
  mergeDrafts,
  splitDraft,
} from "@/features/knowledge/library-document-dialog";
vi.mock("@/features/chat/markdown-renderer", () => ({
  MarkdownRenderer: ({ content }: { content: string }) =>
    createElement("div", null, content),
}));

const chunk: ChunkDraft = {
  anchor: "anchor-a",
  source_anchors: ["anchor-a"],
  title: "章节一",
  text: "第一段。\n\n第二段。",
  enabled: true,
};
describe("chunk adjustments", () => {
  it("splits without losing source lineage and merges distinct lineage", () => {
    const parts = splitDraft(chunk, 6);
    expect(parts.map((item) => item.text)).toEqual(["第一段。", "第二段。"]);
    expect(parts.every((item) => item.source_anchors[0] === "anchor-a")).toBe(
      true,
    );
    const combined = mergeDrafts(parts[0]!, {
      ...parts[1]!,
      source_anchors: ["anchor-b"],
    });
    expect(combined.source_anchors).toEqual(["anchor-a", "anchor-b"]);
    expect(combined.text).toBe(chunk.text);
    expect(() => splitDraft(chunk, 0)).toThrow("光标");
    expect(() => mergeDrafts(chunk, { ...chunk, enabled: false })).toThrow(
      "相同启用状态",
    );
  });
  it("shows a dialog with chapter navigation, full body and no unknown page noise", () => {
    const html = renderToStaticMarkup(
      createElement(LibraryDocumentDialog, {
        document: {
          title: "合成文件",
          edition: "1",
          contract: null,
        } as Document,
        hits: [
          {
            reference: { anchor: "a" },
            location: { title: "章节一", page: null },
            content: "完整正文",
          },
        ] as Hit[],
        loading: false,
        error: "",
        version: 0,
        active: false,
        onClose: vi.fn(),
        onPreview: vi.fn(),
        onBuild: vi.fn(),
        onEvidence: vi.fn(),
      }),
    );
    expect(html).toContain("<dialog");
    expect(html).toContain('aria-label="章节目录"');
    expect(html).toContain("完整正文");
    expect(html).toContain("高级设置");
    expect(html).toContain("核对原文");
    expect(html).not.toContain("C-001");
    expect(html).not.toContain("编辑分块");
    expect(html).not.toContain("添加分块");
    expect(html).not.toContain("页码未记录");
  });
});

it("opens graph sources without showing settings or chunk editing by default", () => {
  const html = renderToStaticMarkup(
    createElement(
      LibraryDocumentDialog,
      {
        document: {
          title: "图谱资料",
          method: "graph",
          contract: null,
        } as Document,
        hits: [
          {
            reference: { anchor: "source" },
            location: { title: "原文" },
            content: "关系原文",
          },
        ] as Hit[],
        loading: false,
        error: "",
        version: 0,
        active: true,
        onClose: vi.fn(),
        onPreview: vi.fn(),
        onBuild: vi.fn(),
        onEvidence: vi.fn(),
      },
      createElement("button", null, "文档设置"),
    ),
  );
  expect(html).toContain("关系原文");
  expect(html).toContain("高级设置");
  expect(html).toContain("核对原文");
  expect(html).not.toContain("文档设置");
  expect(html).not.toContain("分块");
});

it("shows Wiki pages with source and related-page navigation without chunk editing", () => {
  const reference: Hit["reference"] = {
    schema_version: "ndt-library-v2",
    scope: "private",
    owner: "synthetic",
    generation: "gen_" + "a".repeat(32),
    document_id: "doc_" + "b".repeat(32),
    revision: "c".repeat(64),
    anchor: "page",
    source_sha256: "d".repeat(64),
    content_sha256: "e".repeat(64),
  };
  const html = renderToStaticMarkup(
    createElement(LibraryDocumentDialog, {
      document: {
        title: "技术 Wiki",
        method: "llm_wiki",
        contract: null,
      } as Document,
      hits: [
        {
          kind: "llm_wiki_summary",
          title: "技术 Wiki",
          edition: "1",
          metadata: {} as Document,
          route: "wiki:page",
          reference,
          location: { title: "知识主题", page: null },
          content: "模型整理的主题说明",
          wiki: {
            sources: [
              {
                title: "原文条件",
                reference: { ...reference, anchor: "source" },
              },
            ],
            links: [
              {
                title: "关联主题",
                reference: { ...reference, anchor: "related" },
              },
            ],
            unresolved_links: [],
          },
        },
      ] as Hit[],
      loading: false,
      error: "",
      version: 0,
      active: true,
      onClose: vi.fn(),
      onPreview: vi.fn(),
      onBuild: vi.fn(),
      onEvidence: vi.fn(),
      onNavigate: vi.fn(),
    }),
  );
  expect(html).toContain("模型整理的主题说明");
  expect(html).toContain("出处 1");
  expect(html).toContain("关联主题");
  expect(html).not.toContain("编辑分块");
});
