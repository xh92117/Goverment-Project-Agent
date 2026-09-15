import { afterEach, expect, it, vi } from "vitest";

import {
  activateStandards,
  buildStandards,
  getStandardsCatalog,
} from "@/features/ndt/standards-api";
import type { StandardImport } from "@/features/ndt/standards-api";

afterEach(() => vi.unstubAllGlobals());

it("pins scope and generation, preserves CSRF and sends publication concurrency", async () => {
  const fetchMock = vi
    .fn()
    .mockImplementation(() => Promise.resolve(Response.json({})));
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("document", { cookie: "csrf_token=test-csrf" });
  const body: StandardImport = {
    base_generation: "gen_previous",
    pages: [],
    metadata: {
      standard_number: "SYNTHETIC",
      edition: "1",
      title: "Test",
      method: "impact_echo",
      status: "unknown",
      source: "synthetic",
      status_source: null,
      status_checked_on: null,
      effective_on: null,
      replaces: [],
      license: {
        authorization_source: "test",
        store_full_text: false,
        display: false,
        snippets: false,
        export: false,
        external_model: false,
        external_embedding: false,
        snippet_chars: 240,
      },
    },
  };
  await getStandardsCatalog("private", "gen / 1");
  await buildStandards("public", body, "build-key");
  await activateStandards("public", "gen_new", 7, "activate-key");
  const calls = fetchMock.mock.calls as [string, RequestInit][];
  expect(calls[0]![0]).toContain("scope=private&generation=gen%20%2F%201");
  expect(calls[1]![0]).toContain("/standards/builds?scope=public");
  expect(JSON.parse(calls[1]![1].body as string)).toEqual(body);
  expect(calls[2]![0]).toContain("/standards/activation?scope=public");
  expect(JSON.parse(calls[2]![1].body as string)).toEqual({
    generation: "gen_new",
    expected_version: 7,
  });
  for (const [, init] of calls) expect(init.credentials).toBe("include");
  expect(new Headers(calls[1]![1].headers).get("X-CSRF-Token")).toBe(
    "test-csrf",
  );
  expect(new Headers(calls[1]![1].headers).get("Idempotency-Key")).toBe(
    "build-key",
  );
});

it("propagates stale publication conflicts instead of reporting success", async () => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValue(
        Response.json({ detail: "Stale expected_version" }, { status: 409 }),
      ),
  );
  await expect(
    activateStandards("private", "gen_old", 0, "key"),
  ).rejects.toMatchObject({ status: 409 });
});
