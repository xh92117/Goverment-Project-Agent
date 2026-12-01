import type * as React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { IAE_INPUT_FORMAT, type Dataset } from "@/features/ndt/datasets-api";
import type * as SoftwareApi from "@/features/ndt/software-api";
import { SoftwareWorkbench } from "@/features/ndt/software-workbench";
import type * as StandardsApi from "@/features/ndt/standards-api";
import { StandardsPanel } from "@/features/ndt/standards-panel";
import type * as WorkbenchApi from "@/features/ndt/workbench-api";
import { ApiError } from "@/shared/api/client";

// Invoke the shipped component handlers with controlled transport completion.
// React/Query adapters keep this runnable in the existing Node-only CI gate.
type Element = { type: unknown; key: string | null; props: Record<string, unknown> };
type Effect = { deps?: unknown[]; cleanup?: () => void };
type Driver = {
  slots: unknown[];
  cursor: number;
  pending: Array<() => void>;
  writes: unknown[];
  effects: Set<Effect>;
};
const adapter = vi.hoisted(() => ({
  active: null as Driver | null,
  queryKeys: [] as unknown[][],
  invalidate: vi.fn().mockResolvedValue(undefined),
  cancel: vi.fn().mockResolvedValue(undefined),
  remove: vi.fn(),
  refetch: vi.fn().mockResolvedValue(undefined),
  setQueryData: vi.fn(),
  fetchQuery: vi.fn().mockResolvedValue(undefined),
  preflight: vi.fn(),
  submitAnalysis: vi.fn(),
  cancelAnalysis: vi.fn(),
  retryAnalysis: vi.fn(),
  publish: vi.fn(),
  delete: vi.fn(),
  build: vi.fn(),
  activate: vi.fn(),
  catalog: { active: "old", revision: 3, generations: [{ id: "new", status: "ready", created_at: "2026-10-14" }], versions: [] },
  dataset: { dataset_id: "data", version: 1, filename: "data.bin", source_format: "test", parameters: {}, waveform_format: null },
  datasetsOverride: null as Dataset[] | null,
  analysis: { analysis_id: "analysis", dataset_id: "data", dataset_version: 1, recipe_id: "test.operation", recipe_version: "1", revision: 1, state: "succeeded", attempt: 1 },
  analysesOverride: null as WorkbenchApi.Analysis[] | null,
  catalogOverride: null as SoftwareApi.SoftwarePackage[] | null,
  result: { analysis_id: "analysis", result_id: "result", vendor_result: { Fcu: 1 }, warnings: [], provenance: {} },
  resultsOverride: null as Record<string, WorkbenchApi.AnalysisResult> | null,
  software: {
    software_id: "test", package_sha256: "hash", name: "软件", version: "1",
    operations: [{ id: "operation", name: "操作", input_formats: ["test"], parameters: [], recipe_id: "test.operation", recipe_version: "1" }],
    runtime: { blockers: [], can_execute: true },
  },
}));

