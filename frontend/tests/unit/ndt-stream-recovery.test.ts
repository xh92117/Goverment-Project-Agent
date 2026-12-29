import { createHash } from "node:crypto";

import type { DependencyList, ReactElement, ReactNode } from "react";
import type * as ReactModule from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ChatMessage, RunRecord, StreamAction, streamRun } from "@/features/chat/api";
import type * as ChatModule from "@/features/chat/api";
import type { ExecutionTrace } from "@/features/chat/execution-trace";
import type { Reference } from "@/features/knowledge/library-api";
import { NdtConversation } from "@/features/ndt/conversation";
import { ConversationTemplatePicker } from "@/features/ndt/conversation-template-picker";
import type * as ClientModule from "@/shared/api/client";

const mocks = vi.hoisted(() => ({
  useState: vi.fn(), useRef: vi.fn(), useEffect: vi.fn(),
  apiJson: vi.fn(), streamRun: vi.fn(), clear: vi.fn(), invalidate: vi.fn(),
  searchParams: vi.fn(), owner: "owner",
  MessageList: () => null, ApprovalDialog: () => null,
}));
vi.mock("react", async (original) => ({ ...await original<typeof ReactModule>(),
  useState: mocks.useState, useRef: mocks.useRef, useEffect: mocks.useEffect,
  useId: () => "conversation-template-picker",
}));
vi.mock("@tanstack/react-query", () => {
  const client = { invalidateQueries: mocks.invalidate };
  return {
    useIsMutating: () => 0,
    useQuery: () => ({ data: undefined, isPending: false }),
    useQueryClient: () => client,
  };
});
vi.mock("next/navigation", () => ({ useSearchParams: () => mocks.searchParams() ?? new URLSearchParams() }));
vi.mock("next/link", () => ({ default: () => null }));
vi.mock("@/features/ndt/agentic-shell", () => ({
  useNdtWorkspace: () => ({ user: { id: mocks.owner }, href: () => "/workspace/ndt", newChat: vi.fn() }),
}));
vi.mock("@/features/ndt/conversation-attachments", () => ({
  useConversationUploads: () => ({ uploads: [], clear: mocks.clear, remember: vi.fn(), uploading: false }),
}));
vi.mock("@/features/chat/message-view", () => ({ MessageList: mocks.MessageList }));
vi.mock("@/features/ndt/approval-dialog", () => ({ ApprovalDialog: mocks.ApprovalDialog }));
vi.mock("@/features/ndt/context-progress", () => ({ ContextProgress: () => null }));
vi.mock("@/features/ndt/document-draft-dialog", () => ({ DocumentDraftDialog: () => null }));
vi.mock("@/features/ndt/workbench", () => ({ modes: { analysis: "检测分析", general: "独立对话", plan: "检测方案", report: "检测报告" } }));
vi.mock("@/features/settings/api", () => ({ loadModels: vi.fn() }));
vi.mock("@/features/chat/api", async (original) => ({
  ...await original<typeof ChatModule>(), streamRun: mocks.streamRun,
}));
vi.mock("@/shared/api/client", async (original) => ({
  ...await original<typeof ClientModule>(), apiJson: mocks.apiJson,
}));

type Effect = { deps: DependencyList | undefined; cleanup?: () => void };
/** Executes the actual component's hooks and callbacks; no browser layout is simulated. */
class ConversationDriver {
  slots: unknown[] = [];
  index = 0;
  dirty = true;
  pending: Array<() => void> = [];
  tree: ReactNode;
  props: Omit<Parameters<typeof NdtConversation>[0], "renderSidePanel"> = { project: "project", mode: "analysis", initialThread: "thread" };

  constructor() {
    mocks.useState.mockImplementation((initial: unknown) => {
      const index = this.index++;
      if (!(index in this.slots)) this.slots[index] = initial;
      return [this.slots[index], (next: unknown) => {
        const value = typeof next === "function" ? next(this.slots[index]) : next;
        if (!Object.is(value, this.slots[index])) { this.slots[index] = value; this.dirty = true; }
      }];
    });
    mocks.useRef.mockImplementation((initial: unknown) => {
      const index = this.index++;
      if (!(index in this.slots)) this.slots[index] = { current: initial };
      return this.slots[index];
    });
    mocks.useEffect.mockImplementation((callback: () => (() => void) | undefined, deps?: DependencyList) => {
      const index = this.index++;
      const previous = this.slots[index] as Effect | undefined;
      if (deps && previous?.deps?.length === deps.length &&
        deps.every((value, i) => Object.is(value, previous.deps![i]))) return;
      const effect: Effect = { deps };
      this.slots[index] = effect;
      this.pending.push(() => { previous?.cleanup?.(); effect.cleanup = callback(); });
    });
  }
  render() {
    let renders = 0;
    while (this.dirty) {
      if (++renders > 20) throw new Error("Component did not settle");
      this.renderOnce();
    }
  }
  renderOnce() {
    this.dirty = false; this.index = 0;
    this.tree = NdtConversation({ ...this.props, renderSidePanel: (contextProgress) => contextProgress });
    this.pending.splice(0).forEach((effect) => effect());
  }
  find(match: (element: ReactElement<Record<string, unknown>>) => boolean) {
    let found: ReactElement<Record<string, unknown>> | undefined;
    function visit(node: ReactNode) {
      if (Array.isArray(node)) { node.forEach(visit); return; }
      if (!node || typeof node !== "object" || !("props" in node)) return;
      const element = node as ReactElement<Record<string, unknown>>;
      if (match(element)) found = element;
      visit(element.props.children as ReactNode);
    }
    visit(this.tree);
    if (!found) throw new Error("Expected component element was not rendered");
    return found.props;
  }
  get messages() {
    return this.find((element) => element.type === mocks.MessageList).messages as Array<{ content: string; actions?: StreamAction[]; execution?: ExecutionTrace }>;
  }
  get outputBytes() {
    return this.find((element) => "outputBytes" in element.props).outputBytes;
  }
  dispose() {
    for (const slot of this.slots) (slot as Effect | undefined)?.cleanup?.();
    this.pending = [];
  }
}

