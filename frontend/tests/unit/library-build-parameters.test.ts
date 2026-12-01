import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import {
  defaultParameters,
  defaultRetrieval,
  selectionFromUpload,
} from "@/features/knowledge/library-api";
import type { Selection, Upload } from "@/features/knowledge/library-api";
import {
  buildParameterError,
  LibraryBuildParameters,
  parseBuildPages,
} from "@/features/knowledge/library-build-parameters";
import {
  LibraryRetrievalParameters,
  retrievalParameterError,
} from "@/features/knowledge/library-retrieval-parameters";

describe("method settings", () => {
  it("exposes Wiki model and call budget without template or RAG fields", () => {
    const html = renderToStaticMarkup(
      createElement(LibraryBuildParameters, {
        method: "llm_wiki",
        value: {
          ...defaultParameters,
          wiki_model: "wiki-model",
          max_wiki_calls: 3,
        },
        onChange: vi.fn(),
        onInvalid: vi.fn(),
        onReset: vi.fn(),
        disabled: false,
        capabilities: {
          embedding: false,
          embedding_execution: "external",
          rerank: false,
          graph_models: ["wiki-model"],
        },
        templateType: "reference",
        onTemplateType: vi.fn(),
        externalEmbedding: false,
        onExternalEmbedding: vi.fn(),
      }),
    );
    expect(html).toContain("Wiki 整理模型");
    expect(html).toContain('<option value="wiki-model" selected="">');
    expect(html).toContain('value="3"');
    expect(html).not.toContain("模板用途");
    expect(html).not.toContain("块长");
    expect(
      buildParameterError({ ...defaultParameters, max_wiki_calls: 101 }),
    ).toContain("Wiki");
  });
  it("shows server-provided graph routing choices and preserves explicit selections", () => {
    const render = (extraction: "model" | "references") =>
      renderToStaticMarkup(
        createElement(LibraryBuildParameters, {
          method: "graph",
          value: {
            ...defaultParameters,
            graph_extraction: extraction,
            graph_profile: "patent",
          },
          onChange: vi.fn(),
          onInvalid: vi.fn(),
          onReset: vi.fn(),
          disabled: false,
          capabilities: {
            embedding: false,
            embedding_execution: "external",
            rerank: false,
            graph_prompts: {
              version: "fixture",
              profiles: { patent: "专利与技术交底" },
            },
          },
          templateType: "reference",
          onTemplateType: vi.fn(),
          externalEmbedding: false,
          onExternalEmbedding: vi.fn(),
        }),
      );
    const html = render("model");
    expect(html).not.toContain("知识领域");
    expect(html).toContain("文件内容类型");
    expect(html).toContain(
      '<option value="patent" selected="">专利与技术交底</option>',
    );
    expect(html).not.toContain("向量索引");
    expect(render("references")).not.toContain("文件内容类型");
  });

  it("preserves literal delimiter settings and validates RAG bounds", () => {
    expect(
      buildParameterError({
        ...defaultParameters,
        chunk_strategy: "delimiter",
        delimiter: "\n\n",
      }),
    ).toBe("");
    expect(
      buildParameterError({
        ...defaultParameters,
        chunk_strategy: "delimiter",
        delimiter: "",
      }),
    ).toBe("请填写分块符");
    expect(retrievalParameterError(defaultRetrieval)).toBe("");
    for (const value of [
      { ...defaultRetrieval, limit: 21 },
      { ...defaultRetrieval, limit: 20, candidate_limit: 5 },
      { ...defaultRetrieval, similarity_threshold: NaN },
    ])
      expect(retrievalParameterError(value)).not.toBe("");
    const html = renderToStaticMarkup(
      createElement(LibraryRetrievalParameters, {
        value: { ...defaultRetrieval, strategy: "semantic" },
        onChange: vi.fn(),
        capabilities: {
          embedding: false,
          embedding_execution: "external",
          rerank: false,
        },
      }),
    );
    expect(html).toContain("语义检索（向量相似度）");
    expect(html).toContain("Top-K");
    expect(html).toContain("相似度阈值");
    expect(html).toContain("打开设置");
    expect(html).not.toContain('disabled=""');
  });
  it("provides distinct parent and child settings and rejects invalid combinations", () => {
    const value = {
      ...defaultParameters,
      chunk_strategy: "parent_child" as const,
    };
    const html = renderToStaticMarkup(
      createElement(LibraryBuildParameters, {
        method: "chunks",
        value,
        onChange: vi.fn(),
        onInvalid: vi.fn(),
        onReset: vi.fn(),
        disabled: false,
        capabilities: {
          embedding: false,
          embedding_execution: "external",
          rerank: false,
        },
        templateType: "report_template",
        onTemplateType: vi.fn(),
        externalEmbedding: false,
        onExternalEmbedding: vi.fn(),
      }),
    );
    expect(html).toContain("章节／条款分块");
    expect(html).toContain("父子分块");
    expect(html).toContain("父块长度");
    expect(html).toContain("子块长度");
    expect(html).not.toContain("重叠（估算 token）");
    expect(buildParameterError(value)).toBe("");
    for (const parameters of [
      { ...value, parent_target_tokens: 400 },
      { ...value, parent_target_tokens: 8001 },
      { ...value, overlap_tokens: 40 },
    ])
      expect(buildParameterError(parameters)).not.toBe("");
  });

  it.each<Selection["method"]>(["chunks", "graph", "wiki", "visual"])(
    "exposes editable parameters for %s without an upload",
    (method) => {
      const html = renderToStaticMarkup(
        createElement(LibraryBuildParameters, {
          method,
          value: defaultParameters,
          onChange: vi.fn(),
          onInvalid: vi.fn(),
          onReset: vi.fn(),
          disabled: false,
          capabilities: {
            embedding: false,
            embedding_execution: "external",
            rerank: false,
          },
          templateType: "report_template",
          onTemplateType: vi.fn(),
          externalEmbedding: false,
          onExternalEmbedding: vi.fn(),
        }),
      );
      if (method === "graph") {
        expect(html).not.toContain("块长");
        expect(html).not.toContain("重叠");
      } else {
        expect(html).toContain('value="400"');
        expect(html).toContain('value="0"');
      }
      expect(html).toContain("恢复默认");
      if (method === "wiki") {
        expect(html).toContain("模板用途");
        expect(html).toContain('value="200"');
      }
      if (method === "visual") {
        expect(html).toContain("页码");
        expect(html).toContain("缺字页面启用 OCR");
      }
      if (method === "chunks") expect(html).toContain("构建语义向量索引");
      else expect(html).not.toContain("构建语义向量索引");
    },
  );

  it("expands bounded page ranges and rejects malformed inputs", () => {
    expect(parseBuildPages("")).toEqual([]);
    expect(parseBuildPages("1, 3-5，4")).toEqual([1, 3, 4, 5]);
    for (const input of ["0", "1,", "3-2", "1-1001", "1.5", "-1", "a"])
      expect(() => parseBuildPages(input)).toThrow();
  });

  it("blocks invalid numeric settings instead of using old preview values", () => {
    expect(buildParameterError(defaultParameters)).toBe("");
    expect(
      buildParameterError({ ...defaultParameters, target_tokens: 99 }),
    ).not.toBe("");
    expect(
      buildParameterError({
        ...defaultParameters,
        target_tokens: 200,
        overlap_tokens: 200,
      }),
    ).not.toBe("");
    expect(
      buildParameterError({ ...defaultParameters, summary_chars: 501 }),
    ).not.toBe("");
    expect(
      buildParameterError({
        ...defaultParameters,
        semantic_index: true,
        max_embedding_chars: 0,
      }),
    ).not.toBe("");
  });

  const upload: Upload = {
    upload_id: "synthetic",
    filename: "template.docx",
    error: null,
    fields: [],
    authorization_source: "已获授权资料",
    recommendation: {
      method: "wiki",
      document_type: "report_template",
      parameters: { ...defaultParameters, overlap_tokens: 40 },
      reason: "synthetic",
    },
  };
  it("uses recommendations by default and preserves explicit pre-import choices", () => {
    expect(selectionFromUpload(upload).method).toBe("wiki");
    expect(selectionFromUpload(upload).parameters.overlap_tokens).toBe(40);
    const parameters = {
      ...defaultParameters,
      target_tokens: 650,
      overlap_tokens: 30,
      pages: [1, 3],
      ocr: true,
    };
    const result = selectionFromUpload(upload, {
      method: "visual",
      parameters,
      templateType: "plan_template",
      externalEmbedding: false,
    });
    expect(result.method).toBe("visual");
    expect(result.parameters).toEqual(parameters);
    expect(result.parameters).not.toBe(parameters);
    expect(result.permissions.authorization_source).toBe("已获授权资料");
    expect(result.permissions.external_model).toBe(false);
    expect(result.permissions.external_embedding).toBe(false);
  });
  it("binds the selected Wiki purpose without confirming template facts", () => {
    const result = selectionFromUpload(upload, {
      method: "wiki",
      parameters: { ...defaultParameters, summary_chars: 350 },
      templateType: "plan_template",
      externalEmbedding: false,
    });
    expect(result.document_type).toBe("plan_template");
    expect(result.parameters.summary_chars).toBe(350);
    expect(result.confirmed).toBe(false);
  });
});