vi.mock("react", async (original) => ({
  ...await original<typeof React>(),
  useState: (initial: unknown) => {
    const driver = adapter.active!;
    const slot = driver.cursor++;
    if (!(slot in driver.slots)) driver.slots[slot] = typeof initial === "function" ? (initial as () => unknown)() : initial;
    return [driver.slots[slot], (value: unknown) => {
      driver.slots[slot] = typeof value === "function" ? (value as (previous: unknown) => unknown)(driver.slots[slot]) : value;
      driver.writes.push([slot, driver.slots[slot]]);
    }];
  },
  useRef: (initial: unknown) => {
    const driver = adapter.active!;
    const slot = driver.cursor++;
    return driver.slots[slot] ??= { current: initial };
  },
  useMemo: (create: () => unknown, deps: unknown[]) => {
    const driver = adapter.active!;
    const slot = driver.cursor++;
    const previous = driver.slots[slot] as { deps: unknown[]; value: unknown } | undefined;
    if (previous && deps.every((value, index) => Object.is(value, previous.deps[index]))) return previous.value;
    const memo = { deps, value: create() };
    driver.slots[slot] = memo;
    return memo.value;
  },
  useEffect: (setup: () => (() => void) | undefined, deps?: unknown[]) => {
    const driver = adapter.active!;
    const slot = driver.cursor++;
    const previous = driver.slots[slot] as Effect | undefined;
    if (previous && deps && deps.length === previous.deps?.length && deps.every((value, index) => Object.is(value, previous.deps![index]))) return;
    const effect: Effect = { deps };
    driver.slots[slot] = effect;
    driver.effects.add(effect);
    driver.pending.push(() => { previous?.cleanup?.(); effect.cleanup = setup(); });
  },
}));
vi.mock("@tanstack/react-query", () => {
  const client = {
    invalidateQueries: adapter.invalidate, cancelQueries: adapter.cancel, removeQueries: adapter.remove,
    setQueryData: adapter.setQueryData, fetchQuery: adapter.fetchQuery,
  };
  return {
    useQueryClient: () => client,
    useQuery: (options: { queryKey: unknown[] }) => {
      adapter.queryKeys.push(options.queryKey);
      const key = options.queryKey;
      const kind = typeof key[2] === "string" && key[2].startsWith("standards:") ? key[2] : key[3] ?? key[2];
      const data = key[0] === "ndt-standards" ? adapter.catalog
        : kind === "projects" ? [{ project_id: "project", name: "项目" }]
        : kind === "software" ? adapter.catalogOverride ?? [adapter.software]
          : kind === "analyses" ? adapter.analysesOverride ?? [adapter.analysis]
            : kind === "analysis-result" ? (adapter.resultsOverride ? adapter.resultsOverride[String(key[4])] : adapter.result)
              : typeof kind === "string" && kind.startsWith("standards:") ? adapter.catalog : undefined;
      return { data, error: null, isPending: false, refetch: adapter.refetch };
    },
    useInfiniteQuery: () => ({ data: { pages: [adapter.datasetsOverride ?? [adapter.dataset]] }, isPending: false, error: null }),
  };
});
vi.mock("@/features/ndt/workbench-api", async (original) => ({
  ...await original<typeof WorkbenchApi>(),
  cancelAnalysis: adapter.cancelAnalysis,
  retryAnalysis: adapter.retryAnalysis,
  publishAnalysisResult: adapter.publish,
  deleteAnalysis: adapter.delete,
}));
vi.mock("@/features/ndt/software-api", async (original) => ({
  ...await original<typeof SoftwareApi>(),
  preflightSoftware: adapter.preflight,
  submitSoftwareAnalysis: adapter.submitAnalysis,
}));
vi.mock("@/features/ndt/standards-api", async (original) => ({
  ...await original<typeof StandardsApi>(),
  buildStandards: adapter.build,
  activateStandards: adapter.activate,
}));
vi.mock("@/features/ndt/analysis-result", () => ({ AnalysisImageResult: () => null, AnalysisResultPanel: () => null, RecordResultsTable: () => null, TELEGRAPHPOLE_RECIPE_ID: "telegraphpole.analyze-original", analysisErrorMessage: String, formatVendorValue: String }));
vi.mock("@/features/ndt/raw-waveform", () => ({ RawWaveform: () => null }));
vi.mock("@/features/ndt/software-pair-import", () => ({ SoftwarePairImport: () => null }));

