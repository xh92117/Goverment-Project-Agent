import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Catalog, Document } from "@/features/knowledge/library-api";
import type * as LibraryApiModule from "@/features/knowledge/library-api";
import { libraryApi } from "@/features/knowledge/library-api";
import { LibraryStandardsRecall } from "@/features/knowledge/library-standards-recall";
import { LibraryWorkspace } from "@/features/knowledge/library-workspace";

vi.mock("@/features/chat/markdown-renderer", () => ({
  MarkdownRenderer: ({ content }: { content: string }) =>
    createElement("div", null, content),
}));

const state = vi.hoisted(() => ({
  section: "build",
  role: "user",
  scope: "",
  authDisabled: false,
  documentsPending: false,
  documentsError: false,
  query: vi.fn(),
}));
vi.mock("@/features/knowledge/library-standards-update", () => ({
  LibraryStandardsUpdate: ({ owner }: { owner: string }) =>
    createElement("div", { "data-standard-update-owner": owner }),
}));
vi.mock("@/features/knowledge/library-api", async (importOriginal) => ({
  ...(await importOriginal<typeof LibraryApiModule>()),
  libraryApi: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  useSearchParams: () =>
    new URLSearchParams({
      section: state.section,
      scope: state.scope,
      project: "retained-project",
    }),
}));
vi.mock("@/features/auth/auth-gate", () => ({
  AUTH_STATE_QUERY_KEY: ["auth"],
}));
vi.mock("@/features/auth/route-policy", () => ({ probeAuthState: vi.fn() }));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({
    removeQueries: vi.fn(),
    invalidateQueries: vi.fn(),
  }),
  useQuery: (options: { queryKey: string[] }) => {
    state.query(options);
    const { queryKey } = options;
    return {
      data:
        queryKey[0] === "auth"
          ? state.authDisabled
            ? { kind: "disabled" }
            : {
                kind: "authenticated",
                user: { id: "synthetic-owner", system_role: state.role },
              }
          : queryKey[0] === "ndt-library"
            ? catalog
            : queryKey[0] === "ndt-library-documents"
              ? state.documentsError || state.documentsPending
                ? undefined
                : versionDocuments.filter(
                    (doc) => doc.generation === queryKey[3],
                  )
              : undefined,
      isPending:
        queryKey[0] === "ndt-library-documents" && state.documentsPending,
      isError: queryKey[0] === "ndt-library-documents" && state.documentsError,
    };
  },
}));

const catalog: Catalog = {
  active: null,
  revision: 0,
  documents: [],
  generations: [],
  events: [],
  jobs: [],
  test_sets: [],
  types: {
    standard: "标准与规程",
    plan_template: "方案模板",
    report_template: "报告模板",
    reference: "技术参考资料",
  },
  methods: [
    {
      id: "chunks",
      group: "分块",
      name: "结构分块",
      available: true,
      steps: ["本地解析", "候选检查"],
    },
    { id: "graph", group: "知识图谱", name: "明确引用关系", available: true },
    { id: "wiki", group: "LLM Wiki", name: "模板编译", available: true },
    { id: "visual", group: "其他方法", name: "PDF 图文定位", available: true },
    {
      id: "semantic",
      group: "其他方法",
      name: "语义分段",
      available: false,
      reason: "尚未接入",
    },
  ],
};
const render = () => renderToStaticMarkup(createElement(LibraryWorkspace));
const versionDocuments: Document[] = [];

it("separates standards lookup from document snapshot testing", () => {
  state.section = "recall";
  state.role = "admin";
  const markup = render();
  expect(markup).toContain("文档版本测试");
  expect(markup).toContain("已启用标准检索");
  expect(markup).toContain("测试版本");
  const standards = renderToStaticMarkup(
    createElement(LibraryStandardsRecall, {
      scope: "public",
      busy: false,
      run: vi.fn(),
      request: vi.fn(),
    }),
  );
  expect(standards).toContain("公共范围 · 已启用标准");
  expect(standards).toContain("按业务检索规则");
  expect(standards).not.toContain("测试版本");
});

beforeEach(() => {
  state.section = "build";
  state.role = "user";
  state.scope = "";
  state.authDisabled = false;
  state.documentsPending = false;
  state.documentsError = false;
  state.query.mockClear();
  vi.mocked(libraryApi).mockClear();
  catalog.active = null;
  catalog.revision = 0;
  catalog.documents = [];
  delete catalog.inventory;
  delete catalog.retrieval;
  catalog.generations = [];
  catalog.jobs = [];
  versionDocuments.length = 0;
});

