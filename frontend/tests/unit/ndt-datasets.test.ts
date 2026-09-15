import { afterEach, describe, expect, it, vi } from "vitest";

import {
  getPreview,
  importDataset,
  readOac,
  validateDataset,
  type Dataset,
} from "@/features/ndt/datasets-api";

afterEach(() => vi.unstubAllGlobals());

describe("NDT dataset transport", () => {
  it("uploads original bytes with cookie, CSRF and the retained retry key", async () => {
    vi.stubGlobal("document", { cookie: "csrf_token=csrf" });
    const fetchMock = vi
      .fn()
      .mockImplementation(() => Promise.resolve(new Response("{}")));
    vi.stubGlobal("fetch", fetchMock);
    const file = new File([new Uint8Array([0, 255, 3])], "原件 #1.bin");
    const controller = new AbortController();
    await importDataset("a/b", file, "same-key", controller.signal);
    await importDataset("a/b", file, "same-key", controller.signal);
    for (const [url, init] of fetchMock.mock.calls as [string, RequestInit][]) {
      expect(url).toBe(
        `/api/ndt/projects/a%2Fb/datasets?filename=${encodeURIComponent(file.name)}`,
      );
      expect(init.body).toBe(file);
      expect(init.credentials).toBe("include");
      expect(init.signal).toBe(controller.signal);
      const headers = new Headers(init.headers);
      expect(headers.get("Content-Type")).toBe("application/octet-stream");
      expect(headers.get("Idempotency-Key")).toBe("same-key");
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
    }
  });
  it("preserves declared parameters and expected version and surfaces conflicts", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response('{"detail":"version conflict"}', { status: 409 }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const dataset = {
      dataset_id: "d/a",
      version: 4,
      parameters: {
        note: { value: "declared", unit: "V", source: "operator" },
      },
    } as unknown as Dataset;
    await expect(
      validateDataset(
        "p",
        dataset,
        { kind: "waveform-csv-v1", oac_text: null },
        "key",
      ),
    ).rejects.toThrow("version conflict");
    expect(JSON.parse(fetchMock.mock.calls[0]?.[1].body as string)).toEqual({
      expected_version: 4,
      parameters: dataset.parameters,
      waveform_format: { kind: "waveform-csv-v1", oac_text: null },
    });
  });
  it("pins preview to dataset version, record, channel with a bounded point request", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("{}"));
    vi.stubGlobal("fetch", fetchMock);
    await getPreview("p", "d/a", 7, 3, 1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "/api/ndt/projects/p/datasets/d%2Fa/preview?version=7&record=3&channel=1&limit=1024",
    );
  });
  it("decodes BOM/GB18030 OAC and bounds input before reading", async () => {
    expect(
      await readOac(
        new File([new Uint8Array([239, 187, 191]), '{"x":1}'], "a.oac"),
      ),
    ).toBe('{"x":1}');
    expect(
      await readOac(new File([new Uint8Array([0xd6, 0xd0])], "a.oac")),
    ).toBe("中");
    await expect(
      readOac(new File(["a".repeat(16385)], "a.oac")),
    ).rejects.toThrow("16384");
    await expect(
      readOac(new File([new Uint8Array(65537)], "a.oac")),
    ).rejects.toThrow("过大");
  });
});
