import { resumeRunDelivery, streamRun, type ChatMessage, type ExecutionApproval, type RunApprovals, type RunRecord, type StreamAction, type ThreadRecord } from "@/features/chat/api";
import { hasCompleteExecutionAnswer, mergeExecutionTrace, unfinishedAtRunEnd, type ExecutionTrace } from "@/features/chat/execution-trace";
import { ApiError, apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import type { NdtDeliverable, NdtDeliverableVersion } from "./api";
import { messageAnswerText } from "./document-message";
import { normalizeNdtMessages } from "./messages";
import { checkRunDelivery, createDeliveryBackoff, deliveryNotice, type DeliveryCheck } from "./run-delivery";
import { deliverablePath } from "./workbench-api";

export interface ReportGenerationTask {
  threadId: string;
  runId?: string;
  baselineVersion: number;
  baselineHash: string;
  resultIds: string[];
  submissionRejected?: boolean;
}

export interface ReportGenerationState {
  task: ReportGenerationTask | null;
  status: string;
  message: string;
  active: boolean;
  canStart: boolean;
  canResumeDelivery: boolean;
  approvals: RunApprovals | null;
  trace?: ExecutionTrace;
  action?: StreamAction;
  answer?: string;
}

export const initialGenerationState: ReportGenerationState = {
  task: null, status: "idle", message: "", active: false, canStart: false, canResumeDelivery: false, approvals: null,
};
const terminalMessages = new Map([
  ["success", "运行已结束。"], ["error", "生成运行失败。"], ["timeout", "生成运行已超时。"], ["interrupted", "生成运行已中断。"],
]);
const deliveryMessages = {
  blocked: "报告交付受阻。",
  partial: "报告交付仍有待核项。",
  waiting_input: "报告交付需要补充信息。",
  waiting_approval: "报告交付仍在等待授权。",
} as const;
type GenerationRun = RunRecord & { updated_at?: string };

function submissionRejected(error: unknown) {
  return error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408;
}

export function readGenerationTask(raw: string | null): ReportGenerationTask | null {
  try {
    const task = JSON.parse(raw ?? "null") as ReportGenerationTask | null;
    return task && typeof task.threadId === "string" && task.threadId.length > 0
      && (task.runId === undefined || typeof task.runId === "string")
      && Number.isSafeInteger(task.baselineVersion) && task.baselineVersion > 0
      && typeof task.baselineHash === "string" && Array.isArray(task.resultIds)
      && (task.submissionRejected === undefined || typeof task.submissionRejected === "boolean")
      && task.resultIds.every((id) => typeof id === "string") ? task : null;
  } catch { return null; }
}

function completedWrites(runId: string | undefined, trace?: ExecutionTrace) {
  if (!trace || trace.run_id !== runId) return [];
  return trace.entries.flatMap((entry) => entry.kind === "tool" && entry.status === "completed"
    && ["ndt:draft_create", "ndt:draft_update"].includes(entry.title) && entry.written_version ? [entry.written_version] : []);
}

export function generatedVersion(versions: NdtDeliverableVersion[], task: ReportGenerationTask, deliverableId: string, trace?: ExecutionTrace) {
  const writes = completedWrites(task.runId, trace);
  if (!writes.length) return undefined;
  return versions.filter((version) => version.deliverable_id === deliverableId && version.version > task.baselineVersion
    && version.content_hash !== task.baselineHash && task.resultIds.every((id) => version.published_result_ids.includes(id))
    && writes.some((ref) => ref.deliverable_id === deliverableId && ref.version_id === version.version_id
      && ref.version === version.version && ref.content_hash === version.content_hash)).sort((a, b) => b.version - a.version)[0];
}

/** One dedicated thread per generation. Reconnection only reads/resumes that run. */
export class ReportGenerationSession {
  state = initialGenerationState;
  private readonly controller = new AbortController();
  private connection: AbortController | null = null;
  private timer: ReturnType<typeof setTimeout> | undefined;
  private checking = false;
  private delay = 3000;
  private retryStreamAt = 0;
  private streamDelay = 3000;
  private validated = false;
  private finishedRun = "";
  private confirmedVersion?: number;
  private observedRunVersion = "";
  private decisionBusy = false;
  private deliveryBusy = false;
  private pausedProgressKey = "";
  private progressMessages: ChatMessage[] = [];
  private deliveryDelay = createDeliveryBackoff();
  private checkedDelivery?: { version: string; result: DeliveryCheck };

  constructor(
    private readonly project: string,
    private readonly deliverable: string,
    private readonly notify: (state: ReportGenerationState) => void,
    private readonly persist: (task: ReportGenerationTask) => void,
    private readonly updated: () => void,
  ) {}

  private set(update: Partial<ReportGenerationState>) {
    if (this.controller.signal.aborted) return;
    this.state = { ...this.state, ...update };
    this.notify(this.state);
  }

  private task(task: ReportGenerationTask) {
    if (this.controller.signal.aborted) return;
    this.persist(task);
    this.set({ task });
  }

  restore(task: ReportGenerationTask | null) {
    this.confirmedVersion = undefined;
    this.finishedRun = "";
    this.checkedDelivery = undefined;
    if (!task) { this.set({ ...initialGenerationState, canStart: true }); return; }
    this.task(task);
    this.set({ status: "checking", message: "正在核对上次生成任务…", canStart: false });
    void this.refresh();
  }

  async start(saved: NdtDeliverable, resultIds: string[]) {
    if (!this.state.canStart || this.controller.signal.aborted) throw new Error("请先核对当前生成任务的状态");
    clearTimeout(this.timer);
    const task: ReportGenerationTask = {
      threadId: createId(), baselineVersion: saved.version, baselineHash: saved.content_hash, resultIds: [...resultIds],
    };
    this.task(task);
    this.validated = false;
    this.finishedRun = "";
    this.confirmedVersion = undefined;
    this.observedRunVersion = "";
    this.progressMessages = [];
    this.deliveryDelay = createDeliveryBackoff();
    this.checkedDelivery = undefined;
    this.pausedProgressKey = "";
    this.set({ status: "starting", active: true, canStart: false, canResumeDelivery: false, message: "正在创建报告编制任务…", approvals: null, trace: undefined, action: undefined, answer: undefined });
    try {
      const thread = await apiJson<ThreadRecord>("/api/threads", {
        method: "POST", signal: this.controller.signal,
        body: jsonBody({ thread_id: task.threadId, assistant_id: "ndt", metadata: {
          project_id: this.project, source: "ndt-workbench", ndt_mode: "report",
          ndt_deliverable_id: this.deliverable, title: "导入检测结果并更新报告",
        } }),
      });
      this.controller.signal.throwIfAborted();
      if (thread.thread_id !== task.threadId) throw new Error("报告编制会话不匹配");
      this.validated = true;
      this.connect(false);
    } catch (error) {
      if (submissionRejected(error)) this.task({ ...task, submissionRejected: true });
      this.set({ status: "unknown", active: false, message: `创建任务结果尚未确认：${String(error)}。请核对原任务。` });
      this.schedule();
    }
  }

  private connect(resume: boolean, cursor?: string | null) {
    const task = this.state.task;
    if (!task || !this.validated || this.connection || this.controller.signal.aborted || (resume && !task.runId)) return;
    const connection = new AbortController();
    this.connection = connection;
    const alive = () => this.connection === connection && !this.controller.signal.aborted && !connection.signal.aborted;
    this.set({ active: true, status: "running", message: resume ? "正在连接原生成任务…" : "已提交报告编制，正在读取实际进度…" });
    void streamRun({
      threadId: task.threadId, agentId: "ndt", signal: connection.signal,
      ...(resume ? { resume: { runId: task.runId!, cursor } } : {
        context: { project_id: this.project, ndt_mode: "report", output_language: "zh-CN", ndt_web_search_enabled: false },
      }),
      content: resume ? "" : `请调用报告专家更新成果中心里的当前检测报告（成果引用：${this.deliverable}）。先读取报告最新版本及其已关联的检测结果，再读取成果中心对应结果，沿用当前业务模板的章节、栏目和顺序，把已确认的业务数据填入适当章节，并保存新版本。不要用通用大纲替换已选模板。保留已确认事实，清理正文中的系统标识、原始 JSON 和工具过程；缺少业务信息时保留准确的业务缺口。本次只完成已关联结果的数据插入和正文清理，不要发起网络检索。保存仍需原有来源校验、审批及版本校验。`,
      onRunId: (runId) => { if (alive() && (!resume || runId === task.runId)) { this.task({ ...task, runId }); this.schedule(0); } },
      onText: () => { if (alive()) this.set({ message: "智能体正在编制报告，正文以保存版本为准。" }); },
      onAction: (action) => { if (alive()) this.set({ action }); },
      onExecution: (trace) => { if (alive()) this.set({ trace: mergeExecutionTrace(this.state.trace, trace) }); },
      onApprovals: (approvals) => {
        if (!alive() || (this.state.task?.runId && approvals.run_id !== this.state.task.runId)) return;
        this.task({ ...this.state.task!, runId: approvals.run_id });
        this.set({ approvals, ...(approvals.approvals.some((item) => item.state === "pending")
          ? { status: "waiting_approval", message: "报告编制正在等待你的授权。" } : {}) });
        this.schedule(0);
      },
    }).catch((error: unknown) => {
      if (alive()) {
        if (!resume && !this.state.task?.runId && submissionRejected(error))
          this.task({ ...task, submissionRejected: true });
        this.set({ message: `进度连接中断：${String(error)}。正在核对原任务状态。` });
      }
    }).finally(() => {
      if (this.connection === connection) {
        this.connection = null;
        this.retryStreamAt = Date.now() + this.streamDelay;
        this.streamDelay = Math.min(this.streamDelay * 2, 30000);
      }
      if (!this.controller.signal.aborted && this.state.task?.threadId === task.threadId
        && (!task.runId || this.state.task.runId === task.runId)) this.schedule(0);
    });
  }

  private schedule(delay = this.delay) {
    clearTimeout(this.timer);
    if (!this.controller.signal.aborted) this.timer = setTimeout(() => void this.refresh(), delay);
  }

  private async readProgress(task: ReportGenerationTask, run: RunRecord, readAnswer: boolean) {
    const signal = this.controller.signal;
    const page = await apiJson<{ data: ChatMessage[] }>(
      `/api/threads/${encodeURIComponent(task.threadId)}/runs/${encodeURIComponent(run.run_id)}/messages?limit=50`, { signal },
    );
    signal.throwIfAborted();
    if (this.state.task?.threadId !== task.threadId || this.state.task.runId !== run.run_id) return false;
    this.progressMessages = page.data.filter((item) => item.run_id === run.run_id);
    const messages = normalizeNdtMessages(page.data.filter((item) => item.run_id === run.run_id), [run]);
    const trace = messages.find((item) => item.execution)?.execution;
    const action = messages.flatMap((item) => item.actions ?? []).at(-1);
    const answer = readAnswer && !run.ndt_delivery ? messages.filter((item) => item.role === "assistant"
      && (!item.execution || hasCompleteExecutionAnswer(item.execution)))
      .map(messageAnswerText).filter((text) => text.trim()).at(-1) ?? "" : undefined;
    this.set({ ...(trace ? { trace: mergeExecutionTrace(this.state.trace, trace) } : {}),
      ...(action ? { action } : {}), ...(answer !== undefined ? { answer } : {}) });
    return trace?.reset === true;
  }

  async refresh() {
    if (this.checking || this.deliveryBusy || !this.state.task || this.controller.signal.aborted) return;
    this.checking = true;
    const signal = this.controller.signal;
    try {
      let task = this.state.task;
      if (!this.validated) {
        const thread = await apiJson<ThreadRecord>(`/api/threads/${encodeURIComponent(task.threadId)}`, { signal });
        signal.throwIfAborted();
        if (thread.thread_id !== task.threadId || thread.metadata?.project_id !== this.project || thread.metadata?.ndt_deliverable_id !== this.deliverable
          || thread.metadata?.ndt_mode !== "report") {
          this.set({ status: "unknown", active: false, message: "原生成会话与当前报告不匹配，请核对会话。" });
          return;
        }
        this.validated = true;
      }
      const listedRuns = await apiJson<GenerationRun[]>(`/api/threads/${encodeURIComponent(task.threadId)}/runs`, { signal });
      signal.throwIfAborted();
      const runs = listedRuns.filter((run) => run.thread_id === task.threadId);
      const run = task.runId ? runs.find((item) => item.run_id === task.runId) : runs.length === 1 ? runs[0] : undefined;
      if (!run) {
        if (!task.runId && task.submissionRejected && runs.length === 0 && !this.connection) {
          this.set({ status: "not_started", active: false, canStart: true, message: "任务提交被拒绝，已确认没有生成运行。修正问题后可重新开始。" });
          return;
        }
        this.set({ status: "unknown", active: false, message: "尚未确认生成运行。请核对原任务，避免重复提交。" });
        this.schedule();
        return;
      }
      task = { ...task, runId: run.run_id, submissionRejected: undefined };
      this.task(task);
      this.delay = 3000;
      const businessStatus = run.ndt_business_outcome?.status;
      const runVersion = JSON.stringify([run.status, businessStatus, run.updated_at ?? "", run.ndt_delivery]);
      if (this.observedRunVersion !== runVersion && this.finishedRun === run.run_id) {
        this.finishedRun = "";
        this.set({ answer: undefined, canStart: false });
      }
      this.observedRunVersion = runVersion;
      const deliveryPending = run.status === "success" && businessStatus !== undefined && businessStatus !== "completed";
      const endMessage = deliveryPending ? deliveryMessages[businessStatus] : terminalMessages.get(run.status);
      if (endMessage) {
        const recoverable = run.can_resume_delivery === true;
        const firstCheck = this.finishedRun !== run.run_id;
        if (firstCheck) this.set({ status: run.status, active: false, canStart: false, canResumeDelivery: false, approvals: null,
          message: endMessage + "正在核对正文版本…" });
        this.connection?.abort();
        this.connection = null;
        // A terminal run may beat the last stream event, or be restored after
        // reload. Read its durable reply instead of relying on the lost stream.
        let delivery: DeliveryCheck = this.checkedDelivery?.version === runVersion ? this.checkedDelivery.result
          : { state: "unknown", legacy: !run.ndt_delivery, receipt: run.ndt_delivery ?? undefined };
        if (delivery.state !== "persisted") {
          try {
            await this.readProgress(task, run, true);
          } catch {
            signal.throwIfAborted(); // A reply read failure must not erase a confirmed saved version.
            this.progressMessages = [];
          }
          try {
            delivery = await checkRunDelivery(run, this.progressMessages, signal);
            signal.throwIfAborted();
            if (this.state.task?.threadId !== task.threadId || this.state.task.runId !== run.run_id) return;
            if (delivery.answer !== undefined) this.set({ answer: delivery.answer });
          } catch { signal.throwIfAborted(); }
          this.checkedDelivery = { version: runVersion, result: delivery };
        }
        const replyPending = delivery.state !== "persisted";
        const endedAt = Date.now();
        this.set({
          trace: this.state.trace && { ...this.state.trace, entries: this.state.trace.entries.map((entry) =>
            unfinishedAtRunEnd(entry)
              ? { ...entry, status: "unconfirmed", ended_at: entry.ended_at ?? endedAt }
              : entry) },
          action: this.state.action && this.state.action.wait_reason !== "parameters" && ["running", "waiting"].includes(this.state.action.status)
            ? { ...this.state.action, status: "unconfirmed" } : this.state.action,
        });
        const newerReceipt = completedWrites(run.run_id, this.state.trace).some((ref) =>
          ref.deliverable_id === this.deliverable && ref.version > (this.confirmedVersion ?? task.baselineVersion));
        const previousVersion = this.confirmedVersion;
        let listAvailable = true;
        if (firstCheck || newerReceipt) {
          if (!recoverable || newerReceipt) {
            try {
              const versions = await apiJson<NdtDeliverableVersion[]>(`${deliverablePath(this.deliverable)}/versions`, { signal });
              signal.throwIfAborted();
              const found = generatedVersion(versions, task, this.deliverable, this.state.trace);
              if (found) this.confirmedVersion = found.version;
            } catch {
              signal.throwIfAborted();
              listAvailable = false;
            }
          }
          if (listAvailable) this.finishedRun = run.run_id;
        }
        const write = this.confirmedVersion ? `已核实本次写入的正文版本 ${this.confirmedVersion}。` : "尚未确认本次运行写入的正文版本。";
        const next = replyPending ? deliveryNotice(delivery) : recoverable ? "可以重试生成最终答复。" : !listAvailable ? "正在重新读取版本列表。"
          : this.confirmedVersion && !deliveryPending ? "请核对生成内容。" : "可在原任务查看交付与复核意见。";
        this.set({ status: replyPending ? "unknown" : run.status === "success" ? (this.confirmedVersion && !deliveryPending ? "updated" : "needs_attention") : run.status,
          active: false, canStart: !replyPending && !recoverable && listAvailable, canResumeDelivery: recoverable, approvals: null,
          message: (recoverable ? "报告编制停在答复环节。" : endMessage) + write + next });
        if (listAvailable && (firstCheck || this.confirmedVersion !== previousVersion)) this.updated();
        if (replyPending || recoverable || !listAvailable) this.schedule(this.deliveryDelay(run, delivery));
        return;
      }
      this.set({ status: run.status, active: true, canStart: false, canResumeDelivery: false, message: run.status === "waiting_approval"
        ? "报告编制正在等待你的授权。" : "报告编制运行中，正在同步实际进度…" });
      if (run.status === "waiting_approval" || run.pending_approval) {
        const approvals = await apiJson<RunApprovals>(this.approvalsPath(), { signal });
        signal.throwIfAborted();
        if (approvals.run_id !== run.run_id) throw new Error("审批记录与当前生成运行不匹配");
        this.set({ approvals });
        const pending = approvals.approvals.filter((item) => item.state === "pending")
          .sort((left, right) => left.approval_id.localeCompare(right.approval_id));
        const progressKey = JSON.stringify([run.run_id, pending.map((item) => [item.approval_id, item.revision])]);
        if (this.pausedProgressKey !== progressKey) {
          try {
            if (await this.readProgress(task, run, false)) this.pausedProgressKey = progressKey;
          } catch { signal.throwIfAborted(); }
        }
      } else {
        this.pausedProgressKey = "";
        this.set({ approvals: null });
        if (Date.now() >= this.retryStreamAt) this.connect(true);
      }
      this.schedule();
    } catch (error) {
      if (!this.validated && this.state.task?.submissionRejected && error instanceof ApiError && error.status === 404
        && error.message === `Thread ${this.state.task.threadId} not found`) {
        this.set({ status: "not_started", active: false, canStart: true, message: "任务提交被拒绝，已确认生成会话未建立。修正问题后可重新开始。" });
        return;
      }
      this.set({ status: "unknown", message: `运行状态暂未确认：${String(error)}。正在重新核对原任务。`, canStart: false });
      this.schedule();
      this.delay = Math.min(this.delay * 2, 30000);
    } finally { this.checking = false; }
  }

  private approvalsPath() {
    const task = this.state.task!;
    return `/api/threads/${encodeURIComponent(task.threadId)}/runs/${encodeURIComponent(task.runId!)}/approvals`;
  }

  async resumeDelivery() {
    const task = this.state.task;
    const signal = this.controller.signal;
    if (!task?.runId || !this.state.canResumeDelivery || this.deliveryBusy || this.checking || signal.aborted) return;
    this.deliveryBusy = true;
    this.finishedRun = "";
    this.progressMessages = [];
    this.deliveryDelay = createDeliveryBackoff();
    this.checkedDelivery = undefined;
    this.set({ canResumeDelivery: false, active: true, answer: undefined, message: "正在请求生成最终答复…" });
    try {
      const result = await resumeRunDelivery(task.threadId, task.runId, signal);
      signal.throwIfAborted();
      if (["pending", "running"].includes(result.status)) this.connect(true, result.cursor);
    } catch (error) {
      this.set({ message: `答复恢复状态尚未确认：${String(error)}。正在核对原任务。` });
    } finally {
      this.deliveryBusy = false;
      this.schedule(0);
    }
  }

  async decide(option: string, instruction: string, key: string, selected?: ExecutionApproval) {
    const approval = this.state.approvals?.approvals.find((item) => item.state === "pending" && (!selected ||
      item.approval_id === selected.approval_id && item.revision === selected.revision));
    if (selected && !approval) throw new Error("该授权申请已更新");
    if (!approval || !this.state.task?.runId || this.decisionBusy) return;
    this.decisionBusy = true;
    try {
      const signal = this.controller.signal;
      const result = await apiJson<{ status: string; cursor?: string | null }>(`${this.approvalsPath()}/${encodeURIComponent(approval.approval_id)}/decision`, {
        method: "POST", signal,
        body: jsonBody({ option_id: option, revision: approval.revision, idempotency_key: key, instruction }),
      });
      signal.throwIfAborted();
      const approvals = await apiJson<RunApprovals>(this.approvalsPath(), { signal });
      signal.throwIfAborted();
      this.set({ approvals });
      if (!approvals.approvals.some((item) => item.state === "pending") && ["pending", "running"].includes(result.status)) {
        this.connection?.abort();
        this.connection = null;
        this.connect(true, result.cursor);
      }
      this.schedule(0);
    } finally { this.decisionBusy = false; }
  }

  dispose() {
    this.controller.abort();
    this.connection?.abort();
    clearTimeout(this.timer);
  }
}
