import {
  extractStreamActions,
  type ChatMessage,
  type StreamAction,
} from "@/features/chat/api";
import {
  normalizeMessages,
  type LocalMessage,
} from "@/features/chat/message-utils";

/** Restore tool events from real persisted messages, including waits and failures. */
export function normalizeNdtMessages(
  data: { messages?: ChatMessage[] } | ChatMessage[] | undefined,
) {
  const raw = Array.isArray(data) ? data : (data?.messages ?? []);
  const result: LocalMessage[] = [];
  const latest = new Map<string, StreamAction>();
  for (const item of raw)
    for (const action of extractStreamActions(item))
      if (action.kind === "tool") latest.set(action.id, action);
  const attached = new Set<string>();
  let pending: StreamAction[] = [];
  for (const [index, item] of raw.entries()) {
    const actions = extractStreamActions(item).filter(
      (action) => action.kind === "tool",
    );
    for (const action of actions) {
      if (attached.has(action.id)) continue;
      attached.add(action.id);
      pending.push(latest.get(action.id)!);
    }
    const message = normalizeMessages([item])[0];
    if (message?.role === "user") {
      if (pending.length)
        result.push({
          id: `trace-${index}`,
          role: "assistant",
          content: "",
          actions: pending,
        });
      pending = [];
      result.push({
        ...message,
        id: item.id ?? `history-${item.seq ?? index}`,
      });
    } else if (message) {
      result.push({
        ...message,
        id: item.id ?? `history-${item.seq ?? index}`,
        actions: pending,
      });
      pending = [];
    }
  }
  if (pending.length)
    result.push({
      id: "trace-last",
      role: "assistant",
      content: "",
      actions: pending,
    });
  return result;
}
