import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  EmbeddingProfileSelect,
  LibraryVectorStatus,
} from "@/features/knowledge/library-vector-status";
import { EmbeddingSettings } from "@/features/settings/embedding-settings";

const mocks = vi.hoisted(() => ({
  query: vi.fn(),
  mutation: vi.fn(),
  cache: vi.fn(),
}));
vi.mock("@tanstack/react-query", () => ({
  useQuery: mocks.query,
  useMutation: mocks.mutation,
  useQueryClient: mocks.cache,
}));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.cache.mockReturnValue({
    setQueryData: vi.fn(),
    invalidateQueries: vi.fn(),
  });
  mocks.mutation.mockReturnValue({ mutate: vi.fn(), isPending: false });
});

describe("embedding management", () => {
  it("does not expose configuration controls to an ordinary account", () => {
    mocks.query.mockReturnValue({
      data: {
        kind: "authenticated",
        user: { id: "user", system_role: "user" },
      },
    });
    const html = renderToStaticMarkup(createElement(EmbeddingSettings));
    expect(html).toContain("由管理员配置");
    expect(html).not.toContain("API Key");
    expect(mocks.query).toHaveBeenCalledTimes(1);
  });

  it("prefills the existing connection without copying its secret into an input", () => {
    mocks.query.mockReturnValueOnce({
      data: {
        kind: "authenticated",
        user: { id: "admin-a", system_role: "admin" },
      },
    });
    mocks.query.mockReturnValueOnce({
      data: {
        revision: 0,
        pending: null,
        default: {
          enabled: true,
          model: "live-embedding",
          base_url: "https://example.test/v1",
          dimensions: 1024,
          batch_size: 10,
          key_configured: true,
        },
      },
    });
    const html = renderToStaticMarkup(createElement(EmbeddingSettings));
    expect(html).toContain('value="live-embedding"');
    expect(html).toContain('type="password"');
    expect(html).toContain("留空保留");
    expect(html).toContain("保存待验证配置");
    expect(mocks.query.mock.calls[1]?.[0].queryKey).toEqual([
      "embedding-settings",
      "admin-a",
    ]);
  });

  it("shows actual counts and model mismatch instead of pretending completion", () => {
    mocks.query.mockReturnValue({
      data: {
        documents: [
          {
            document_id: "doc",
            state: "model_mismatch",
            indexed: 43,
            total: 45,
            model: null,
            dimensions: [1024],
            latest_job: null,
          },
        ],
      },
    });
    const html = renderToStaticMarkup(
      createElement(LibraryVectorStatus, {
        owner: "owner",
        scope: "private",
        generation: "gen",
        documentId: "doc",
      }),
    );
    expect(html).toContain("模型不匹配");
    expect(html).toContain("43");
    expect(html).toContain("45");
    expect(html).not.toContain("已完成");
    expect(mocks.query.mock.calls[0]?.[0].queryKey).toContain("owner");
  });

  it("keeps an available candidate an explicit choice instead of selecting it automatically", () => {
    mocks.query.mockReturnValue({
      data: {
        pending: {
          id: "emb_candidate",
          model: "candidate-model",
          dimensions: 1024,
        },
      },
    });
    const html = renderToStaticMarkup(
      createElement(EmbeddingProfileSelect, {
        owner: "owner",
        scope: "private",
        value: "",
        disabled: false,
        onChange: vi.fn(),
      }),
    );
    expect(html).toContain(
      '<option value="" selected="">沿用基础版本模型</option>',
    );
    expect(html).toContain("待验证：candidate-model");
  });
});