type StreamOptions = Parameters<typeof streamRun>[0];
type Connection = { options: StreamOptions; close: () => void; fail: (error: Error) => void };
let driver: ConversationDriver;
let connections: Connection[];
let runs: RunRecord[];
let journal: ChatMessage[];
let failPoll = false;
const pendingApproval = { approval_id: "approval", revision: 1, state: "pending" };
async function settle() {
  for (let i = 0; i < 12; i++) { await Promise.resolve(); driver.render(); }
}
async function advance(ms: number) {
  await vi.advanceTimersByTimeAsync(ms);
  await settle();
}
const active = (id = "run", status = "running"): RunRecord => ({ run_id: id, thread_id: "thread", status });
const currentConnection = () => connections.at(-1)!;
const progress = (connection: Connection, seq: number, text = "") => {
  if (text) connection.options.onText(text);
  connection.options.onEventId?.(`1000-${seq}`);
};

beforeEach(async () => {
  vi.clearAllMocks();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  vi.setSystemTime(0);
  vi.stubGlobal("requestAnimationFrame", () => 1);
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  const runPreferences = new Map<string, string>();
  vi.stubGlobal("window", Object.assign(new EventTarget(), {
    location: { href: "http://localhost/workspace/ndt?thread=thread" },
    history: { replaceState: vi.fn(), pushState: vi.fn() },
    localStorage: { getItem: (key: string) => runPreferences.get(key) ?? null,
      setItem: (key: string, value: string) => runPreferences.set(key, value) },
  }));
  connections = []; runs = [active()]; journal = []; failPoll = false;
  mocks.owner = "owner";
  mocks.searchParams.mockReturnValue(new URLSearchParams());
  mocks.apiJson.mockImplementation(async (path: string) => {
    if (path.endsWith("/runs")) {
      if (failPoll) throw new Error("status unavailable");
      return [...runs];
    }
    if (path.includes("/messages?")) {
      const after = new URL(path, "http://localhost").searchParams.get("after_seq");
      return journal.filter((item) => after === null || (item.seq ?? 0) > Number(after));
    }
    if (path.endsWith("/approvals")) return { run_id: "run", approvals: [pendingApproval] };
    return { thread_id: "thread", metadata: { project_id: "project", source: "ndt-workbench", ndt_mode: "analysis" } };
  });
  mocks.streamRun.mockImplementation((options: StreamOptions) => new Promise<void>((close, fail) => {
    connections.push({ options, close, fail });
  }));
  driver = new ConversationDriver();
  driver.render();
  await settle();
});
afterEach(async () => {
  driver.dispose();
  connections.forEach((connection) => connection.close());
  await Promise.resolve(); await Promise.resolve();
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers();
});