function mount(component: (props: Record<string, unknown>) => unknown, props: Record<string, unknown>) {
  const driver: Driver = { slots: [], cursor: 0, pending: [], writes: [], effects: new Set() };
  const render = (nextProps = props) => {
    props = nextProps;
    driver.cursor = 0;
    adapter.active = driver;
    const tree = component(props);
    adapter.active = null;
    driver.pending.splice(0).forEach((run) => run());
    return tree;
  };
  return { driver, render, tree: render(), unmount: () => driver.effects.forEach((effect) => effect.cleanup?.()) };
}
function elements(tree: unknown): Element[] {
  if (Array.isArray(tree)) return tree.flatMap(elements);
  if (!tree || typeof tree !== "object" || !("props" in tree)) return [];
  const element = tree as Element;
  return [element, ...elements(element.props.children)];
}
function find(tree: unknown, type: string, text?: string) {
  const element = elements(tree).find((node) => node.type === type && (!text || node.props.children === text));
  if (!element) throw new Error(`Missing ${type}: ${text ?? ""}`);
  return element;
}
function child(tree: unknown, name: string) {
  const element = elements(tree).find((node) => typeof node.type === "function" && node.type.name === name);
  if (!element) throw new Error(`Missing component ${name}`);
  return element;
}
function mountElement(element: Element) {
  return mount(element.type as (props: Record<string, unknown>) => unknown, element.props);
}
function standards(owner = "owner", scope: "private" | "public" = "private") {
  const outer = mount(StandardsPanel as (props: Record<string, unknown>) => unknown, { owner, scope, canEdit: true });
  return typeof (outer.tree as Element).type === "function" ? mountElement(outer.tree as Element) : outer;
}
function softwareResult(owner = "owner", project = "project") {
  const workbench = mount(SoftwareWorkbench as (props: Record<string, unknown>) => unknown, { owner, project });
  const studio = mountElement(child(workbench.tree, "OperationStudio"));
  return { workbench, studio, result: mountElement(child(studio.tree, "CurrentResult")) };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (cause: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
async function flush() { for (let i = 0; i < 8; i++) await Promise.resolve(); }
function submit(panel: ReturnType<typeof standards>) {
  (find(panel.render(), "form").props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
}
function selectVersion(panel: ReturnType<typeof standards>) {
  (find(panel.render(), "select").props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "new" } });
}
function click(tree: unknown, label: string) { (find(tree, "button", label).props.onClick as () => void)(); }
function deletion(tree: unknown, deleted: () => void) {
  const element = child(tree, "DeleteAnalysisButton");
  const wrapper = mount(element.type as (props: Record<string, unknown>) => unknown, { ...element.props, onDeleted: deleted });
  return typeof (wrapper.tree as Element).type === "function" ? mountElement(wrapper.tree as Element) : wrapper;
}

beforeEach(() => {
  vi.clearAllMocks();
  adapter.queryKeys.length = 0;
  adapter.catalogOverride = null;
  adapter.datasetsOverride = null;
  adapter.analysesOverride = null;
  adapter.resultsOverride = null;
  adapter.invalidate.mockResolvedValue(undefined);
  adapter.publish.mockResolvedValue({});
  adapter.delete.mockResolvedValue(undefined);
  adapter.build.mockResolvedValue({ generation: "new", status: "ready" });
  adapter.activate.mockResolvedValue({ active: "new", revision: 4 });
  adapter.refetch.mockResolvedValue({ error: null });
  adapter.preflight.mockResolvedValue({ items: [{ can_submit: true }] });
  adapter.submitAnalysis.mockResolvedValue({ analysis_id: "submitted-analysis" });
  vi.stubGlobal("window", { confirm: () => true });
});
afterEach(() => vi.unstubAllGlobals());

describe("analysis submission recovery", () => {
  it("keeps the matching IAE preview labeled as a previous task while the next analysis runs", () => {
    const pole = { ...adapter.software, software_id: "telegraphpole" } as unknown as SoftwareApi.SoftwarePackage;
    const operation = { ...pole.operations[0]!, input_formats: [IAE_INPUT_FORMAT], recipe_id: "iae.impact-echo-contour",
      result_kind: "vendor_image_unreviewed" as const, parameter_mode: "task" as const };
    const iae = { ...pole, software_id: "iae", operations: [operation] };
    const dataset = { ...adapter.dataset, source_format: IAE_INPUT_FORMAT } as Dataset;
    const previous: WorkbenchApi.Analysis = {
      ...adapter.analysis,
      analysis_id: "old",
      project_id: "project",
      raw_sha256: "bin-digest",
      recipe_id: operation.recipe_id,
      software_id: "iae",
      attempt: { attempt_id: "attempt", attempt_number: 1, state: "succeeded" },
      progress: null,
    };
    const active = { ...previous, analysis_id: "next", state: "running" };
    const unrelated = { ...previous, analysis_id: "elsewhere", dataset_version: 2 };
    const image = { artifact_id: "contour", height: 500, width: 500, sha256: "digest", size_bytes: 12 };
    const result: WorkbenchApi.AnalysisResult = {
      ...adapter.result,
      analysis_id: previous.analysis_id,
      state: "succeeded",
      output_sha256: "output-digest",
      vendor_result: null,
      vendor_json: null,
      error_code: null,
      elapsed_seconds: 1,
      adapter_version: "1.0.0",
      platform: "windows",
      binary_sha256: {},
      images: {
        preview: { ...image, mime_type: "image/png" },
        original: { ...image, mime_type: "image/bmp" },
      },
    };
    adapter.catalogOverride = [iae, pole];
    adapter.datasetsOverride = [dataset, { ...dataset, dataset_id: "other", filename: "other.bin" }];
    adapter.analysesOverride = [active, unrelated, previous];
    adapter.resultsOverride = { old: result };

    const workbench = mount(SoftwareWorkbench as (props: Record<string, unknown>) => unknown, { owner: "owner", project: "project" });
    const softwarePicker = child(workbench.tree, "SoftwarePicker");
    expect(softwarePicker.props.selected).toBeUndefined();
    (softwarePicker.props.onSelect as (id: string) => void)("iae");
    const studio = mountElement(child(workbench.render(), "OperationStudio"));
    expect(child(studio.tree, "CurrentResult").props.analysis).toEqual(active);
    expect(child(studio.tree, "AnalysisImageResult").props).toMatchObject({ result, previous: true });
    expect(child(studio.tree, "AnalysisImageResult").props.exportContainer).toBeUndefined();

    const datasetPicker = elements(child(workbench.render(), "OperationStudio").props.intake).find((element) => element.type === "select" && element.props["aria-label"] === "当前数据");
    expect(datasetPicker).toBeDefined();
    (datasetPicker!.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: "other" } });
    const changed = studio.render(child(workbench.render(), "OperationStudio").props);
    expect(child(changed, "CurrentResult").props.analysis).toBeUndefined();
    expect(elements(changed).some((element) => typeof element.type === "function" && element.type.name === "AnalysisImageResult")).toBe(false);
    studio.unmount();
    workbench.unmount();
  });

  it("uses the selected software and operation and hides same-dataset results from the other operation", async () => {
    const first = adapter.software as unknown as SoftwareApi.SoftwarePackage;
    const firstOperation = first.operations[0]!;
    const secondOperation = { ...firstOperation, id: "compare", recipe_id: "second.compare" };
    const second = { ...first, software_id: "second", operations: [
      { ...firstOperation, recipe_id: "second.operation", runtime: { state: "blocked", can_execute: false, blockers: ["运行环境未就绪"] } },
      secondOperation,
    ] };
    adapter.catalogOverride = [first, second];
    const workbench = mount(SoftwareWorkbench as (props: Record<string, unknown>) => unknown, { owner: "owner", project: "project" });
    expect(elements(workbench.tree).some((element) => typeof element.type === "function" && element.type.name === "OperationStudio")).toBe(false);
    const changeOperation = (value: string) => {
      const select = elements(workbench.render()).find((element) => element.type === "select" && element.props["aria-label"] === "分析操作")!;
      (select.props.onChange as (event: { target: { value: string } }) => void)({ target: { value } });
    };
    (child(workbench.tree, "SoftwarePicker").props.onSelect as (id: string) => void)("second");
    changeOperation("operation");
    const blocked = mountElement(child(workbench.render(), "OperationStudio"));
    expect(find(blocked.tree, "button", "分析数据").props.disabled).toBe(true);
    blocked.unmount();
    changeOperation("compare");
    const studio = mountElement(child(workbench.render(), "OperationStudio"));
    expect(child(studio.tree, "CurrentResult").props.analysis).toBeUndefined();
    click(studio.render(), "分析数据");
    await flush();
    expect(adapter.preflight.mock.calls[0]?.slice(0, 3)).toEqual(["project", second, secondOperation]);
    expect(adapter.submitAnalysis.mock.calls[0]?.[1]).toMatchObject({
      recipe_id: "second.compare",
      recipe_version: "1",
      dataset_id: "data",
    });
    studio.render();
    expect(adapter.queryKeys).toContainEqual(["ndt", "owner", "project", "analysis-status", "submitted-analysis"]);
    adapter.catalogOverride = [first];
    expect(elements(workbench.render()).some((element) => typeof element.type === "function" && element.type.name === "OperationStudio")).toBe(false);
    studio.unmount();
    workbench.unmount();
  });

  it("reports an accepted job when reading its status fails and retries without another submission", async () => {
    const { studio } = softwareResult();
    adapter.refetch.mockResolvedValueOnce({ error: new Error("Disconnected") });
    click(studio.render(), "分析数据");
    await flush();
    expect(elements(studio.render()).find((element) => element.props.role === "alert")?.props.children).toContain("分析已提交");
    expect(child(studio.render(), "CurrentResult").props.submitted).toBe(true);
    click(studio.render(), "分析数据");
    await flush();
    expect(adapter.submitAnalysis).toHaveBeenCalledOnce();
    studio.unmount();
  });

  it("retains the idempotency key after a lost submit response", async () => {
    const { studio } = softwareResult();
    adapter.submitAnalysis.mockRejectedValueOnce(new Error("Response lost"));
    click(studio.render(), "分析数据");
    await flush();
    expect(elements(studio.render()).find((element) => element.props.role === "alert")?.props.children).toContain("提交结果尚未确认");
    click(studio.render(), "分析数据");
    await flush();
    expect(adapter.submitAnalysis).toHaveBeenCalledTimes(2);
    expect(adapter.submitAnalysis.mock.calls[0]![2]).toBe(adapter.submitAnalysis.mock.calls[1]![2]);
    studio.unmount();
  });

  it("does not submit when preflight fails", async () => {
    const { studio } = softwareResult();
    adapter.preflight.mockResolvedValueOnce({ items: [{ can_submit: false, checks: [{ messages: ["缺少授权"] }] }] });
    click(studio.render(), "分析数据");
    await flush();
    expect(adapter.submitAnalysis).not.toHaveBeenCalled();
    expect(elements(studio.render()).find((element) => element.props.role === "alert")?.props.children).toContain("分析未提交");
    studio.unmount();
  });

  it.each([
    ["running", "停止分析", "cancelAnalysis", "cancel_requested", "analysis"],
    ["needs_attention", "重试原任务", "retryAnalysis", "queued", "new-analysis"],
  ] as const)("keeps the action key and follows the server receipt for %s", async (state, label, action, nextState, analysisId) => {
    const task: WorkbenchApi.Analysis = { ...adapter.analysis, project_id: "project", raw_sha256: "digest", state, progress: null, attempt: null };
    const receipt = { ...task, state: nextState, analysis_id: analysisId, revision: 2 };
    adapter.analysesOverride = [task];
    const send = adapter[action];
    send.mockRejectedValueOnce(new Error("Response lost")).mockResolvedValueOnce(receipt);
    const { studio } = softwareResult();
    click(studio.tree, label);
    await flush();
    click(studio.render(), label);
    await flush();
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[0]?.slice(0, 2)).toEqual(["project", task]);
    expect(send.mock.calls[0]?.[2]).toBe(send.mock.calls[1]?.[2]);
    const statusKey = ["ndt", "owner", "project", "analysis-status", analysisId];
    expect(adapter.setQueryData).toHaveBeenCalledWith(statusKey, expect.any(Function));
    const readReceipt = adapter.setQueryData.mock.calls[0]?.[1] as (cached?: WorkbenchApi.Analysis) => WorkbenchApi.Analysis;
    expect(readReceipt()).toEqual(receipt);
    const newer = { ...receipt, revision: 3 };
    expect(readReceipt(newer)).toEqual(newer);
    studio.render();
    expect(adapter.queryKeys).toContainEqual(statusKey);
    studio.unmount();
  });

  it("places current result exports in the command bar", () => {
    const { studio } = softwareResult();
    const toolbar = elements(studio.tree).find((element) => element.props["aria-label"] === "分析命令");
    const exportSlot = elements(toolbar).find((element) => typeof element.props.ref === "function");
    const container = { nodeType: 1 };
    (exportSlot!.props.ref as (value: unknown) => void)(container);
    const current = mountElement(child(studio.render(), "CurrentResult"));
    expect(child(current.tree, "AnalysisExportMenu").props.container).toBe(container);
    studio.unmount();
  });

  it("ignores a retry receipt after leaving the project scope", async () => {
    const task: WorkbenchApi.Analysis = { ...adapter.analysis, project_id: "project", raw_sha256: "digest", state: "failed", progress: null, attempt: null };
    adapter.analysesOverride = [task];
    const pending = deferred<WorkbenchApi.Analysis>();
    adapter.retryAnalysis.mockReturnValueOnce(pending.promise);
    const { studio } = softwareResult();
    click(studio.tree, "重试原任务");
    const signal = adapter.retryAnalysis.mock.calls[0]?.[3] as AbortSignal;
    studio.unmount();
    const writes = studio.driver.writes.length;
    pending.resolve({ ...task, analysis_id: "new-analysis", state: "queued" });
    await flush();
    expect(signal.aborted).toBe(true);
    expect(adapter.setQueryData).not.toHaveBeenCalled();
    expect(adapter.invalidate).not.toHaveBeenCalled();
    expect(studio.driver.writes).toHaveLength(writes);
  });

  it.each([["other-data", 1], ["data", 2]] as const)("keeps the shown task for %s v%s when the previous retry resolves", async (datasetId, version) => {
    const task: WorkbenchApi.Analysis = { ...adapter.analysis, project_id: "project", raw_sha256: "digest", state: "failed", progress: null, attempt: null };
    adapter.analysesOverride = [task];
    const pending = deferred<WorkbenchApi.Analysis>();
    adapter.retryAnalysis.mockReturnValueOnce(pending.promise);
    const { workbench, studio } = softwareResult();
    const initial = child(workbench.tree, "OperationStudio").props;
    const other = { ...initial, dataset: { ...adapter.dataset, dataset_id: datasetId, version } };
    click(studio.render(other), "分析数据");
    await flush();
    click(studio.render(initial), "重试原任务");
    expect(adapter.retryAnalysis).toHaveBeenCalledOnce();
    expect(adapter.retryAnalysis.mock.results[0]?.value).toBe(pending.promise);
    expect(child(studio.render(other), "CurrentResult").props.submitted).toBe(true);
    pending.resolve({ ...task, analysis_id: "previous-retry", state: "queued" });
    await flush();
    expect(adapter.setQueryData).toHaveBeenCalledWith(
      ["ndt", "owner", "project", "analysis-status", "previous-retry"], expect.any(Function),
    );
    adapter.queryKeys.length = 0;
    expect(child(studio.render(other), "CurrentResult").props.submitted).toBe(true);
    expect(adapter.queryKeys).toContainEqual(["ndt", "owner", "project", "analysis-status", "submitted-analysis"]);
    studio.unmount();
    workbench.unmount();
  });

  it.each([404, 409])("refreshes a rejected task action with HTTP %s and preserves the server message", async (status) => {
    const task: WorkbenchApi.Analysis = { ...adapter.analysis, project_id: "project", raw_sha256: "digest", state: "failed", progress: null, attempt: null };
    adapter.analysesOverride = [task];
    adapter.retryAnalysis.mockRejectedValueOnce(new ApiError("请核对后台任务记录", status));
    const { studio } = softwareResult();
    click(studio.tree, "重试原任务");
    await flush();
    const queryKey = ["ndt", "owner", "project", "analysis-status", task.analysis_id];
    expect(adapter.cancel).toHaveBeenCalledWith({ queryKey, exact: true });
    expect(adapter.fetchQuery).toHaveBeenCalledWith({ queryKey, queryFn: expect.any(Function), staleTime: 0, retry: false });
    expect(adapter.invalidate).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "project", "analyses"] });
    expect(elements(studio.render()).find((element) => element.props.role === "alert")?.props.children)
      .toContain("请核对后台任务记录");
    studio.unmount();
  });
});

