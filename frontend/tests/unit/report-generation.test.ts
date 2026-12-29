import { createHash } from "node:crypto";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ChatMessage, RunApprovals, RunRecord, streamRun } from "@/features/chat/api";
import type * as ChatModule from "@/features/chat/api";
import type { ExecutionTrace } from "@/features/chat/execution-trace";
import type { NdtDeliverable, NdtDeliverableVersion } from "@/features/ndt/api";
import { generatedVersion, readGenerationTask, ReportGenerationSession, type ReportGenerationTask } from "@/features/ndt/report-generation-session";
import type * as ClientModule from "@/shared/api/client";
import { ApiError } from "@/shared/api/client";

const mocks = vi.hoisted(() => ({ apiJson: vi.fn(), streamRun: vi.fn(), createId: vi.fn(() => "dedicated-thread") }));
vi.mock("@/shared/api/client", async (original) => ({ ...await original<typeof ClientModule>(), apiJson: mocks.apiJson }));
vi.mock("@/features/chat/api", async (original) => ({ ...await original<typeof ChatModule>(), streamRun: mocks.streamRun }));
vi.mock("@/shared/lib/ids", () => ({ createId: mocks.createId }));

const task: ReportGenerationTask = { threadId: "dedicated-thread", runId: "run-1", baselineVersion: 2, baselineHash: "baseline", resultIds: ["result-1"] };
const thread = { thread_id: task.threadId, metadata: { project_id: "project", ndt_deliverable_id: "report", ndt_mode: "report" } };
const saved = { version: 2, content_hash: "baseline" } as NdtDeliverable;
const version = (revision = 3, hash = "new-body", ids = ["result-1"]) => ({ deliverable_id: "report", version_id: "r-" + revision,
  version: revision, content_hash: hash, published_result_ids: ids } as NdtDeliverableVersion);
function writeTrace(revision = 3): ExecutionTrace {
  const { deliverable_id, version_id, version: number, content_hash } = version(revision);
  return { type: "execution_trace", version: 1, run_id: "run-1", revision: 2, reset: true, entries: [
    { id: "write", order: 1, kind: "tool", actor_id: "writer", actor_label: "报告专家", title: "ndt:draft_update",
      status: "completed", started_at: 1, written_version: { deliverable_id, version_id, version: number, content_hash } }] };
}
function savedTrace(revision = 3): ChatMessage {
  return { run_id: "run-1", event_type: "execution.trace", content: writeTrace(revision) };
}
const pending: RunApprovals = { run_id: "run-1", approvals: [{ approval_id: "approval-1", phase_id: "phase", revision: 4, state: "pending", reason: "保存报告", summary: "", operation: "保存报告", resources: [], preview: "", options: [{ id: "once", label: "允许一次", description: "" }] }] };
let session: ReportGenerationSession;
let runs: Array<RunRecord & { updated_at?: string }>;
let versions: NdtDeliverableVersion[];
let approvals: RunApprovals;
let messages: ChatMessage[];
let updated = vi.fn<() => void>();
let persist = vi.fn<(task: ReportGenerationTask) => void>();
let streamOptions: Parameters<typeof streamRun>[0][];

async function settle() { for (let i = 0; i < 10; i++) await Promise.resolve(); }

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  runs = [{ run_id: "run-1", thread_id: task.threadId, status: "running" }];
  versions = [version()]; approvals = pending; streamOptions = [];
  messages = [savedTrace(), { run_id: "run-1", type: "ai", content: "报告正文已更新。" }];
  updated = vi.fn<() => void>(); persist = vi.fn<(task: ReportGenerationTask) => void>();
  mocks.streamRun.mockImplementation((options: Parameters<typeof streamRun>[0]) => {
    streamOptions.push(options);
    return new Promise<void>((resolve) => options.signal?.addEventListener("abort", () => resolve()));
  });
  mocks.apiJson.mockImplementation(async (path: string, options?: { method?: string }) => {
    if (path === "/api/threads" || path === `/api/threads/${task.threadId}`) return thread;
    if (path.endsWith("/runs")) return runs;
    if (path.endsWith("/versions")) return versions;
    if (path.endsWith("/run-1/messages?limit=50")) return { data: messages, has_more: false };
    if (path.endsWith("/run-1/resume-delivery") && options?.method === "POST") return { status: "running", cursor: "delivery-cursor" };
    if (path.endsWith("/decision") && options?.method === "POST") return { status: "running", cursor: "original-cursor" };
    if (path.endsWith("/approvals")) return approvals;
    throw new Error(`Unexpected request ${path}`);
  });
  session = new ReportGenerationSession("project", "report", vi.fn(), persist, updated);
});
afterEach(() => { session.dispose(); vi.useRealTimers(); });

