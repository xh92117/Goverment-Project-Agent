import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import type { AuthState } from "@/features/auth/route-policy";
import { LibraryStandardsUpdate } from "@/features/knowledge/library-standards-update";
import { StandardsUpdatePage } from "@/features/knowledge/standards-update";
import {
  readPublishedClause,
  searchPublishedStandards,
} from "@/features/knowledge/standards-update-api";

const adminId = "standards-admin";
const liveDigest = "a".repeat(64);
const archivedDigest = "b".repeat(64);
const stagedDigest = "c".repeat(64);

function renderPage(
  auth: AuthState,
  page: React.ReactElement = React.createElement(StandardsUpdatePage),
) {
  const client = new QueryClient();
  client.setQueryData(AUTH_STATE_QUERY_KEY, auth);
  client.setQueryData(["ndt-standards-corpus-versions", adminId, "public"], {
    revision: 5,
    active_digest: liveDigest,
    staged: [liveDigest, archivedDigest, stagedDigest],
    versions: [
      { digest: liveDigest, activated_at: "2026-11-09" },
      { digest: archivedDigest, activated_at: "2026-11-08" },
    ],
    can_rollback_to_empty: true,
  });
  return renderToStaticMarkup(
    React.createElement(QueryClientProvider, { client }, page),
  );
}

describe("public standards updates", () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each<AuthState>([
    {
      kind: "authenticated",
      user: { id: "user", email: null, system_role: "user" },
    },
    { kind: "anonymous" },
    { kind: "disabled" },
  ])("withholds the update controls from $kind", (auth) => {
    const html = renderPage(auth);
    expect(html).toContain("仅系统管理员可访问");
    expect(html).not.toContain("上传标准库迁移包");
    expect(html).not.toContain("已发布版许可");
    expect(html).not.toContain("查已发布标准");
  });

  it("offers an administrator separate candidate, live license and rollback controls", () => {
    const html = renderPage(
      {
        kind: "authenticated",
        user: { id: adminId, email: null, system_role: "admin" },
      },
      React.createElement(LibraryStandardsUpdate, { owner: adminId }),
    );
    expect(html).toContain("上传迁移包");
    expect(html).toContain("已发布版许可");
    expect(html).toContain("查已发布标准");
    expect(html).toContain("确认回退");
    expect(html).toContain(`value="${stagedDigest}"`);
    expect(html).toContain(`value="${archivedDigest}"`);
    expect(html).not.toContain(`value="${liveDigest}"`);
  });

  it("searches the published corpus and sends the exact granted reference when reading", async () => {
    const reference = {
      schema_version: "ndt-library-v2",
      scope: "public",
      owner: "",
      generation: `gen_${liveDigest.slice(0, 32)}`,
      document_id: `doc_${stagedDigest.slice(0, 32)}`,
      revision: liveDigest,
      anchor: `corpus:published:16:${archivedDigest}`,
      source_sha256: liveDigest,
      content_sha256: archivedDigest,
      context_start: 4,
      context_end: 84,
    } as const;
    const request = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ results: [{ reference }] }))
      .mockResolvedValueOnce(
        Response.json({ content: "条款正文", location: { source_page: 16 } }),
      );
    vi.stubGlobal("fetch", request);
    const signal = new AbortController().signal;

    const results = await searchPublishedStandards(
      {
        query: "",
        standard_number: "TEST 42",
        clause_number: "5.2.1",
      },
      signal,
    );
    await expect(
      readPublishedClause(results.results[0]!.reference, signal),
    ).resolves.toMatchObject({
      content: "条款正文",
      location: { source_page: 16 },
    });

    expect(request).toHaveBeenNthCalledWith(
      1,
      expect.stringMatching(
        /\/api\/ndt\/library\/public\/standards-corpus\/recall$/,
      ),
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          query: "",
          standard_number: "TEST 42",
          clause_number: "5.2.1",
          limit: 10,
          statuses: ["current", "unknown"],
        }),
        signal,
      }),
    );
    expect(request).toHaveBeenNthCalledWith(
      2,
      expect.stringMatching(
        /\/api\/ndt\/library\/public\/standards-corpus\/recall\/evidence$/,
      ),
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify(reference),
        signal,
      }),
    );
  });
});
