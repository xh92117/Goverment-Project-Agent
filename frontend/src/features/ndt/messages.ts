import {
  extractStreamActions,
  isWorkerMessage,
  type ChatMessage,
  type RunRecord,
  type RunApprovals,
  type StreamAction,
} from "@/features/chat/api";
import { hasCompleteExecutionAnswer, mergeExecutionTrace, parseExecutionTrace, unfinishedAtRunEnd, type ExecutionEntry, type ExecutionTrace } from "@/features/chat/execution-trace";
import {
  normalizeMessages,
  type LocalMessage,
} from "@/features/chat/message-utils";

import { splitDocumentMessage } from "./document-message";
import { isDeliveryMessage } from "./run-delivery";

/** Reflect committed decisions even while another expert still holds the run paused. */
export function withApprovalDecisions(messages: LocalMessage[], approvals: RunApprovals | null): LocalMessage[] {
  if (!approvals) return messages;
  const rows = new Map(approvals.approvals.map((row) => [`approval:${row.approval_id}`, row]));
  return messages.map((message) => {
    if (message.execution?.run_id !== approvals.run_id) return message;
    return { ...message, execution: { ...message.execution, entries: message.execution.entries.map((entry) => {
      const row = rows.get(entry.id);
      if (!row || entry.status !== "waiting" || row.state === "pending") return entry;
      const choice = row.decision?.option_id;
      let status: ExecutionEntry["status"] = "unconfirmed";
      if (row.state === "cancelled") status = "cancelled";
      else if (row.state === "decided") status = choice === "stop" || choice === "decline" ? "cancelled" : "completed";
      const decisions: Record<string, string> = {
        once: "已授权本次操作", phase: "已授权本阶段继续", adjust: "已选择调整策略或范围", stop: "已选择停止执行",
      };
      const states = { cancelled: "审批已取消", decided: "已确认", stale: "原申请已失效" };
      let detail = states[row.state];
      if (row.state === "decided") {
        detail = decisions[choice ?? ""] ?? states.decided;
        if (row.decision?.actor === "lead") detail = choice === "decline" ? "主智能体已退回额度申请" : "主智能体已批准工具额度";
      }
      return { ...entry, status, detail };
    }) } };
  });
}

export function visibleNdtAnswer(content: string, userPrompt?: string) {
  const parsed = splitDocumentMessage(content);
  if (parsed.documents.length) {
    const status = parsed.documents.some((document) => !document.complete)
      ? "正在编写正文…"
      : "正文已生成，可通过「查看正文」预览。";
    content = [parsed.chat.trim(), status].filter(Boolean).join("\n\n");
  }
  if (/成果\s*ID|内容哈希|content_hash|存储状态/i.test(userPrompt ?? ""))
    return content;
  return content
    .split(/\n\s*\n/)
    .filter(
      (block) => !/^\s*成果\s*ID\s*[:：]/.test(block.replace(/\*\*/g, "")),
    )
    .join("\n\n")
    .trim();
}