describe("report generation recovery", () => {
  it.each(["success", "error", "timeout", "interrupted"])(
    "keeps checking a %s run after a 15-second delay without resubmitting the report",
    async (status) => {
      const answer = "本次报告已保存，仍需核对缺失资料。";
      const hash = createHash("sha256").update(answer).digest("hex");
      runs[0] = { ...runs[0]!, status, ndt_delivery: { protocol_version: 1, revision: 1, state: "pending" } };
      let finalMessage: ChatMessage | null = null;
      const normal = mocks.apiJson.getMockImplementation()!;
      mocks.apiJson.mockImplementation((path, ...args) => String(path).endsWith("/delivery")
        ? Promise.resolve({ run_id: "run-1", ndt_delivery: runs[0]!.ndt_delivery, message: finalMessage }) : normal(path, ...args));
      session.restore(task);
      await settle();
      await vi.advanceTimersByTimeAsync(15000);
      expect(session.state.status).toBe("unknown");
      expect(session.state.canStart).toBe(false);
      expect(session.state.answer).toBeUndefined();
      expect(session.state.message).toContain("正文版本 3");
      runs[0] = { ...runs[0], ndt_delivery: { protocol_version: 1, revision: 1, state: "persisted",
        final_message_id: "answer", final_message_seq: 8, content_hash: hash } };
      finalMessage = { run_id: "run-1", seq: 8, content: { id: "answer", type: "ai", content: answer } };
      await vi.advanceTimersByTimeAsync(15000);
      expect(session.state.answer).toBe(answer);
      expect(session.state.canStart).toBe(true);
      expect(streamOptions).toHaveLength(0);
      expect(mocks.apiJson.mock.calls.some(([, options]) => options?.method === "POST")).toBe(false);
    },
  );

  it("does not restart or lose a saved report when final-reply storage is unknown", async () => {
    runs[0] = { ...runs[0]!, status: "error", ndt_delivery: { protocol_version: 1, revision: 1,
      state: "unknown", reason: "storage_unavailable" } };
    const normal = mocks.apiJson.getMockImplementation()!;
    mocks.apiJson.mockImplementation((path, ...args) => String(path).endsWith("/delivery")
      ? Promise.resolve({ run_id: "run-1", ndt_delivery: runs[0]!.ndt_delivery, message: null }) : normal(path, ...args));
    session.restore(task);
    await settle();
    await vi.advanceTimersByTimeAsync(120000);
    expect(session.state.status).toBe("unknown");
    expect(session.state.message).toContain("尚未确认保存");
    expect(session.state.message).toContain("正文版本 3");
    expect(session.state.canStart).toBe(false);
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    expect(streamOptions).toHaveLength(0);
  });

  it.each(["blocked", "partial", "waiting_input"] as const)(
    "keeps the written report visible while its business outcome is %s",
    async (status) => {
      runs[0] = { ...runs[0]!, status: "success", ndt_business_outcome: { status, goals: [] } };
      session.restore(task);
      await settle();
      expect(session.state.status).toBe("needs_attention");
      expect(session.state.message).toContain("正文版本 3");
      expect(session.state.message).toContain("交付与复核意见");
      expect(updated).toHaveBeenCalledOnce();

      runs[0] = { ...runs[0], ndt_business_outcome: { status: "completed", goals: [] } };
      await session.refresh();
      expect(session.state.status).toBe("updated");
      expect(session.state.message).toContain("正文版本 3");
    },
  );

  it("reads only durable progress from the paused report run after reload", async () => {
    runs[0]!.status = "waiting_approval";
    const progress: ExecutionTrace = { type: "execution_trace", version: 1, run_id: "run-1", revision: 4, reset: true,
      entries: [{ id: "approval:approval-1", order: 1, kind: "tool", actor_id: "phase", actor_label: "报告专家",
        title: "审批：保存草稿", status: "waiting", started_at: 1 }] };
    messages = [{ run_id: "other", event_type: "execution.trace", content: { ...progress, run_id: "other" } },
      { run_id: "run-1", event_type: "execution.trace", content: progress }];
    session.restore(task);
    await settle();
    expect(session.state.trace).toEqual(progress);
    expect(session.state.approvals).toEqual(pending);
    expect(session.state.answer).toBeUndefined();
    expect(streamOptions).toHaveLength(0);
    expect(mocks.apiJson.mock.calls.some(([path]) => String(path).endsWith("/run-1/messages?limit=50"))).toBe(true);
  });

  it.each(["approval", "revision"])("refreshes paused progress when the pending %s changes in another window", async (change) => {
    runs[0]!.status = "waiting_approval";
    const progress: ExecutionTrace = { type: "execution_trace", version: 1, run_id: "run-1", revision: 4, reset: true,
      entries: [{ id: "approval:approval-1", order: 1, kind: "tool", actor_id: "phase", actor_label: "报告专家",
        title: "审批：保存草稿", status: "waiting", started_at: 1 }] };
    messages = [{ run_id: "run-1", event_type: "execution.trace", content: progress }];
    session.restore(task);
    await settle();
    const nextApproval = { ...pending.approvals[0]!,
      ...(change === "approval" ? { approval_id: "approval-2" } : { revision: 5 }) };
    approvals = { run_id: "run-1", approvals: [nextApproval] };
    messages = [{ run_id: "run-1", event_type: "execution.trace", content: { ...progress, revision: 5,
      entries: [{ ...progress.entries[0]!, id: `approval:${nextApproval.approval_id}`, detail: "子任务的待审说明" }] } }];
    await session.refresh();
    expect(session.state.approvals).toEqual(approvals);
    expect(session.state.trace?.revision).toBe(5);
    expect(session.state.trace?.entries[0]).toMatchObject({ id: `approval:${nextApproval.approval_id}`, status: "waiting" });
    expect(session.state.trace?.entries[0]?.detail).toBeUndefined();
    await session.refresh();
    await session.refresh();
    expect(mocks.apiJson.mock.calls.filter(([path]) => String(path).includes("/messages?"))).toHaveLength(2);
    expect(streamOptions).toHaveLength(0);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it.each([false, true])("refreshes the same run after another window completes its failed answer (recoverable %s)", async (recoverable) => {
    runs[0] = { ...runs[0]!, status: "error", can_resume_delivery: recoverable };
    messages = [{ run_id: "run-1", type: "ai", content: "之前的失败说明" }];
    session.restore(task);
    await settle();
    expect(session.state.answer).toBe("之前的失败说明");
    runs[0] = { ...runs[0], status: "success", can_resume_delivery: false };
    messages = [savedTrace(4), { run_id: "run-1", type: "ai", content: "接续后已完成报告答复。" }];
    versions = [version(4)];
    await session.refresh();
    expect(session.state.answer).toBe("接续后已完成报告答复。");
    expect(session.state.status).toBe("updated");
    expect(session.state.message).toContain("正文版本 4");
    expect(session.state.canResumeDelivery).toBe(false);
    expect(session.state.canStart).toBe(true);
    const requests = mocks.apiJson.mock.calls.length;
    await session.refresh();
    expect(mocks.apiJson.mock.calls.length).toBe(requests + 1);
    expect(updated).toHaveBeenCalledTimes(2);
    expect(streamOptions).toHaveLength(0);
  });

  it("invalidates a failed answer when another window resumes the same run", async () => {
    runs[0] = { ...runs[0]!, status: "error", can_resume_delivery: true };
    messages = [{ run_id: "run-1", type: "ai", content: "之前的失败说明" }];
    session.restore(task);
    await settle();
    runs[0] = { ...runs[0], status: "running", can_resume_delivery: false };
    await session.refresh();
    expect(session.state.answer).toBeUndefined();
    expect(session.state.canStart).toBe(false);
    expect(streamOptions[0]?.resume).toEqual({ runId: "run-1" });
    runs[0] = { ...runs[0], status: "success" };
    messages = [savedTrace(), { run_id: "run-1", type: "ai", content: "完成接续后的答复。" }];
    await session.refresh();
    expect(session.state.status).toBe("updated");
    expect(session.state.answer).toBe("完成接续后的答复。");
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it("automatically notices another window finishing a recoverable run with an existing old answer", async () => {
    runs[0] = { ...runs[0]!, status: "error", can_resume_delivery: true };
    messages = [{ run_id: "run-1", type: "ai", content: "之前的失败说明" }];
    session.restore(task);
    await settle();
    await vi.advanceTimersByTimeAsync(6000);
    expect(mocks.apiJson.mock.calls.filter(([path]) => String(path).includes("/messages?"))).toHaveLength(1);
    runs[0] = { ...runs[0], status: "success", can_resume_delivery: false };
    messages = [savedTrace(), { run_id: "run-1", type: "ai", content: "自动同步到接续后的最终答复。" }];
    await vi.advanceTimersByTimeAsync(3000);
    expect(session.state.answer).toBe("自动同步到接续后的最终答复。");
    expect(session.state.status).toBe("updated");
    const requests = mocks.apiJson.mock.calls.length;
    await vi.advanceTimersByTimeAsync(30000);
    expect(mocks.apiJson.mock.calls).toHaveLength(requests);
    expect(streamOptions).toHaveLength(0);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it("uses the server update time to refresh a retry that fails again between polls", async () => {
    runs[0] = { ...runs[0]!, status: "error", can_resume_delivery: true, updated_at: "2026-11-18T00:00:00Z" };
    messages = [{ run_id: "run-1", type: "ai", content: "第一次失败说明" }];
    session.restore(task);
    await settle();
    runs[0] = { ...runs[0], updated_at: "2026-11-18T00:00:02Z" };
    messages = [{ run_id: "run-1", type: "ai", content: "重新接续后的失败说明" }];
    await vi.advanceTimersByTimeAsync(3000);
    expect(session.state.answer).toBe("重新接续后的失败说明");
    expect(session.state.status).toBe("error");
    expect(session.state.canResumeDelivery).toBe(true);
    await vi.advanceTimersByTimeAsync(6000);
    expect(mocks.apiJson.mock.calls.filter(([path]) => String(path).includes("/messages?"))).toHaveLength(2);
    expect(updated).toHaveBeenCalledTimes(2);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it("resumes only the final answer on the original report run when the server allows it", async () => {
    runs[0] = { ...runs[0]!, status: "error", can_resume_delivery: true };
    messages = [{ run_id: "run-1", type: "ai", content: "旧的失败说明" }];
    session.restore(task);
    await settle();
    expect(session.state.canResumeDelivery).toBe(true);
    expect(session.state.canStart).toBe(false);
    expect(streamOptions).toHaveLength(0);
    await session.resumeDelivery();
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST").map(([path]) => path))
      .toEqual(["/api/threads/dedicated-thread/runs/run-1/resume-delivery"]);
    expect(session.state.answer).toBeUndefined();
    expect(streamOptions[0]?.resume).toEqual({ runId: "run-1", cursor: "delivery-cursor" });
    runs[0] = { ...runs[0], status: "success", can_resume_delivery: false };
    messages = [{ run_id: "run-1", type: "ai", content: "补齐的最终答复" }];
    await session.refresh();
    expect(session.state.answer).toBe("补齐的最终答复");
    expect(session.state.canResumeDelivery).toBe(false);
  });

  it("permits a new attempt only after a rejected submission has no run", async () => {
    runs = [];
    mocks.streamRun.mockRejectedValueOnce(new ApiError("提交参数无效", 422));
    session.restore(null);
    await session.start(saved, ["result-1"]);
    await settle();
    await session.refresh();
    expect(session.state.status).toBe("not_started");
    expect(session.state.canStart).toBe(true);
    expect(persist.mock.calls.at(-1)?.[0].submissionRejected).toBe(true);
    expect(mocks.streamRun).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(30000);
    expect(mocks.streamRun).toHaveBeenCalledOnce();
    await session.start(saved, ["result-1"]);
    expect(mocks.streamRun).toHaveBeenCalledTimes(2);
  });
  it("restores a rejected submission and confirms no run before unlocking", async () => {
    runs = [];
    session.restore({ ...task, runId: undefined, submissionRejected: true });
    await settle();
    expect(session.state.canStart).toBe(true);
    expect(streamOptions).toHaveLength(0);
  });
  it("unlocks a rejected thread creation after an exact missing-thread response", async () => {
    mocks.apiJson.mockRejectedValue(new ApiError("Thread dedicated-thread not found", 404));
    session.restore(null);
    await session.start(saved, ["result-1"]);
    await session.refresh();
    expect(session.state.status).toBe("not_started");
    expect(session.state.canStart).toBe(true);
    expect(streamOptions).toHaveLength(0);
  });
  it("still follows a real run discovered after a rejection", async () => {
    session.restore({ ...task, runId: undefined, submissionRejected: true });
    await settle();
    expect(session.state.canStart).toBe(false);
    expect(session.state.task?.runId).toBe("run-1");
    expect(streamOptions[0]?.resume).toEqual({ runId: "run-1" });
  });
  it.each([
    new Error("network disconnected"), new ApiError("request timeout", 408), new ApiError("server unavailable", 503),
  ])("keeps uncertain submission failures locked without another POST: %s", async (error) => {
    runs = [];
    mocks.streamRun.mockRejectedValueOnce(error);
    session.restore(null);
    await session.start(saved, ["result-1"]);
    await settle();
    await session.refresh();
    expect(session.state.canStart).toBe(false);
    expect(session.state.task?.submissionRejected).not.toBe(true);
    await vi.advanceTimersByTimeAsync(10000);
    expect(mocks.streamRun).toHaveBeenCalledOnce();
  });
  it("restores the persisted final reply after reload, excluding other runs", async () => {
    runs[0]!.status = "success";
    messages = [
      { run_id: "other-run", type: "ai", content: "不属于本次生成" },
      { run_id: "run-1", type: "ai", content: "缺少已发布的检测结果，本次未更新正文。" },
    ];
    versions = [];
    session.restore(task);
    await settle();
    expect(session.state.answer).toBe("缺少已发布的检测结果，本次未更新正文。");
    expect(session.state.status).toBe("needs_attention");
    expect(streamOptions).toHaveLength(0);
  });

  it("reads the durable reply when terminal polling interrupts the final stream", async () => {
    session.restore(task);
    await settle();
    streamOptions[0]!.onExecution?.({ type: "execution_trace", version: 1, run_id: "run-1", revision: 1, reset: true, entries: [] });
    runs[0]!.status = "success";
    await session.refresh();
    expect(session.state.answer).toBe("报告正文已更新。");
    expect(session.state.status).toBe("updated");
  });

  it("prefers the final fallback reply over an incomplete trace answer", async () => {
    runs[0]!.status = "success";
    messages = [
      { run_id: "run-1", event_type: "execution.trace", content: {
        type: "execution_trace", version: 1, run_id: "run-1", revision: 2, reset: true,
        entries: [{ id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1,
          title: "答复", status: "running", started_at: 1, text: "正在处理" }],
      } },
      { run_id: "run-1", type: "ai", content: "来源尚待核定，未保存正文。" },
    ];
    session.restore(task);
    await settle();
    expect(session.state.answer).toBe("来源尚待核定，未保存正文。");
    expect(session.state.trace?.entries[0]?.status).toBe("unconfirmed");
  });

  it("retries a delayed reply without resubmitting or losing confirmed versions", async () => {
    runs[0]!.status = "success";
    messages = [savedTrace()];
    session.restore(task);
    await settle();
    expect(session.state.status).toBe("unknown");
    expect(session.state.canStart).toBe(false);
    expect(session.state.message).toContain("正文版本 3");
    messages = [{ run_id: "run-1", type: "ai", content: "持久化完成的说明" }];
    await vi.advanceTimersByTimeAsync(3000);
    expect(session.state.answer).toBe("持久化完成的说明");
    expect(updated).toHaveBeenCalledOnce();
    expect(streamOptions).toHaveLength(0);
  });
  it("does not let an old partial trace stop the delayed final reply read", async () => {
    runs[0]!.status = "success";
    messages = [{ run_id: "run-1", event_type: "execution.trace", content: {
      type: "execution_trace", version: 1, run_id: "run-1", revision: 2, reset: true,
      entries: [{ id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1,
        title: "答复", status: "waiting", started_at: 1, text: "上个阶段正在处理" }],
    } }];
    session.restore(task);
    await settle();
    expect(session.state.answer).toBe("");
    expect(session.state.trace?.entries[0]?.text).toBe("上个阶段正在处理");
    messages = [{ run_id: "run-1", type: "ai", content: "最终说明：报告正文已更新。" }];
    await vi.advanceTimersByTimeAsync(3000);
    expect(session.state.answer).toBe("最终说明：报告正文已更新。");
    expect(streamOptions).toHaveLength(0);
    expect(updated).toHaveBeenCalledOnce();
  });

  it("recovers version confirmation after its durable write receipt becomes available", async () => {
    runs[0]!.status = "success";
    const normal = mocks.apiJson.getMockImplementation()!;
    mocks.apiJson.mockImplementation((path, ...args) => String(path).includes("/messages?")
      ? Promise.reject(new Error("disconnected")) : normal(path, ...args));
    session.restore(task);
    await settle();
    expect(session.state.status).toBe("unknown");
    expect(session.state.canStart).toBe(false);
    mocks.apiJson.mockImplementation(normal);
    await session.refresh();
    expect(session.state.answer).toBe("报告正文已更新。");
    expect(session.state.status).toBe("updated");
  });

  it("starts one scoped task with web access disabled and preserves its run ID", async () => {
    session.restore(null);
    await session.start(saved, ["result-1"]);
    expect(streamOptions).toHaveLength(1);
    expect(streamOptions[0]?.context).toMatchObject({ project_id: "project", ndt_mode: "report", ndt_web_search_enabled: false });
    streamOptions[0]?.onRunId?.("run-1");
    expect(persist.mock.calls.at(-1)?.[0]).toMatchObject(task);
    expect(session.state.canStart).toBe(false);
    await expect(session.start(saved, ["result-1"])).rejects.toThrow("核对当前生成任务");
  });

  it("restores only the original GET stream and never posts a replacement run", async () => {
    session.restore(task);
    await settle();
    expect(streamOptions).toHaveLength(1);
    expect(streamOptions[0]?.resume).toEqual({ runId: "run-1" });
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
    session.dispose();
    streamOptions[0]?.onRunId?.("late-run");
    expect(session.state.task?.runId).toBe("run-1");
  });

  it("rejects a restored task from a different project before reading runs", async () => {
    mocks.apiJson.mockResolvedValueOnce({ ...thread, metadata: { ...thread.metadata, project_id: "other" } });
    session.restore(task);
    await settle();
    expect(mocks.apiJson).toHaveBeenCalledTimes(1);
    expect(streamOptions).toHaveLength(0);
    expect(session.state.message).toContain("不匹配");
    expect(session.state.canStart).toBe(false);
  });

  it("keeps an uncertain submission blocked without resubmitting it", async () => {
    runs = [];
    session.restore({ ...task, runId: undefined });
    await settle();
    expect(session.state.status).toBe("unknown");
    expect(session.state.canStart).toBe(false);
    await vi.advanceTimersByTimeAsync(3000);
    expect(streamOptions).toHaveLength(0);
    expect(mocks.apiJson.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  });

  it("uses the actual approval ID/revision and resumes the same run with its cursor", async () => {
    runs[0]!.status = "waiting_approval";
    session.restore(task);
    await settle();
    expect(session.state.approvals).toEqual(pending);
    expect(streamOptions).toHaveLength(0);
    approvals = { run_id: "run-1", approvals: [] };
    await session.decide("once", "", "same-decision-key");
    const request = mocks.apiJson.mock.calls.find(([path]) => String(path).endsWith("/decision"));
    expect(request?.[0]).toContain("/run-1/approvals/approval-1/decision");
    expect(JSON.parse(request?.[1].body)).toEqual({ option_id: "once", revision: 4, idempotency_key: "same-decision-key", instruction: "" });
    expect(streamOptions[0]?.resume).toEqual({ runId: "run-1", cursor: "original-cursor" });
  });

  it("does not claim a body update when the run ends without changed content", async () => {
    runs[0]!.status = "success";
    versions = [version(3, "baseline")];
    session.restore(task);
    await settle();
    expect(session.state.status).toBe("needs_attention");
    expect(session.state.message).toContain("尚未确认本次运行写入");
    expect(updated).toHaveBeenCalledOnce();
    expect(session.state.canStart).toBe(true);
    await session.refresh();
    expect(session.state.status).toBe("needs_attention");
    expect(session.state.message).toContain("尚未确认本次运行写入");
  });

  it("shows a changed matching version when the run succeeds", async () => {
    runs[0]!.status = "success";
    session.restore(task);
    await settle();
    expect(session.state.status).toBe("updated");
    expect(session.state.message).toContain("正文版本 3");
    expect(updated).toHaveBeenCalledOnce();
  });

  it.each([["error", true], ["interrupted", false], ["timeout", false]] as const)(
    "keeps the verified write visible after %s, including after refresh", async (status, recoverable) => {
      runs[0] = { ...runs[0]!, status, can_resume_delivery: recoverable };
      session.restore(task);
      await settle();
      await session.refresh();
      expect(session.state.status).toBe(status);
      expect(session.state.message).toContain("正文版本 3");
      expect(session.state.canResumeDelivery).toBe(recoverable);
      expect(session.state.canStart).toBe(!recoverable);
      expect(updated).toHaveBeenCalledOnce();
    });

  it("keeps an interrupted run unconfirmed when only another run has a write receipt", async () => {
    runs[0]!.status = "interrupted";
    messages = [{ ...savedTrace(), run_id: "other" }];
    session.restore(task);
    await settle();
    expect(session.state.status).toBe("unknown");
    expect(session.state.message).toContain("尚未确认本次运行写入");
    expect(session.state.message).not.toContain("正文版本 3");
  });

  it.each(["success", "error"])("settles unresolved display progress after %s without inventing completed tool results", async (status) => {
    session.restore(task);
    await settle();
    const stream = streamOptions[0]!;
    const trace: ExecutionTrace = {
      type: "execution_trace", version: 1, run_id: "run-1", revision: 1, reset: true,
      entries: [
        ...(["queued", "preparing", "running", "waiting"] as const).map((state, order) => ({
          id: state, kind: "tool" as const, actor_id: "lead", actor_label: "主智能体", order,
          title: "保存报告", status: state, started_at: Date.now() - 1000,
        })),
        { id: "completed", kind: "tool", actor_id: "lead", actor_label: "主智能体", order: 4,
          title: "读取资料", status: "completed", started_at: 1, ended_at: 2 },
      ],
    };
    stream.onExecution?.(trace);
    stream.onAction?.({ id: "save", kind: "tool", title: "保存报告", status: "running" });
    messages = [{ run_id: "run-1", type: "ai", content: "本次运行结束。" }];
    runs[0]!.status = status;
    await session.refresh();
    await settle();
    expect(stream.signal?.aborted).toBe(true);
    expect(session.state.trace?.entries.map((entry) => entry.status))
      .toEqual(["unconfirmed", "unconfirmed", "unconfirmed", "unconfirmed", "completed"]);
    const endedAt = session.state.trace?.entries[0]?.ended_at;
    expect(endedAt).toBe(Date.now());
    expect(session.state.action?.status).toBe("unconfirmed");
    expect(trace.entries[0]?.status).toBe("queued");
    const settled = session.state;
    stream.onExecution?.({ ...trace, revision: 2 });
    stream.onAction?.({ id: "save", kind: "tool", title: "保存报告", status: "running" });
    stream.onText("迟到的进度");
    expect(session.state).toBe(settled);
    await vi.advanceTimersByTimeAsync(5000);
    expect(session.state.trace?.entries[0]?.ended_at).toBe(endedAt);
  });

  it("ignores callbacks from a stream that already ended before terminal polling", async () => {
    let endStream: () => void = () => undefined;
    mocks.streamRun.mockImplementationOnce((options: Parameters<typeof streamRun>[0]) => {
      streamOptions.push(options);
      return new Promise<void>((resolve) => { endStream = resolve; });
    });
    session.restore(task);
    await settle();
    const stream = streamOptions[0]!;
    endStream();
    await settle();
    const state = session.state;
    stream.onAction?.({ id: "late", kind: "tool", title: "保存报告", status: "running" });
    expect(session.state).toBe(state);
  });
});

describe("generation task bindings", () => {
  it("requires a changed newer version carrying every selected result", () => {
    expect(generatedVersion([version(2), version(3, "baseline"), version(4, "changed", [])], task, "report", writeTrace())).toBeUndefined();
    expect(generatedVersion([version()], task, "report", writeTrace())?.version).toBe(3);
    expect(generatedVersion([version()], task, "report")).toBeUndefined();
    expect(generatedVersion([version()], task, "other", writeTrace())).toBeUndefined();
    expect(generatedVersion([version()], task, "report", { ...writeTrace(), run_id: "other" })).toBeUndefined();
    expect(generatedVersion([version(3, "different")], task, "report", writeTrace())).toBeUndefined();
  });
  it("rejects malformed persisted identities", () => {
    expect(readGenerationTask("bad json")).toBeNull();
    expect(readGenerationTask(JSON.stringify({ ...task, resultIds: [1] }))).toBeNull();
    expect(readGenerationTask(JSON.stringify(task))).toEqual(task);
  });
});
