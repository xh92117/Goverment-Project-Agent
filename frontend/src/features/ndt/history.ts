import type { ChatMessage } from "@/features/chat/api";
import { apiJson } from "@/shared/api/client";

export const HISTORY_PAGE_SIZE = 50;

export async function loadNdtHistoryPage(
  thread: string,
  signal: AbortSignal,
  cursor: { before?: number; after?: number } = {},
) {
  const query = new URLSearchParams({ limit: String(HISTORY_PAGE_SIZE) });
  if (cursor.before !== undefined)
    query.set("before_seq", String(cursor.before));
  if (cursor.after !== undefined) query.set("after_seq", String(cursor.after));
  const data = await apiJson<ChatMessage[] | { messages?: ChatMessage[] }>(
    `/api/threads/${encodeURIComponent(thread)}/messages?${query}`,
    { signal },
  );
  return Array.isArray(data) ? data : (data.messages ?? []);
}

/** Persisted seq is stable across pages, runs, and overlapping polls. */
export function mergeNdtHistory(
  current: ChatMessage[],
  incoming: ChatMessage[],
) {
  const messages = new Map<string, ChatMessage>();
  for (const item of [...current, ...incoming]) {
    const key =
      item.seq !== undefined
        ? `seq:${item.seq}`
        : (item.id ?? JSON.stringify(item));
    messages.set(key, item);
  }
  return [...messages.values()].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
}