/** Restore tool events from real persisted messages, including waits and failures. */
export function normalizeNdtMessages(
  data: { messages?: ChatMessage[] } | ChatMessage[] | undefined,
  runs: RunRecord[] = [],
) {
  const raw = (Array.isArray(data) ? data : (data?.messages ?? [])).filter((message) => !isWorkerMessage(message.metadata));
  const result: LocalMessage[] = [];
  const executions = new Map<string, ExecutionTrace>();
  const byRun = new Map(runs.map((run) => [run.run_id, run]));
  const delivered = new Map<string, RunRecord>();
  for (const item of raw) {
    const run = item.run_id ? byRun.get(item.run_id) : undefined;
    if (run && isDeliveryMessage(item, run)) delivered.set(run.run_id, run);
  }
  for (const item of raw) {
    if (item.event_type !== "execution.trace") continue;
    const execution = parseExecutionTrace(item.content);
    if (execution && (!item.run_id || item.run_id === execution.run_id))
      executions.set(execution.run_id, mergeExecutionTrace(executions.get(execution.run_id), execution));
  }
  // A resumed run can still contain an older complete trace answer. The pinned
  // durable AI message is authoritative; keep the trace's process, not its reply.
  for (const [run, execution] of executions) {
    if (delivered.has(run)) executions.set(run, { ...execution,
      entries: execution.entries.filter((entry) => entry.kind !== "answer" || entry.actor_id !== "lead") });
  }
  const completeAnswers = new Set([...executions.values()].filter(hasCompleteExecutionAnswer).map((execution) => execution.run_id));
  const terminalRuns = new Set(
    runs
      .filter((run) =>
        ["success", "error", "timeout", "interrupted"].includes(run.status),
      )
      .map((run) => run.run_id),
  );
  let turn = 0;
  const turnRuns = new Map<number, Set<string>>();
  const history = raw.map((item) => {
    let message = normalizeMessages([item])[0];
    if (message?.role === "user") {
      turn++;
      const entry = item.content && typeof item.content === "object" && !Array.isArray(item.content)
        ? item.content as { additional_kwargs?: Record<string, unknown> }
        : undefined;
      const labels = item.additional_kwargs?.ndt_attachment_labels ?? entry?.additional_kwargs?.ndt_attachment_labels;
      if (Array.isArray(labels)) {
        const attachmentLabels = labels.filter((label): label is string => typeof label === "string" && !!label.trim());
        if (attachmentLabels.length) message = { ...message, attachmentLabels };
      }
    }
    if (item.run_id) {
      const ids = turnRuns.get(turn) ?? new Set<string>();
      ids.add(item.run_id);
      turnRuns.set(turn, ids);
    }
    return { item, message, turn };
  });
  // A tool-call ID belongs to a run. For older events without a run ID,
  // inherit an unambiguous run from the same turn, or keep them local to that turn.
  const groups = new Map<string, { latest: Map<string, StreamAction>; attached: Set<string>; pending: StreamAction[]; last: number }>();
  const scoped = history.map(({ item, message, turn }, index) => {
    const ids = turnRuns.get(turn);
    const run = item.run_id ?? (ids?.size === 1 ? ids.values().next().value : undefined);
    const key = run ? `run:${run}` : `turn:${turn}`;
    const group = groups.get(key) ?? { latest: new Map<string, StreamAction>(), attached: new Set<string>(), pending: [], last: index };
    groups.set(key, group);
    const actions = item.event_type === "execution.trace" ? [] : extractStreamActions(item).filter((a) => a.kind === "tool");
    for (const action of actions) {
      if (action.status === "running" && group.latest.has(action.id)) continue;
      group.latest.set(action.id, action.status === "running" && run && terminalRuns.has(run)
        ? { ...action, status: "unconfirmed", title: "工具结果未确认", detail: "本次运行已结束，但未找到对应的工具返回记录。" }
        : action);
    }
    group.last = index;
    return { item, message, run, group, actions };
  });
  const displayed = new Set<string>();
  for (const [index, { item, message, run, group, actions }] of scoped.entries()) {
    if (item.event_type === "execution.trace") {
      const snapshot = parseExecutionTrace(item.content);
      const execution = snapshot && (!item.run_id || item.run_id === snapshot.run_id) ? executions.get(snapshot.run_id) : undefined;
      if (execution && !displayed.has(execution.run_id)) {
        displayed.add(execution.run_id);
        const entries = execution.entries.map((entry) => {
          const receipt = entry.actor_id === "lead" && entry.kind === "tool" && entry.tool_call_id
            ? groups.get(`run:${execution.run_id}`)?.latest.get(`tool:${entry.tool_call_id}`) : undefined;
          if (entry.status === "unconfirmed" && receipt?.status === "no_results" && receipt.toolName === entry.title)
            return { ...entry, status: receipt.status };
          return terminalRuns.has(execution.run_id) && unfinishedAtRunEnd(entry) ? { ...entry, status: "unconfirmed" as const } : entry;
        });
        result.push({ id: `execution-${item.seq ?? index}`, role: "assistant", content: "", execution: { ...execution, entries } });
      }
    } else {
      for (const action of run && completeAnswers.has(run) ? [] : actions) {
        if (group.attached.has(action.id)) continue;
        group.attached.add(action.id);
        group.pending.push(group.latest.get(action.id)!);
      }
      const id = item.id ?? `history-${item.seq ?? index}`;
      if (message?.role === "user") result.push({ ...message, id });
      else if (message && !(run && completeAnswers.has(run))
        && (!run || !delivered.has(run) || isDeliveryMessage(item, delivered.get(run)!))) {
        result.push({ ...message, id, actions: group.pending.splice(0) });
      }
    }
    if (index === group.last && group.pending.length) {
      result.push({ id: `trace-${index}`, role: "assistant", content: "", actions: group.pending.splice(0) });
    }
  }
  return result;
}
