import type * as React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SoftwareWorkbench } from "@/features/ndt/software-workbench";
import type * as StandardsApi from "@/features/ndt/standards-api";
import { StandardsPanel } from "@/features/ndt/standards-panel";
import type * as WorkbenchApi from "@/features/ndt/workbench-api";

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
  publish: vi.fn(),
  delete: vi.fn(),
  build: vi.fn(),
  activate: vi.fn(),
  catalog: { active: "old", revision: 3, generations: [{ id: "new", status: "ready", created_at: "2026-10-14" }], versions: [] },
  dataset: { dataset_id: "data", version: 1, filename: "data.bin", source_format: "test", parameters: {}, waveform_format: null },
  analysis: { analysis_id: "analysis", dataset_id: "data", dataset_version: 1, revision: 1, state: "succeeded", attempt: 1 },
  result: { analysis_id: "analysis", result_id: "result", vendor_result: { Fcu: 1 }, warnings: [], provenance: {} },
  software: {
    software_id: "test", package_sha256: "hash", name: "软件", version: "1",
    operations: [{ id: "operation", name: "操作", input_formats: ["test"], parameters: [] }],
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
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: adapter.invalidate, cancelQueries: adapter.cancel, removeQueries: adapter.remove }),
  useQuery: (options: { queryKey: unknown[] }) => {
    adapter.queryKeys.push(options.queryKey);
    const key = options.queryKey;
    const kind = typeof key[2] === "string" && key[2].startsWith("standards:") ? key[2] : key[3] ?? key[2];
    const data = key[0] === "ndt-standards" ? adapter.catalog
      : kind === "projects" ? [{ project_id: "project", name: "项目" }]
      : kind === "software" ? [adapter.software]
        : kind === "analyses" ? [adapter.analysis]
          : kind === "analysis-result" ? adapter.result
            : typeof kind === "string" && kind.startsWith("standards:") ? adapter.catalog : undefined;
    return { data, error: null, isPending: false, refetch: adapter.refetch };
  },
  useInfiniteQuery: () => ({ data: { pages: [[adapter.dataset]] }, isPending: false, error: null }),
}));
vi.mock("@/features/ndt/workbench-api", async (original) => ({
  ...await original<typeof WorkbenchApi>(),
  publishAnalysisResult: adapter.publish,
  deleteAnalysis: adapter.delete,
}));
vi.mock("@/features/ndt/standards-api", async (original) => ({
  ...await original<typeof StandardsApi>(),
  buildStandards: adapter.build,
  activateStandards: adapter.activate,
}));
vi.mock("@/features/ndt/analysis-result", () => ({ AnalysisResultPanel: () => null, RecordResultsTable: () => null, analysisErrorMessage: String }));
vi.mock("@/features/ndt/raw-waveform", () => ({ RawWaveform: () => null }));
vi.mock("@/features/ndt/software-pair-import", () => ({ SoftwarePairImport: () => null }));

function mount(component: (props: Record<string, unknown>) => unknown, props: Record<string, unknown>) {
  const driver: Driver = { slots: [], cursor: 0, pending: [], writes: [], effects: new Set() };
  const render = () => {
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
  adapter.invalidate.mockResolvedValue(undefined);
  adapter.publish.mockResolvedValue({});
  adapter.delete.mockResolvedValue(undefined);
  adapter.build.mockResolvedValue({ generation: "new", status: "ready" });
  adapter.activate.mockResolvedValue({ active: "new", revision: 4 });
  vi.stubGlobal("window", { confirm: () => true });
});
afterEach(() => vi.unstubAllGlobals());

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
