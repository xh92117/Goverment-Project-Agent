import { afterEach, describe, expect, it, vi } from "vitest";

import { libraryApi, uploadStandardsCorpus } from "@/features/knowledge/library-api";
import { ApiError } from "@/shared/api/client";

afterEach(() => vi.unstubAllGlobals());

describe("scoped library transport", () => {
  it("uploads a standards migration ZIP separately from document uploads", async () => {
    const digest = "a".repeat(64);
    const file = new File(["synthetic migration package"], "standards.zip");
    const controller = new AbortController();
    const receipt = { database_sha256: digest, status: "staged", activates: false };
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify(receipt)));
    vi.stubGlobal("fetch", fetcher);

    await expect(uploadStandardsCorpus(file, digest, controller.signal)).resolves.toEqual(receipt);
    const [url, init] = fetcher.mock.calls[0] as [string, RequestInit];
    expect(url).toMatch(new RegExp(`/api/ndt/library/public/standards-corpus/stage\\?sha256=${digest}$`));
    expect(init.method).toBe("POST");
    expect(init.body).toBe(file);
    expect(init.signal).toBe(controller.signal);
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/zip");
  });

  it("keeps candidate testing in the requested scope and retains write identity", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ count: 0 })));
    vi.stubGlobal("fetch", fetcher);
    const controller = new AbortController();
    await libraryApi("private", "/recall", { search: { query: "synthetic" }, generation: "candidate" }, "stable-request", controller.signal);
    const [url, init] = fetcher.mock.calls[0] as [string, RequestInit];
    expect(url).toMatch(/\/api\/ndt\/library\/private\/recall$/);
    expect(new Headers(init.headers).get("Idempotency-Key")).toBe("stable-request");
    expect(init.signal).toBe(controller.signal);
    expect(JSON.parse(init.body as string)).toEqual({ search: { query: "synthetic" }, generation: "candidate" });
    expect(init.credentials).toBe("include");
  });

  it("preserves multipart boundaries and surfaces authorization failures", async () => {
    const form = new FormData();
    form.append("authorization_source", "synthetic fixture");
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "禁止公共库管理" }), { status: 403 }));
    vi.stubGlobal("fetch", fetcher);
    await expect(libraryApi("public", "/uploads", form)).rejects.toBeInstanceOf(ApiError);
    const [, init] = fetcher.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBe(form);
    expect(new Headers(init.headers).has("Content-Type")).toBe(false);
  });

  it("propagates cancellation so an old scope cannot finish its request", async () => {
    const controller = new AbortController();
    vi.stubGlobal("fetch", vi.fn((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(new DOMException("cancelled", "AbortError")));
    })));
    const pending = libraryApi("private", "", undefined, undefined, controller.signal);
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });
});
