import type { ChatMessage, RunRecord } from "@/features/chat/api";
import { normalizeMessages, type LocalMessage } from "@/features/chat/message-utils";

import { normalizeNdtMessages } from "./messages";

/** One pending paint, with a timer for tabs where animation frames are paused. */
export function createTextFrameBuffer(
  signal: AbortSignal,
  publish: (text: string, bytes: number) => void,
) {
  let chunks: string[] = [];
  let bytes = 0;
  let frame: number | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let disposed = false;
  const encoder = new TextEncoder();

  function cancelScheduled() {
    if (frame !== undefined) cancelAnimationFrame(frame);
    if (timer !== undefined) clearTimeout(timer);
    frame = undefined;
    timer = undefined;
  }
  function flush() {
    cancelScheduled();
    if (disposed || signal.aborted || !chunks.length) return;
    const text = chunks.join("");
    const count = bytes;
    chunks = [];
    bytes = 0;
    publish(text, count);
  }
  function dispose() {
    disposed = true;
    cancelScheduled();
    chunks = [];
    bytes = 0;
    signal.removeEventListener("abort", dispose);
  }
  signal.addEventListener("abort", dispose, { once: true });
  return {
    push: (chunk: string) => {
      if (disposed || signal.aborted) return;
      chunks.push(chunk);
      bytes += encoder.encode(chunk).length;
      if (frame !== undefined) return;
      frame = requestAnimationFrame(flush);
      timer = setTimeout(flush, 100);
    },
    flush,
    dispose,
  };
}

/** Journals are replaced on merge; token updates can reuse their normalized rows. */
export function createNdtLiveHistory() {
  let previousData: ChatMessage[] | undefined;
  let previousRuns: RunRecord[] | undefined;
  let previousRunId: string | undefined;
  let saved: LocalMessage[] = [];
  return (data: ChatMessage[], runs: RunRecord[], runId: string) => {
    if (data !== previousData || runs !== previousRuns || runId !== previousRunId) {
      saved = normalizeNdtMessages(data.filter((item) =>
        item.run_id !== runId || normalizeMessages([item])[0]?.role === "user",
      ), runs);
      previousData = data;
      previousRuns = runs;
      previousRunId = runId;
    }
    return saved;
  };
}
