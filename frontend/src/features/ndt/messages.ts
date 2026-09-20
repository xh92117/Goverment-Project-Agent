import {
  extractStreamActions,
  type ChatMessage,
  type RunRecord,
  type StreamAction,
} from "@/features/chat/api";
import {
  normalizeMessages,
  type LocalMessage,
} from "@/features/chat/message-utils";

export function visibleNdtAnswer(content: string, userPrompt?: string) {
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
  const raw = Array.isArray(data) ? data : (data?.messages ?? []);
  const result: LocalMessage[] = [];
  const latest = new Map<string, StreamAction>();
  const terminalRuns = new Set(
    runs
      .filter((run) =>
        ["success", "error", "timeout", "interrupted"].includes(run.status),
      )
      .map((run) => run.run_id),
  );
  for (const item of raw)
    for (const action of extractStreamActions(item)) {
      if (action.kind !== "tool") continue;
      latest.set(
        action.id,
        action.status === "running" &&
          item.run_id &&
          terminalRuns.has(item.run_id)
          ? {
              ...action,
              status: "unconfirmed",
              title: "工具结果未确认",
              detail: "本次运行已结束，但未找到对应的工具返回记录。",
            }
          : action,
      );
    }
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
        content: actions.some((action) => action.status === "running")
          ? ""
          : message.content,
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
