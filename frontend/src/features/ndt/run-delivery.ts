import { isWorkerMessage, readRunDelivery, type ChatMessage, type NdtDelivery, type RunRecord } from "@/features/chat/api";
import { executionText, hasCompleteExecutionAnswer, parseExecutionTrace } from "@/features/chat/execution-trace";
import { normalizeMessages } from "@/features/chat/message-utils";

export interface DeliveryCheck {
  state: "pending" | "persisted" | "unknown";
  legacy: boolean;
  receipt?: NdtDelivery;
  message?: ChatMessage;
  answer?: string;
}

function messageBody(message: ChatMessage): Record<string, unknown> {
  return message.content && typeof message.content === "object" && !Array.isArray(message.content)
    ? message.content as Record<string, unknown> : { ...message };
}

/** The receipt identifies the AI message, not the event-store row's ID. */
export function isDeliveryMessage(message: ChatMessage, run: RunRecord) {
  const receipt = run.ndt_delivery;
  const body = messageBody(message);
  return receipt?.protocol_version === 1 && receipt.state === "persisted"
    && message.run_id === run.run_id && !isWorkerMessage(message.metadata)
    && typeof receipt.final_message_id === "string" && receipt.final_message_id.length > 0
    && body.id === receipt.final_message_id && Number.isSafeInteger(receipt.final_message_seq)
    && message.seq === receipt.final_message_seq
    && (body.type === "ai" || body.role === "assistant")
    && normalizeMessages([message])[0]?.role === "assistant";
}

/** Old runs have no final-message contract; keep their saved answer usable. */
function legacyDelivery(run: RunRecord, messages: ChatMessage[]): DeliveryCheck {
  const own = messages.filter((message) => message.run_id === run.run_id && !isWorkerMessage(message.metadata));
  for (const message of [...own].reverse()) {
    const body = messageBody(message);
    if ((body.type !== "ai" && body.role !== "assistant") || (Array.isArray(body.tool_calls) && body.tool_calls.length)) continue;
    const answer = normalizeMessages([message])[0]?.content;
    if (answer?.trim()) return { state: "persisted", legacy: true, message, answer };
  }
  for (const message of [...own].reverse()) {
    const trace = message.event_type === "execution.trace" ? parseExecutionTrace(message.content) : undefined;
    if (trace?.run_id === run.run_id && hasCompleteExecutionAnswer(trace))
      return { state: "persisted", legacy: true, answer: executionText(trace) };
  }
  return { state: "unknown", legacy: true };
}

export async function checkRunDelivery(run: RunRecord, messages: ChatMessage[], signal: AbortSignal): Promise<DeliveryCheck> {
  if (!run.ndt_delivery) return legacyDelivery(run, messages);
  const unknown: DeliveryCheck = { state: "unknown", legacy: false, receipt: run.ndt_delivery };
  if (run.ndt_delivery.protocol_version !== 1) return unknown;
  const response = await readRunDelivery(run.thread_id, run.run_id, signal);
  signal.throwIfAborted();
  const receipt = response.ndt_delivery;
  if (response.run_id !== run.run_id || receipt?.protocol_version !== 1
    || !Number.isSafeInteger(receipt.revision) || receipt.revision < 1 || receipt.revision < run.ndt_delivery.revision) return unknown;
  const result: DeliveryCheck = { state: receipt.state, legacy: false, receipt };
  if (receipt.state !== "persisted") return { ...result, state: receipt.state === "pending" ? "pending" : "unknown" };
  const message = response.message;
  if (!message || !isDeliveryMessage(message, { ...run, ndt_delivery: receipt })
    || !/^[a-f0-9]{64}$/.test(receipt.content_hash ?? "")) return { ...result, state: "unknown" };
  const answer = normalizeMessages([message])[0]?.content;
  if (!answer?.trim()) return { ...result, state: "unknown" };
  // The authenticated delivery endpoint verifies the stored body hash before
  // returning this pair. WebCrypto is unavailable on supported intranet HTTP.
  return { ...result, message, answer };
}

export function deliveryNotice(delivery: DeliveryCheck) {
  return delivery.state === "pending" ? "正在核对最终答复，稍后自动更新。"
    : "最终答复尚未确认保存，正在重新核对原任务。";
}

/** Successful but unchanged reads back off too; there is no retry-count cutoff. */
export function createDeliveryBackoff() {
  let previous = "";
  let delay = 3000;
  return (run: RunRecord, delivery: DeliveryCheck) => {
    const key = JSON.stringify([run.run_id, run.status, delivery.receipt]);
    delay = key === previous ? Math.min(delay * 2, 30000) : 3000;
    previous = key;
    return delay;
  };
}