describe("standards scope mutation completion", () => {
  it.each(["build", "activation"] as const)("ignores late %s success after owner scope is unmounted", async (operation) => {
    const pending = deferred<unknown>();
    const api = operation === "build" ? adapter.build : adapter.activate;
    api.mockReturnValueOnce(pending.promise);
    const panel = standards();
    if (operation === "build") submit(panel);
    else { selectVersion(panel); click(panel.render(), "发布选中版本"); }
    const signal = api.mock.calls[0]!.at(-1) as AbortSignal;
    panel.unmount();
    const writes = panel.driver.writes.length;
    standards("other-owner");
    pending.resolve({ generation: "late", status: "ready", active: "late", revision: 4 });
    await flush();
    expect(panel.driver.writes).toHaveLength(writes);
    expect(adapter.invalidate).not.toHaveBeenCalled();
    expect(signal).toBeInstanceOf(AbortSignal);
    expect(signal.aborted).toBe(true);
    expect(adapter.queryKeys).toContainEqual(["ndt", "owner", "standards:private"]);
    expect(adapter.queryKeys).toContainEqual(["ndt", "other-owner", "standards:private"]);
  });

  it.each(["build", "activation"] as const)("ignores late %s failure and final state changes", async (operation) => {
    const pending = deferred<unknown>();
    const api = operation === "build" ? adapter.build : adapter.activate;
    api.mockReturnValueOnce(pending.promise);
    const panel = standards();
    if (operation === "build") submit(panel);
    else { selectVersion(panel); click(panel.render(), "发布选中版本"); }
    panel.unmount();
    const writes = panel.driver.writes.length;
    pending.reject(new Error("Response lost"));
    await flush();
    expect(panel.driver.writes).toHaveLength(writes);
    expect(adapter.invalidate).not.toHaveBeenCalled();
  });

  it.each(["build", "activation"] as const)("checks scope again after %s cache refresh", async (operation) => {
    const refresh = deferred<void>();
    adapter.invalidate.mockReturnValueOnce(refresh.promise);
    const panel = standards();
    if (operation === "build") submit(panel);
    else { selectVersion(panel); click(panel.render(), "发布选中版本"); }
    await flush();
    expect(adapter.invalidate).toHaveBeenCalledTimes(1);
    panel.unmount();
    const writes = panel.driver.writes.length;
    refresh.resolve();
    await flush();
    expect(panel.driver.writes).toHaveLength(writes);
  });

  it.each(["build", "activation"] as const)("keeps the same %s key after an uncertain failure", async (operation) => {
    const api = operation === "build" ? adapter.build : adapter.activate;
    api.mockRejectedValueOnce(new Error("Response lost"));
    const panel = standards();
    if (operation === "activation") selectVersion(panel);
    const invoke = () => operation === "build" ? submit(panel) : click(panel.render(), "发布选中版本");
    invoke(); await flush(); invoke(); await flush();
    expect(api).toHaveBeenCalledTimes(2);
    const keyIndex = operation === "build" ? 2 : 3;
    expect(api.mock.calls[1]![keyIndex]).toBe(api.mock.calls[0]![keyIndex]);
    expect(adapter.invalidate).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "standards:private"] });
  });

  it("remounts form state for owner and private/public changes", () => {
    const key = (owner: string, scope: "private" | "public") => (mount(StandardsPanel as (props: Record<string, unknown>) => unknown, { owner, scope, canEdit: true }).tree as Element).key;
    expect(key("one", "private")).not.toBe(key("two", "private"));
    expect(key("one", "private")).not.toBe(key("one", "public"));
  });
});