describe("built candidate preview", () => {
  function seedCandidate() {
    catalog.generations = [
      { id: "candidate-1", status: "ready", created_at: "2026-10-21T08:00:00" },
    ];
    catalog.jobs = [
      {
        id: "job-1",
        state: "testable",
        error: null,
        created_at: "2026-10-21T08:00:00",
        result: { generation: "candidate-1", elapsed_ms: 10, changes: [] },
      },
    ];
    versionDocuments.push({
      document_id: "doc-1",
      revision: "rev-1",
      generation: "candidate-1",
      title: "合成候选文档",
      filename: "synthetic.md",
      document_type: "reference",
      method: "chunks",
      edition: "1",
      source_sha256: "hash",
      permissions: {
        store_full_text: true,
        display: true,
        snippets: true,
        export: false,
        external_model: false,
        external_embedding: false,
        authorization_source: "synthetic",
      },
      deleted: false,
      block_hashes: [],
      contract: null,
      warnings: [],
      change: "added",
      reused_blocks: 0,
    });
  }

  it("loads candidate documents by owner, scope and version before activation", async () => {
    seedCandidate();
    state.section = "documents";
    const html = render();
    expect(html).toContain("合成候选文档");
    expect(html).toContain("待确认启用");
    expect(html).toContain("资料名称");
    expect(html).not.toContain("<th>分块</th>");
    expect(html).not.toContain("<th>构建方法</th>");
    expect(html).not.toContain("查看版本");
    expect(html).not.toContain("导入资料");
    expect(html).not.toContain("尚无已启用文档");
    const options = state.query.mock.calls
      .map(([value]) => value)
      .find((value) => value.queryKey[0] === "ndt-library-documents");
    expect(options.queryKey).toEqual([
      "ndt-library-documents",
      "synthetic-owner",
      "private",
      "candidate-1",
      0,
    ]);
    expect(options.enabled).toBe(true);
    const signal = new AbortController().signal;
    await options.queryFn({ signal });
    expect(libraryApi).toHaveBeenCalledWith(
      "private",
      "/documents?generation=candidate-1",
      undefined,
      undefined,
      signal,
    );
  });

  it("keeps the active version as the default when candidates also exist", () => {
    seedCandidate();
    catalog.active = "active-1";
    catalog.generations.push({
      id: "active-1",
      status: "ready",
      created_at: "2026-10-20T08:00:00",
    });
    versionDocuments.push({
      ...versionDocuments[0]!,
      generation: "active-1",
      title: "合成启用文档",
    });
    state.section = "documents";
    const html = render();
    expect(html).toContain("合成启用文档");
    expect(html).not.toContain("合成候选文档");
    expect(html).not.toContain("查看版本");
  });

  it.each(["overview", "maintenance"])(
    "provides a preview entry from %s",
    (section) => {
      seedCandidate();
      state.section = section;
      expect(render()).toMatch(/<button[^>]*>预览<\/button>/);
    },
  );

  it("counts pending inventory in overview without presenting it as active", () => {
    seedCandidate();
    catalog.inventory = [...versionDocuments];
    state.section = "overview";
    const html = render();
    expect(html).toMatch(/技术参考资料.*?<strong>1<\/strong>/);
    expect(html).toMatch(/<strong>0<\/strong>文档库已启用/);
    state.section = "documents";
    expect(render()).toContain("合成候选文档");
  });

  it("distinguishes loading and read failure from an empty candidate", () => {
    seedCandidate();
    state.section = "documents";
    state.documentsPending = true;
    expect(render()).toContain("正在加载文档");
    expect(render()).not.toContain("此版本暂无文档");
    state.documentsPending = false;
    state.documentsError = true;
    expect(render()).toContain("重新读取文档");
    expect(render()).not.toContain("此版本暂无文档");
  });
});

