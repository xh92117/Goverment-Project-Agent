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
  let pending: StreamAction[] = [];
  for (const [index, item] of raw.entries()) {
    const actions = extractStreamActions(item).filter(
      (action) => action.kind === "tool",
    );
    for (const action of actions)
      pending = [...pending.filter((old) => old.id !== action.id), action];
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
      result.push({ ...message, id: item.id ?? `history-${index}` });
    } else if (message) {
      result.push({
        ...message,
        id: item.id ?? `history-${index}`,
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