describe("software result mutations", () => {
  it.each(["analysis", "parameters"] as const)("does not start %s from an old operation handler after unmount", async (operation) => {
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    const { studio } = softwareResult();
    if (operation === "parameters") {
      const radio = elements(studio.tree).filter((node) => node.type === "input" && node.props.type === "radio")[1]!;
      (radio.props.onChange as () => void)();
    }
    const tree = studio.render();
    studio.unmount();
    const writes = studio.driver.writes.length;
    if (operation === "analysis") click(tree, "分析数据");
    else (find(tree, "form").props.onSubmit as (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
    await flush();
    expect(fetcher).not.toHaveBeenCalled();
    expect(studio.driver.writes).toHaveLength(writes);
  });

  it.each(["publish", "delete"] as const)("ignores late %s success after leaving the analysis", async (operation) => {
    const pending = deferred<unknown>();
    const api = operation === "publish" ? adapter.publish : adapter.delete;
    api.mockReturnValueOnce(pending.promise);
    const { result } = softwareResult();
    const deleted = vi.fn();
    let target = result;
    if (operation === "delete") {
      target = deletion(result.tree, deleted);
    }
    click(target.render(), operation === "publish" ? "确认并推送至项目" : "删除分析结果");
    const signal = api.mock.calls[0]!.at(-1) as AbortSignal;
    target.unmount();
    const writes = target.driver.writes.length;
    pending.resolve({}); await flush();
    expect(target.driver.writes).toHaveLength(writes);
    expect(adapter.invalidate).not.toHaveBeenCalled();
    expect(deleted).not.toHaveBeenCalled();
    expect(signal).toBeInstanceOf(AbortSignal);
    expect(signal.aborted).toBe(true);
  });

  it.each(["publish", "delete"] as const)("ignores late %s errors after leaving the analysis", async (operation) => {
    const pending = deferred<unknown>();
    (operation === "publish" ? adapter.publish : adapter.delete).mockReturnValueOnce(pending.promise);
    const { result } = softwareResult();
    const target = operation === "publish" ? result : deletion(result.tree, vi.fn());
    click(target.tree, operation === "publish" ? "确认并推送至项目" : "删除分析结果");
    target.unmount();
    const writes = target.driver.writes.length;
    pending.reject(new Error("Response lost")); await flush();
    expect(target.driver.writes).toHaveLength(writes);
    expect(adapter.invalidate).not.toHaveBeenCalled();
  });

  it("does not clear the newly selected result after an old deletion finishes refreshing", async () => {
    const refresh = deferred<void>();
    adapter.invalidate.mockReturnValueOnce(refresh.promise);
    const { result } = softwareResult();
    const deleted = vi.fn();
    const button = deletion(result.tree, deleted);
    click(button.tree, "删除分析结果"); await flush();
    expect(adapter.invalidate).toHaveBeenCalledTimes(1);
    button.unmount();
    const writes = button.driver.writes.length;
    refresh.resolve(); await flush();
    expect(deleted).not.toHaveBeenCalled();
    expect(button.driver.writes).toHaveLength(writes);
  });

  it("retains publication identity after a lost response", async () => {
    adapter.publish.mockRejectedValueOnce(new Error("Response lost"));
    const { result } = softwareResult();
    click(result.tree, "确认并推送至项目"); await flush();
    click(result.render(), "确认并推送至项目"); await flush();
    expect(adapter.publish).toHaveBeenCalledTimes(2);
    expect(adapter.publish.mock.calls[1]![4]).toBe(adapter.publish.mock.calls[0]![4]);
    expect(adapter.invalidate).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "project", "published-results"] });
  });

  it("publishes accepted IAE figures without treating them as vendor metrics", async () => {
    const { studio } = softwareResult();
    const element = child(studio.tree, "CurrentResult");
    const image = { artifact_id: "contour", width: 500, height: 500, sha256: "digest", size_bytes: 12 };
    const result = {
      ...adapter.result,
      state: "succeeded",
      vendor_result: null,
      images: { original: { ...image, mime_type: "image/bmp" }, preview: { ...image, mime_type: "image/png" } },
    };
    const props = {
      ...element.props,
      analysis: { ...adapter.analysis, recipe_id: "iae.impact-echo-contour" },
      result,
    };
    const current = mountElement({ ...element, props });
    expect(child(current.tree, "AnalysisImageResult").props.result).toBe(result);
    click(current.tree, "确认并推送至项目");
    await flush();
    expect(adapter.publish).toHaveBeenCalledWith("project", "project", "analysis", "", expect.any(String), expect.any(AbortSignal));

    const unaccepted = current.render({ ...props, result: { ...result, result_id: null } });
    expect(elements(unaccepted).some((item) => item.type === "button" && item.props.children === "确认并推送至项目")).toBe(false);
  });

  it("remounts operation data for account/project changes and result mutation state for a new analysis", () => {
    const first = softwareResult();
    const next = softwareResult("other", "another");
    expect(child(first.workbench.tree, "OperationStudio").key).not.toBe(child(next.workbench.tree, "OperationStudio").key);
    const oldResult = child(first.studio.tree, "CurrentResult");
    const oldAnalysis = adapter.analysis;
    adapter.analysis = { ...oldAnalysis, analysis_id: "new-analysis" };
    const changed = softwareResult();
    adapter.analysis = oldAnalysis;
    expect(oldResult.key).not.toBe(child(changed.studio.tree, "CurrentResult").key);
  });
});
