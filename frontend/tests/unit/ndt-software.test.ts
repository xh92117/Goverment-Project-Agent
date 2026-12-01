import { afterEach, describe, expect, it, vi } from "vitest";

import type { Dataset } from "@/features/ndt/datasets-api";
import { importDatasetPair, pairSoftwareFiles, preflightSoftware, type SoftwarePackage } from "@/features/ndt/software-api";
import { analysisImageUrl, deleteAnalysis, publishAnalysisResult, type Analysis } from "@/features/ndt/workbench-api";

afterEach(() => vi.unstubAllGlobals());

describe("software pair intake and shared preflight", () => {
  it("forwards scope cancellation for publication and versioned deletion without an automatic retry", async () => {
    const controller = new AbortController();
    const fetcher = vi.fn((_url: string, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init.signal!.addEventListener("abort", () => reject(init.signal!.reason as Error), { once: true });
    }));
    vi.stubGlobal("fetch", fetcher);
    const publishing = publishAnalysisResult("target/a", "source/b", "analysis/a", "标题", "retained-key", controller.signal);
    const deleting = deleteAnalysis("source/b", { analysis_id: "analysis/a", revision: 7 } as Analysis, controller.signal);
    const reason = new DOMException("Scope changed", "AbortError");
    controller.abort(reason);
    await expect(publishing).rejects.toBe(reason);
    await expect(deleting).rejects.toBe(reason);
    const calls = fetcher.mock.calls as [string, RequestInit][];
    expect(calls).toHaveLength(2);
    expect(calls.every(([, init]) => init.signal === controller.signal)).toBe(true);
    expect(calls[0]![0]).toBe("/api/ndt/projects/target%2Fa/published-results");
    expect(new Headers(calls[0]![1].headers).get("Idempotency-Key")).toBe("retained-key");
    expect(calls[1]![0]).toBe("/api/ndt/projects/source%2Fb/analyses/analysis%2Fa?expected_revision=7");
  });
  it("pairs basenames and rejects duplicate, incomplete and unrelated files", () => {
    const file = (name: string) => new File(["bytes"], name);
    expect(pairSoftwareFiles([file("一号.BIN"), file("一号.oac3"), file("二号.bin"), file("二号.OAC3")]).pairs).toHaveLength(2);
    expect(pairSoftwareFiles([file("a.bin")]).errors[0]).toContain("缺少");
    expect(pairSoftwareFiles([file("a.bin"), file("a.bin"), file("a.oac3")]).errors[0]).toContain("同名");
    expect(pairSoftwareFiles([file("a.exe")]).errors).toHaveLength(1);
  });
  it("sends original files, CSRF and retained replay keys without a manual multipart boundary", async () => {
    vi.stubGlobal("document", { cookie: "csrf_token=csrf" });
    const fetcher = vi.fn().mockImplementation(() => Promise.resolve(new Response("{}")));
    vi.stubGlobal("fetch", fetcher);
    const bin = new File([new Uint8Array([0, 255])], "1.bin");
    const metadata = new File(['{"CDC":{}}'], "1.oac3");
    await importDatasetPair("p/a", bin, metadata, "replay-key");
    await importDatasetPair("p/a", bin, metadata, "replay-key");
    for (const [url, init] of fetcher.mock.calls as [string, RequestInit][]) {
      expect(url).toBe("/api/ndt/projects/p%2Fa/datasets/pair");
      const body = init.body as FormData;
      expect(body.get("bin")).toBe(bin);
      expect(body.get("metadata")).toBe(metadata);
      const headers = new Headers(init.headers);
      expect(headers.get("Content-Type")).toBeNull();
      expect(headers.get("Idempotency-Key")).toBe("replay-key");
      expect(headers.get("X-CSRF-Token")).toBe("csrf");
    }
  });
  it("pins explicit IAE import and addresses images by project and task", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response("{}"));
    vi.stubGlobal("fetch", fetcher);
    await importDatasetPair("p/a", new File(["bytes"], "1.bin"), new File(["{}"], "1.oac3"), "key", undefined, "iae");
    expect(fetcher.mock.calls[0]?.[0]).toBe("/api/ndt/projects/p%2Fa/datasets/pair?software_id=iae");
    expect(analysisImageUrl("p/a", "a/2", "preview")).toBe("/api/ndt/projects/p%2Fa/analyses/a%2F2/result/images/preview");
    expect(analysisImageUrl("p/a", "a/2", "original")).toBe("/api/ndt/projects/p%2Fa/analyses/a%2F2/result/images/original");
  });
  it("pins dataset and SOP versions without executable controls", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response("{}"));
    vi.stubGlobal("fetch", fetcher);
    const software = { software_id: "pole", version: "1.0", package_sha256: "a".repeat(64), operations: [{ id: "original" }] } as SoftwarePackage;
    const dataset = { dataset_id: "d", version: 2, raw_sha256: "b".repeat(64), input_manifest_sha256: "c".repeat(64) } as Dataset;
    await preflightSoftware("p", software, software.operations[0]!, [dataset], {});
    expect(JSON.parse(fetcher.mock.calls[0]![1].body as string)).toEqual({ software_id: "pole", software_version: "1.0", package_sha256: "a".repeat(64), operation_id: "original", inputs: [{ dataset_id: "d", dataset_version: 2, raw_sha256: "b".repeat(64), input_manifest_sha256: "c".repeat(64), parameters: {} }] });
  });
  it("retains each dataset's saved parameters and allows an explicit original-file choice", async () => {
    const fetcher = vi.fn().mockImplementation(() => Promise.resolve(new Response("{}")));
    vi.stubGlobal("fetch", fetcher);
    const software = { software_id: "pole", version: "1.0", package_sha256: "a".repeat(64), operations: [{ id: "original" }] } as SoftwarePackage;
    const parameter = (value: number) => ({ design_length: { value, unit: "vendor-original", source: "工作台人工输入" } });
    const datasets = [parameter(12), parameter(15), {}].map((parameters, index) => ({ dataset_id: `d${index}`, version: 2, raw_sha256: "b".repeat(64), parameters }) as Dataset);
    await preflightSoftware("p", software, software.operations[0]!, datasets, null);
    await preflightSoftware("p", software, software.operations[0]!, datasets, {});
    const inputs = (index: number) => JSON.parse(fetcher.mock.calls[index]![1].body as string).inputs;
    expect(inputs(0).map((input: {parameters: Dataset["parameters"]}) => input.parameters)).toEqual([parameter(12), parameter(15), {}]);
    expect(inputs(1).map((input: {parameters: Dataset["parameters"]}) => input.parameters)).toEqual([{}, {}, {}]);
  });
});