describe("knowledge workspace navigation and import", () => {
  it("links to content search from the document list without starting a lookup", () => {
    state.section = "documents";
    const html = render();
    expect(html).toMatch(/<a[^>]*section=search[^>]*>查找内容<\/a>/);
    expect(html).toContain('aria-label="搜索资料"');
    expect(state.query).not.toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: expect.arrayContaining(["ndt-library-content-search"]),
      }),
    );
  });

  it("keeps a directly opened content search in the authenticated account's scope", () => {
    state.section = "search";
    state.scope = "public";
    catalog.active = "active-1";
    catalog.revision = 7;

    const html = render();

    expect(html).toContain("输入关键词或条款号");
    expect(html).not.toContain("测试版本");
    expect(html).not.toContain("已启用标准检索");
    expect(html).not.toContain('aria-label="管理范围"');
    expect(state.query).toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: [
          "ndt-library-content-search",
          "synthetic-owner",
          "private",
          "active-1",
          7,
          "",
        ],
        enabled: false,
      }),
    );
    expect(
      state.query.mock.calls.some(([option]) => option.queryKey.includes("public")),
    ).toBe(false);
  });

  it("does not offer content lookup when only a candidate version exists", () => {
    state.section = "search";
    catalog.generations = [
      { id: "candidate-1", status: "ready", created_at: "2026-10-21T08:00:00" },
    ];

    expect(render()).toContain("启用资料后即可查找内容。");
    expect(
      state.query.mock.calls.some(
        ([option]) => option.enabled && option.queryKey.includes("candidate-1"),
      ),
    ).toBe(false);
  });

  it("shows administrators a separate standard update entry and screen", () => {
    state.role = "admin";
    const management = render();
    expect(management).toContain("高级工具");
    expect(management).toContain('aria-label="上传资料"');

    state.section = "standards-update";
    const update = render();
    expect(update).toContain("<h1>标准库更新</h1>");
    expect(update).toContain('data-standard-update-owner="synthetic-owner"');
    expect(update).not.toContain('aria-label="上传资料"');
    expect(update).not.toContain('aria-label="管理范围"');
  });

  it.each([false, true])(
    "hides standard updates from users and auth-disabled sessions (%s)",
    (authDisabled) => {
      state.authDisabled = authDisabled;
      state.scope = "public";
      for (const section of ["documents", "standards-update"]) {
        state.section = section;
        const html = render();
        expect(html).not.toContain("标准库更新");
        expect(html).not.toContain("data-standard-update-owner");
        expect(html).toContain('aria-label="上传资料"');
        expect(html).not.toContain("公共知识库");
      }
      state.section = "recall";
      expect(render()).toContain("测试版本");
      expect(render()).not.toContain("已启用标准检索");
      expect(
        state.query.mock.calls.some(([option]) =>
          option.queryKey.includes("public"),
        ),
      ).toBe(false);
    },
  );

  it("loads public scope only for an authenticated administrator", () => {
    state.role = "admin";
    state.scope = "public";
    expect(render()).toContain("公共知识库");
    expect(state.query).toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: ["ndt-library", "synthetic-owner", "public", 0],
      }),
    );
  });

  it("pages version history without hiding the current library", () => {
    state.section = "maintenance";
    catalog.history = { offset: 0, limit: 20, total: 42, has_more: true };
    try {
      const html = render();
      expect(html).toContain("上一页历史");
      expect(html).toContain("下一页历史");
      expect(html).toContain("共 3 页");
      expect(state.query).toHaveBeenCalledWith(
        expect.objectContaining({
          queryKey: ["ndt-library", "synthetic-owner", "private", 0],
        }),
      );
    } finally {
      delete catalog.history;
    }
  });
  it("offers one file entry and confirms storage in a closed import dialog", () => {
    const html = render();
    const input = /<input[^>]*type="file"[^>]*>/.exec(html)?.[0];
    expect(input).toBeDefined();
    expect(input).not.toContain("disabled");
    expect(input).toContain("multiple");
    expect(html).toContain('aria-label="上传资料"');
    expect(html).toMatch(/<dialog[^>]*aria-labelledby="import-title"/);
    expect(html).not.toMatch(/<dialog[^>]* open/);
    expect(html).toContain("上传即确认有权保存原文");
    expect(html).not.toContain("上传并推荐方法");
    expect(html).not.toContain("预览构建");
    expect(html).not.toContain('aria-label="方法参数"');
    expect(html).toContain("<h1>知识库</h1>");
    expect(html).toMatch(
      /<header[^>]*>[\s\S]*?aria-label="上传资料"[\s\S]*?<\/header>/,
    );
    expect(html).not.toContain("添加文件后选择构建方法");
  });

  it("waits for uploaded files before displaying method choices", () => {
    const html = render();
    expect(html).not.toContain('aria-label="方法参数"');
    expect(html).not.toContain("RAG 检索设置");
    expect(html).not.toContain('aria-label="知识库模块"');
    expect(html).not.toContain("公共知识库");
  });

  it.each([
    ["overview", "概览"],
    ["documents", "知识库"],
    ["build", "知识库"],
    ["search", "知识库"],
    ["recall", "召回测试"],
    ["maintenance", "更新与历史"],
    ["graph", "知识图谱"],
    ["invalid", "知识库"],
  ])("restores section %s from the URL", (section, heading) => {
    state.section = section;
    expect(render()).toContain(`<h1>${heading}</h1>`);
  });
});