describe("NDT original-run stream recovery", () => {
  it.each(["success", "error", "timeout", "interrupted"])(
    "preserves live text through unrelated history and a 15-second final-save delay after %s",
    async (status) => {
      const first = currentConnection();
      progress(first, 0, "已经显示的正文");
      await advance(100);
      const answer = "完整最终答复及来源";
      const hash = createHash("sha256").update(answer).digest("hex");
      runs = [{ ...active("run", status), ndt_delivery: { protocol_version: 1, revision: 1, state: "pending" } }];
      journal = [{ id: "unrelated", run_id: "other-run", seq: 1, type: "ai", content: "另一运行的消息" }];
      let finalMessage: ChatMessage | null = null;
      const normal = mocks.apiJson.getMockImplementation()!;
      mocks.apiJson.mockImplementation((path, ...args) => String(path).endsWith("/delivery")
        ? Promise.resolve({ run_id: "run", ndt_delivery: runs[0]!.ndt_delivery, message: finalMessage }) : normal(path, ...args));
      await advance(15000);
      expect(driver.messages.at(-1)?.content).toBe("已经显示的正文");
      expect(first.options.signal?.aborted).toBe(true);
      expect(vi.getTimerCount()).toBeGreaterThan(0);
      runs[0] = { ...runs[0]!, ndt_delivery: { protocol_version: 1, revision: 1, state: "persisted",
        final_message_id: "final", final_message_seq: 9, content_hash: hash } };
      finalMessage = { run_id: "run", seq: 9, content: { id: "final", type: "ai", content: answer } };
      await advance(15000);
      expect(driver.messages.at(-1)?.content).toBe(answer);
      expect(connections).toHaveLength(1);
      expect(vi.getTimerCount()).toBe(0);
    },
  );

  it("keeps a legacy terminal run with no saved answer explicit and recoverable past three polls", async () => {
    runs = [active("run", "error")];
    await advance(120000);
    expect(driver.find((element) => element.props.role === "status"
      && String(element.props.children).includes("尚未确认保存"))).toBeDefined();
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    expect(connections).toHaveLength(1);
  });

  it("offers an explicit final-answer retry for the authorized run and follows its cursor", async () => {
    const original = mocks.apiJson.getMockImplementation()!;
    mocks.apiJson.mockImplementation((path: string, init?: RequestInit) => {
      if (path.endsWith("/resume-delivery")) {
        runs = [active()];
        return Promise.resolve({ status: "running", cursor: "original-cursor" });
      }
      return original(path, init);
    });
    journal = [{ run_id: "run", type: "human", content: "保留原问题", seq: 1 }];
    runs = [{ ...active("run", "error"), can_resume_delivery: false }];
    await advance(3000);
    expect(() => driver.find((element) => element.props.children === "重试生成最终答复")).toThrow("Expected component element");
    runs[0] = { ...runs[0]!, can_resume_delivery: true };
    await advance(3000);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
    const button = driver.find((element) => element.type === "button" && element.props.children === "重试生成最终答复");
    (button.onClick as () => void)();
    await settle();
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST").map(([path]) => path))
      .toEqual(["/api/threads/thread/runs/run/resume-delivery"]);
    expect(currentConnection().options.resume).toEqual({ runId: "run", cursor: "original-cursor" });
    expect(driver.messages.map((message) => message.content).filter((text) => text === "保留原问题")).toHaveLength(1);
  });

  it("does not offer final-answer recovery for a terminal run without server eligibility", async () => {
    runs = [{ ...active("run", "error"), can_resume_delivery: false }];
    await advance(3000);
    expect(() => driver.find((element) => element.props.children === "重试生成最终答复")).toThrow("Expected component element");
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it("waits past stale error status and collects a newer same-status delivery without stream EOF", async () => {
    runs = [{ ...active("run", "error"), can_resume_delivery: true,
      ndt_delivery: { protocol_version: 1, revision: 1, state: "unknown" } }];
    let message: ChatMessage | null = null;
    const normal = mocks.apiJson.getMockImplementation()!;
    mocks.apiJson.mockImplementation((path, ...args) => String(path).endsWith("/delivery")
      ? Promise.resolve({ run_id: "run", ndt_delivery: runs[0]!.ndt_delivery, message })
      : String(path).endsWith("/resume-delivery") ? Promise.resolve({ status: "running", cursor: "retry" }) : normal(path, ...args));
    await advance(3000);
    const button = driver.find((element) => element.type === "button" && element.props.children === "重试生成最终答复");
    (button.onClick as () => void)(); await settle();
    const resumed = currentConnection();
    await advance(3000);
    expect(resumed.options.signal?.aborted).toBe(false);
    const answer = "本次仍有未完成事项，已保存当前说明。";
    runs[0] = { ...runs[0]!, can_resume_delivery: false, ndt_delivery: { protocol_version: 1, revision: 2, state: "persisted",
      final_message_id: "revision-2", final_message_seq: 8, content_hash: createHash("sha256").update(answer).digest("hex") } };
    message = { run_id: "run", seq: 8, content: { type: "ai", id: "revision-2", content: answer } };
    await advance(3000);
    expect(resumed.options.signal?.aborted).toBe(true);
    expect(driver.messages.at(-1)?.content).toBe(answer);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(1);
  });

  it("does not expose or prefill project report preview in standalone report mode", async () => {
    mocks.searchParams.mockReturnValue(new URLSearchParams({ project: "", document_preview: "true", source_draft: "old-project-draft" }));
    driver.props = { project: "", mode: "report", initialThread: "" };
    driver.dirty = true; driver.render(); await settle();
    expect(() => driver.find((element) => element.props["aria-label"] === "仅生成报告正文")).toThrow("Expected component element");
    expect(() => driver.find((element) => element.type === "button" && element.props["data-selected"] !== undefined)).toThrow("Expected component element");
    expect(driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").value).toBe("");
  });
  it("prefills an explicit same-project document preview without sending and clears the source on a scope change", async () => {
    mocks.searchParams.mockReturnValue(new URLSearchParams({ project: "project", document_preview: "true", source_draft: "selected-draft" }));
    const count = connections.length;
    driver.props = { project: "project", mode: "report", initialThread: "" };
    driver.dirty = true; driver.render(); await settle();
    expect(driver.find((element) => element.props["aria-label"] === "仅生成报告正文").checked).toBe(true);
    expect(driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").value).toContain('成果引用："selected-draft"');
    expect(connections).toHaveLength(count);
    expect(mocks.apiJson.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    driver.props = { project: "another-project", mode: "report", initialThread: "" };
    driver.dirty = true; driver.render(); await settle();
    expect(driver.find((element) => element.props["aria-label"] === "仅生成报告正文").checked).toBe(false);
    expect(driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").value).toBe("");
  });
  it("prefills the scoped analysis reference without selecting a mode or sending", async () => {
    mocks.searchParams.mockReturnValue(new URLSearchParams({ project: "project", inspect_analysis: "iae-task_1" }));
    const count = connections.length;
    driver.props = { project: "project", mode: "analysis", initialThread: "" };
    driver.dirty = true; driver.render(); await settle();
    expect(driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").value).toContain("iae-task_1");
    expect(() => driver.find((element) => element.props["aria-label"] === "切换工作模式")).toThrow("Expected component element");
    expect(connections).toHaveLength(count);
  });

  it("sends explicit report preview from the same analysis thread without changing its binding", async () => {
    runs = [active("run", "success")];
    await advance(3000); currentConnection().close(); await settle();
    const toggle = driver.find((element) => element.props["aria-label"] === "仅生成报告正文");
    expect(toggle.checked).toBe(false);
    expect(driver.find((element) => element.props["aria-label"] === "联网搜索")["aria-pressed"]).toBe(true);
    (toggle.onChange as (event: { target: { checked: boolean } }) => void)({ target: { checked: true } });
    await settle();
    const globe = driver.find((element) => element.props["aria-label"] === "联网搜索");
    expect(globe["aria-pressed"]).toBe(false);
    expect(globe.disabled).toBe(true);
    expect(driver.find((element) => "outputBytes" in element.props).webSearchEnabled).toBe(false);
    (driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void)({ target: { value: "仅预览报告" } });
    await settle();
    (driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
    await settle();
    expect(currentConnection().options.threadId).toBe("thread");
    expect(currentConnection().options.context).toMatchObject({
      ndt_mode: "analysis", ndt_document_preview: true, ndt_web_search_enabled: false,
    });
    expect(connections.filter((connection) => connection.options.resume).every((connection) => connection.options.context === undefined)).toBe(true);
  });
  it("restores the original preview intent from the run of an analysis thread", async () => {
    runs = [{ ...active(), metadata: { ndt_document_preview: true, ndt_web_search_enabled: true } }];
    await advance(3000);
    const toggle = driver.find((element) => element.props["aria-label"] === "仅生成报告正文");
    expect(toggle.checked).toBe(true);
    expect(toggle.disabled).toBe(true);
    expect(driver.find((element) => element.props["aria-label"] === "联网搜索")["aria-pressed"]).toBe(false);
    expect(currentConnection().options.resume).toEqual({ runId: "run" });
  });
  it("displays the original run's disabled switches and defaults both on for a new conversation", async () => {
    runs = [{ ...active(), metadata: { ndt_web_search_enabled: false, ndt_auto_approve_tools: false } }];
    await advance(3000);
    const toggle = driver.find((element) => element.props["aria-label"] === "联网搜索");
    expect(toggle["aria-pressed"]).toBe(false);
    expect(toggle.disabled).toBe(true);
    const approval = driver.find((element) => element.props["aria-label"] === "自动分配工具额度");
    expect(approval.checked).toBe(false);
    expect(approval.disabled).toBe(true);
    driver.props = { project: "", mode: "general", initialThread: "" };
    driver.dirty = true; driver.render(); await settle();
    expect(driver.find((element) => element.props["aria-label"] === "联网搜索")["aria-pressed"]).toBe(true);
    expect(driver.find((element) => element.props["aria-label"] === "自动分配工具额度").checked).toBe(true);
    (driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void)({ target: { value: "查询公开资料" } });
    await settle();
    (driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
    await settle();
    expect(currentConnection().options.context).toMatchObject({ ndt_web_search_enabled: true, ndt_auto_approve_tools: true });
  });
  it("preserves both explicit opt-outs after reloading the conversation and only sends them with new runs", async () => {
    runs = [active("run", "success")];
    await advance(3000); currentConnection().close(); await settle();
    const toggle = driver.find((element) => element.props["aria-label"] === "联网搜索");
    expect(toggle["aria-pressed"]).toBe(true);
    const approval = driver.find((element) => element.props["aria-label"] === "自动分配工具额度");
    expect(approval.checked).toBe(true);
    (toggle.onClick as () => void)(); await settle();
    (driver.find((element) => element.props["aria-label"] === "自动分配工具额度").onChange as
      (event: { target: { checked: boolean } }) => void)({ target: { checked: false } });
    await settle();
    driver.dispose();
    driver = new ConversationDriver();
    driver.render(); await settle();
    expect(driver.find((element) => element.props["aria-label"] === "联网搜索")["aria-pressed"]).toBe(false);
    expect(driver.find((element) => element.props["aria-label"] === "自动分配工具额度").checked).toBe(false);
    (driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void)({ target: { value: "查询公开资料" } });
    await settle();
    (driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
    await settle();
    expect(currentConnection().options.context?.ndt_web_search_enabled).toBe(false);
    expect(currentConnection().options.context?.ndt_auto_approve_tools).toBe(false);
    expect(currentConnection().options.context?.ndt_document_preview).toBe(false);
    expect(connections.filter((connection) => connection.options.resume).every((connection) => connection.options.context === undefined)).toBe(true);
  });
  it("sends both selected template references for the current project turn", async () => {
    runs = [active("run", "success")];
    await advance(3000); currentConnection().close(); await settle();
    const toggle = () => driver.find((element) => element.type === "button" && element.props["data-selected"] !== undefined);
    (toggle().onClick as () => void)();
    await settle();
    const picker = () => driver.find((element) => element.type === ConversationTemplatePicker);
    const plan: Reference = {
      schema_version: "ndt-library-v2", scope: "private", owner: "owner", generation: "plan-generation",
      document_id: "plan-template", revision: "plan-revision", anchor: "section",
      source_sha256: "file-digest", content_sha256: "section-digest",
    };
    const report: Reference = { ...plan, document_id: "report-template" };
    const select = picker().onSelect as (kind: "plan" | "report", reference: Reference) => void;
    select("plan", plan);
    select("report", report);
    (driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void)({ target: { value: "编制检测方案和报告" } });
    await settle();

    (driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void)({ preventDefault: vi.fn() });
    await settle();
    expect(currentConnection().options.context?.ndt_template_refs).toEqual({ plan, report });
    expect(toggle()["data-selected"]).toBe(true);
    currentConnection().options.onRunId?.("new-run");
    await settle();
    expect(toggle()["data-selected"]).toBe(false);
  });
  it("displays execution before EOF and replaces missing history from a reconnect snapshot", async () => {
    const snapshot = (revision: number, text: string): ExecutionTrace => ({
      type: "execution_trace", version: 1, run_id: "run", revision, reset: true,
      entries: [{ id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 0,
        title: "回答", status: "running", started_at: 1, text }],
    });
    const first = currentConnection();
    first.options.onExecution?.(snapshot(10, "中断前的内容")); await settle();
    expect(driver.messages.at(-1)?.execution?.revision).toBe(10);
    first.fail(new Error("connection lost")); await settle(); await advance(3000);
    currentConnection().options.onExecution?.(snapshot(40, "中断前的内容与断线期间的内容")); await settle();
    currentConnection().options.onExecution?.(snapshot(11, "过期回放")); await settle();
    expect(driver.messages.at(-1)?.content).toBe("中断前的内容与断线期间的内容");
    driver.props = { project: "other", mode: "analysis", initialThread: "other-thread" }; driver.dirty = true; driver.render();
    first.options.onExecution?.(snapshot(99, "上一范围迟到数据")); await settle();
    expect(driver.messages.some((message) => message.execution?.revision === 99)).toBe(false);
    expect(mocks.apiJson.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });
  it("flushes clean EOF and rejoins the same GET run without duplicating replayed text", async () => {
    const first = currentConnection();
    progress(first, 0, "检测检测 \n");
    first.close(); await settle();
    expect(driver.messages.at(-1)?.content).toBe("检测检测 \n");
    expect(driver.outputBytes).toBe(new TextEncoder().encode("检测检测 \n").length);
    await advance(2999); expect(connections).toHaveLength(1);
    await advance(1); expect(connections).toHaveLength(2);
    expect(driver.messages.at(-1)?.content).toBe("检测检测 \n");
    expect(driver.outputBytes).toBe(new TextEncoder().encode("检测检测 \n").length);
    progress(currentConnection(), 0, "检测检测 \n");
    progress(currentConnection(), 1, "尾块");
    await advance(100);
    expect(driver.messages.at(-1)?.content).toBe("检测检测 \n尾块");
    expect(driver.outputBytes).toBe(new TextEncoder().encode("检测检测 \n尾块").length);
    for (const connection of connections) {
      expect(connection.options.resume).toEqual({ runId: "run" });
      expect(connection.options.content).toBe("");
      expect(connection.options.agentId).toBe("ndt");
    }
    expect(mocks.apiJson.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });
  it("preserves the displayed answer across further empty EOF connections", async () => {
    progress(currentConnection(), 0, "尚未持久化的正文");
    currentConnection().close(); await settle(); await advance(3000);
    expect(driver.messages.at(-1)?.content).toBe("尚未持久化的正文");
    currentConnection().close(); await settle(); await advance(6000);
    expect(connections).toHaveLength(3);
    expect(driver.messages.at(-1)?.content).toBe("尚未持久化的正文");
  });
  it("backs off clean empty closures to 30 seconds while continuing status polls", async () => {
    for (const delay of [3000, 6000, 12000, 24000, 30000, 30000]) {
      const count = connections.length;
      currentConnection().close(); await settle();
      await advance(delay - 1); expect(connections).toHaveLength(count);
      await advance(1); expect(connections).toHaveLength(count + 1);
    }
    expect(mocks.apiJson.mock.calls.filter(([path]) => path.endsWith("/runs")).length).toBeGreaterThan(7);
  });
  it("resets stream backoff only for a new sequence, excluding replay, heartbeat and invalid IDs", async () => {
    progress(currentConnection(), 4, "正文");
    currentConnection().close(); await settle(); await advance(3000);
    progress(currentConnection(), 4, "正文");
    currentConnection().options.onEventId?.("");
    currentConnection().options.onEventId?.("invalid");
    currentConnection().options.onEventId?.("1000-9007199254740992");
    currentConnection().close(); await settle();
    await advance(5999); expect(connections).toHaveLength(2);
    await advance(1); expect(connections).toHaveLength(3);
    progress(currentConnection(), 4, "正文");
    progress(currentConnection(), 5, "尾块");
    currentConnection().close(); await settle();
    await advance(2999); expect(connections).toHaveLength(3);
    await advance(1); expect(connections).toHaveLength(4);
  });
  it("flushes a failed connection and retries reads with the original run identity", async () => {
    currentConnection().options.onText("网络中断前的尾块");
    currentConnection().fail(new Error("stream disconnected")); await settle();
    expect(driver.messages.at(-1)?.content).toBe("网络中断前的尾块");
    await advance(3000);
    expect(connections).toHaveLength(2);
    expect(currentConnection().options.resume?.runId).toBe("run");
  });
  it("backs off failed status reads independently and resets after a successful poll", async () => {
    const countPolls = () => mocks.apiJson.mock.calls.filter(([path]) => path.endsWith("/runs")).length;
    failPoll = true;
    await advance(3000);
    for (const delay of [3000, 6000, 12000, 24000, 30000]) {
      const count = countPolls();
      await advance(delay - 1); expect(countPolls()).toBe(count);
      await advance(1); expect(countPolls()).toBe(count + 1);
    }
    expect(connections).toHaveLength(1);
    failPoll = false;
    await advance(30000);
    const count = countPolls();
    await advance(2999); expect(countPolls()).toBe(count);
    await advance(1); expect(countPolls()).toBe(count + 1);
  });
  it("holds approval pause and immediately joins the same run when it resumes", async () => {
    const first = currentConnection();
    runs = [active("run", "waiting_approval")];
    await advance(3000);
    expect(first.options.signal?.aborted).toBe(true);
    first.close(); await settle(); await advance(9000);
    expect(connections).toHaveLength(1);
    expect(driver.find((element) => element.type === mocks.ApprovalDialog).approval).toEqual(pendingApproval);
    runs = [active("run")]; await advance(3000);
    expect(connections).toHaveLength(2);
    expect(currentConnection().options.resume).toEqual({ runId: "run" });
  });
  it("keeps the approval decision cursor and falls back to the original run after EOF", async () => {
    runs = [active("run", "waiting_approval")]; await advance(3000);
    const original = mocks.apiJson.getMockImplementation()!;
    let decided = false;
    mocks.apiJson.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/decision")) { decided = true; return { status: "running", cursor: "1000-6" }; }
      if (decided && path.endsWith("/approvals")) return { run_id: "run", approvals: [] };
      return original(path, init);
    });
    const onDecision = driver.find((element) => element.type === mocks.ApprovalDialog).onDecision as
      (option: string, instruction: string, key: string) => Promise<void>;
    await onDecision("continue", "", "decision-key"); await settle();
    expect(currentConnection().options.resume).toEqual({ runId: "run", cursor: "1000-6" });
    runs = [active("run")]; currentConnection().close(); await settle();
    expect(mocks.invalidate).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "project", "deliverables"] });
    expect(currentConnection().options.resume).toEqual({ runId: "run" });
    expect(connections.every((connection) => connection.options.resume?.runId === "run")).toBe(true);
    expect(mocks.apiJson.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  });
  it("applies the selected parallel decision and leaves the other request pending", async () => {
    const second = { ...pendingApproval, approval_id: "approval-b", revision: 3 };
    const paused: ExecutionTrace = { type: "execution_trace", version: 1, run_id: "run", revision: 10, reset: true, entries: [] };
    paused.entries = ["approval", "approval-b"].map((id, order) => ({
      id: `approval:${id}`, order, kind: "tool", actor_id: id, actor_label: "执行审批",
      title: "审批：保存草稿", status: "waiting", started_at: 1,
    }));
    journal = [{ seq: 1, run_id: "run", event_type: "execution.trace", content: paused }];
    const original = mocks.apiJson.getMockImplementation()!;
    let decided = false;
    mocks.apiJson.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.endsWith("/decision")) { decided = true; return { status: "waiting_approval" }; }
      if (path.endsWith("/approvals")) return { run_id: "run", approvals: [
        pendingApproval, { ...second, state: decided ? "decided" : "pending", decision: decided ? { option_id: "once" } : null },
      ] };
      return original(path, init);
    });
    runs = [active("run", "waiting_approval")]; await advance(3000);
    expect(driver.messages.flatMap((message) => message.execution?.entries ?? [])
      .find((entry) => entry.id === "approval:approval")?.status).toBe("waiting");
    const onDecision = driver.find((element) => element.type === mocks.ApprovalDialog).onDecision as
      (option: string, instruction: string, key: string, selected: typeof pendingApproval) => Promise<void>;
    await expect(onDecision("once", "", "old", { ...second, revision: 2 })).rejects.toThrow("已更新");
    await onDecision("once", "", "second-only", second); await settle();
    const decision = mocks.apiJson.mock.calls.find(([path]) => path.endsWith("/decision"));
    expect(decision?.[0]).toContain("/approvals/approval-b/decision");
    expect(JSON.parse(decision?.[1].body)).toMatchObject({ revision: 3, idempotency_key: "second-only" });
    const entries = driver.messages.flatMap((message) => message.execution?.entries ?? []);
    expect(entries.find((entry) => entry.id === "approval:approval-b")?.status).toBe("completed");
    expect(entries.find((entry) => entry.id === "approval:approval-b")?.detail).toBe("已授权本次操作");
    expect(entries.find((entry) => entry.id === "approval:approval")?.status).toBe("waiting");
    expect(driver.find((element) => element.type === mocks.ApprovalDialog).approval).toEqual(pendingApproval);
    expect(connections).toHaveLength(1);
    expect(paused.entries.every((entry) => entry.status === "waiting")).toBe(true);
  });
  it("recovers initial-send EOF through a GET without repeating the send", async () => {
    runs = [active("run", "success")];
    journal = [{ id: "old", seq: 1, type: "ai", content: "上一回答", run_id: "run" }];
    await advance(3000); currentConnection().close(); await settle();
    const onChange = driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void;
    onChange({ target: { value: "新问题" } }); await settle();
    const onSubmit = driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void;
    onSubmit({ preventDefault: vi.fn() }); await settle();
    const initial = currentConnection();
    expect(initial.options.resume).toBeUndefined();
    expect(initial.options.content).toBe("新问题");
    initial.options.onRunId?.("new-run");
    initial.options.onText?.("初次流已显示的答复");
    await advance(100);
    runs = [active("new-run")]; initial.close(); await settle();
    expect(currentConnection().options.resume).toEqual({ runId: "new-run" });
    expect(driver.messages.at(-1)?.content).toBe("初次流已显示的答复");
    expect(connections.filter((connection) => !connection.options.resume)).toHaveLength(1);
  });
  it("recovers the initial POST when its stream never sends a final frame or EOF", async () => {
    runs = [active("run", "success")];
    journal = [{ id: "old", seq: 1, type: "ai", content: "上一回答", run_id: "run" }];
    await advance(3000); currentConnection().close(); await settle();
    const onChange = driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void;
    onChange({ target: { value: "新问题" } }); await settle();
    const onSubmit = driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void;
    onSubmit({ preventDefault: vi.fn() }); await settle();
    const initial = currentConnection();
    initial.options.onRunId?.("new-run");
    initial.options.onText?.("已显示片段");
    await advance(100);
    runs = [active("new-run", "success")];
    journal.push({ id: "final", seq: 2, type: "ai", content: "完整落盘答复", run_id: "new-run" });
    await advance(3000);
    expect(initial.options.signal?.aborted).toBe(true);
    expect(driver.messages.at(-1)?.content).toBe("完整落盘答复");
    initial.options.onText?.("迟到旧尾块"); initial.close(); await settle();
    expect(driver.messages.at(-1)?.content).toBe("完整落盘答复");
    expect(connections.filter((connection) => !connection.options.resume)).toHaveLength(1);
  });

  it("recovers the real approval when the initial POST loses its approval event and EOF", async () => {
    runs = [active("run", "success")];
    journal = [{ id: "old", seq: 1, type: "ai", content: "上一回答", run_id: "run" }];
    await advance(3000); currentConnection().close(); await settle();
    const onChange = driver.find((element) => element.props["aria-label"] === "发送给 NDT 助手").onChange as
      (event: { target: { value: string } }) => void;
    onChange({ target: { value: "处理当前任务" } }); await settle();
    const onSubmit = driver.find((element) => element.type === "form" && !!element.props.className).onSubmit as
      (event: { preventDefault: () => void }) => void;
    onSubmit({ preventDefault: vi.fn() }); await settle();
    const initial = currentConnection();
    initial.options.onRunId?.("new-run");
    initial.options.onText?.("已有执行进展");
    const actualApproval = { ...pendingApproval, approval_id: "saved-approval", revision: 3 };
    const normal = mocks.apiJson.getMockImplementation()!;
    mocks.apiJson.mockImplementation((path, ...args) => String(path).endsWith("/new-run/approvals")
      ? Promise.resolve({ run_id: "new-run", approvals: [actualApproval] }) : normal(path, ...args));
    runs = [active("new-run", "waiting_approval")];
    await advance(9000);
    expect(initial.options.signal?.aborted).toBe(true);
    expect(driver.find((element) => element.type === mocks.ApprovalDialog).approval).toEqual(actualApproval);
    expect(driver.messages.at(-1)?.content).toBe("已有执行进展");
    expect(mocks.apiJson.mock.calls.some(([path]) => String(path).endsWith("/new-run/approvals"))).toBe(true);
    expect(connections.filter((connection) => !connection.options.resume)).toHaveLength(1);
    expect(connections).toHaveLength(2);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it.each(["account", "project", "thread"])("ignores a late final-delivery response after changing %s", async (scope) => {
    let resolveDelivery!: (value: unknown) => void;
    let deliverySignal: AbortSignal | undefined;
    const normal = mocks.apiJson.getMockImplementation()!;
    mocks.apiJson.mockImplementation((path: string, init?: RequestInit) => {
      if (path.endsWith("/delivery")) {
        deliverySignal = init?.signal ?? undefined;
        return new Promise((resolve) => { resolveDelivery = resolve; });
      }
      if (path === `/api/threads/${driver.props.initialThread}`) return Promise.resolve({ thread_id: driver.props.initialThread,
        metadata: { project_id: driver.props.project, source: "ndt-workbench", ndt_mode: driver.props.mode } });
      return normal(path, init);
    });
    runs = [{ ...active("run", "success"), ndt_delivery: { protocol_version: 1, revision: 1, state: "pending" } }];
    await advance(3000);
    const oldSignal = deliverySignal;
    runs = [];
    if (scope === "account") mocks.owner = "new-owner";
    else driver.props = { ...driver.props, ...(scope === "project" ? { project: "new-project" } : { initialThread: "new-thread" }) };
    driver.renderOnce(); await settle();
    expect(oldSignal?.aborted).toBe(true);
    const before = driver.messages;
    const invalidations = mocks.invalidate.mock.calls.length;
    resolveDelivery({ run_id: "run", ndt_delivery: { protocol_version: 1, revision: 1, state: "persisted" },
      message: { run_id: "run", type: "ai", content: "旧范围迟到答复" } });
    await settle(); await advance(60000);
    expect(driver.messages).toBe(before);
    expect(mocks.invalidate.mock.calls.length).toBe(invalidations);
  });
  it("stops reconnecting after terminal status and reconciles the persisted final answer", async () => {
    const first = currentConnection();
    progress(first, 0, "尾块");
    runs = [active("run", "success")];
    journal = [{ id: "answer", seq: 1, type: "ai", content: "尾块及来源", run_id: "run" }];
    await advance(3000);
    expect(first.options.signal?.aborted).toBe(true);
    expect(driver.messages.map((item) => item.content)).toEqual(["尾块及来源"]);
    expect(mocks.invalidate).toHaveBeenCalledWith({ queryKey: ["ndt", "owner", "project", "deliverables"] });
    first.close(); await settle(); await advance(60000);
    expect(connections).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });
  it("does not let an old run's late callbacks or finally displace the new connection", async () => {
    const first = currentConnection();
    runs = [active("next-run")]; await advance(3000);
    const second = currentConnection();
    expect(second.options.resume?.runId).toBe("next-run");
    progress(second, 0, "新运行"); await advance(100);
    progress(first, 10, "旧运行迟到"); first.fail(new Error("old connection failed")); await settle();
    await advance(6000);
    expect(connections).toHaveLength(2);
    expect(driver.messages.at(-1)?.content).toBe("新运行");
    expect(second.options.signal?.aborted).toBe(false);
  });
  it.each(["project", "mode"] as const)(
    "aborts the old recovery stream on a same-thread %s change even when validity updates batch",
    async (scope) => {
      const first = currentConnection();
      progress(first, 0, "旧范围未绘制内容");
      const original = mocks.apiJson.getMockImplementation()!;
      mocks.apiJson.mockImplementation(async (path: string, init?: RequestInit) => {
        if (path === "/api/threads/thread") return { thread_id: "thread", metadata: {
          project_id: driver.props.project, source: "ndt-workbench", ndt_mode: driver.props.mode,
        } };
        return original(path, init);
      });
      driver.props = { ...driver.props, ...(scope === "project" ? { project: "other-project" } : { mode: "plan" }) };
      // Commit the scope change once, then finish fast reads before another render.
      // The false -> true validation updates therefore never commit separately.
      driver.renderOnce();
      expect(first.options.signal?.aborted).toBe(true);
      for (let i = 0; i < 12; i++) await Promise.resolve();
      driver.render(); await settle();
      const next = currentConnection();
      expect(next).not.toBe(first);
      expect(driver.find((element) => "outputBytes" in element.props).enabled).toBe(true);
      progress(next, 0, "新范围正文"); await advance(100);
      progress(first, 1, "旧范围迟到正文"); first.close(); await settle();
      expect(driver.messages.at(-1)?.content).toBe("新范围正文");
      expect(next.options.signal?.aborted).toBe(false);
      expect(connections).toHaveLength(2);
    },
  );
  it("drops queued and late old-scope output and clears retry timers on unmount", async () => {
    const first = currentConnection();
    progress(first, 0, "尚未绘制");
    driver.dispose();
    expect(first.options.signal?.aborted).toBe(true);
    const messages = driver.messages;
    progress(first, 1, "迟到"); first.close(); await Promise.resolve(); await Promise.resolve();
    await vi.advanceTimersByTimeAsync(60000);
    expect(driver.messages).toBe(messages);
    expect(connections).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("SSE event progress callback", () => {
  it("reports IDs after accepted text and budget frames but not heartbeat or malformed payloads", async () => {
    const real = await vi.importActual<typeof ChatModule>("@/features/chat/api");
    const budget = { used_tokens: 1, input_limit: 100, count_method: "model_estimate" };
    const frames = [
      ": heartbeat\n\n",
      "id: 1000-0\nevent: messages\ndata: broken\n\n",
      `id: 1000-1\nevent: messages\ndata: ${JSON.stringify([{ type: "ai", id: "answer", content: "正文" }, {}])}\n\n`,
      `id: 1000-2\nevent: custom\ndata: ${JSON.stringify({ type: "context_budget", budget })}\n\n`,
      `id: 1000-3\nevent: custom\ndata: ${JSON.stringify({ type: "context_budget", budget: { used_tokens: -1 } })}\n\n`,
      "id: 1000-4\nevent: end\ndata: null\n\n",
    ];
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(frames.join(""))));
    const received: string[] = [];
    await real.streamRun({ threadId: "thread", content: "", agentId: "ndt", resume: { runId: "run" },
      onText: (text) => received.push(text), onContextBudget: () => received.push("budget"),
      onEventId: (id) => received.push(id),
    });
    expect(received).toEqual(["正文", "1000-1", "budget", "1000-2"]);
  });
  it("preserves full replay source suffixes and the explicitly supplied approval cursor", async () => {
    const real = await vi.importActual<typeof ChatModule>("@/features/chat/api");
    const text = "已确认。", suffix = "\n\n来源：[标准](https://example.com/standard)";
    const events = [
      `id: 1000-0\nevent: messages\ndata: ${JSON.stringify([{ type: "ai", id: "answer", content: text }, {}])}\n\n`,
      `id: 1000-1\nevent: updates\ndata: ${JSON.stringify({ after_agent: { messages: [{ type: "ai", id: "answer", content: text + suffix, additional_kwargs: { research_sources_appended: true } }] } })}\n\n`,
    ].join("");
    const fetch = vi.fn().mockImplementation(async () => new Response(events));
    vi.stubGlobal("fetch", fetch);
    for (const cursor of [undefined, undefined, "999-6"]) {
      const output: string[] = [];
      await real.streamRun({ threadId: "thread", content: "", agentId: "ndt", resume: { runId: "run", cursor },
        onText: (chunk) => output.push(chunk), onEventId: vi.fn(),
      });
      expect(output.join("")).toBe(text + suffix);
      const [url, request] = fetch.mock.calls.at(-1)!;
      expect(url).toBe("/api/threads/thread/runs/run/stream");
      expect(request.method).toBeUndefined();
      expect(new Headers(request.headers).get("Last-Event-ID")).toBe(cursor ?? null);
    }
  });
});
