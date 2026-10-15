import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ChatMessage, RunRecord } from "@/features/chat/api";
import { mergeNdtHistory } from "@/features/ndt/history";
import * as messages from "@/features/ndt/messages";
import { createNdtLiveHistory, createTextFrameBuffer } from "@/features/ndt/stream-rendering";

let frames: Map<number, FrameRequestCallback>;
function paint() {
  const pending = [...frames.values()];
  frames.clear();
  pending.forEach((callback) => callback(0));
}
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  frames = new Map();
  let id = 0;
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frames.set(++id, callback);
    return id;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => frames.delete(id));
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("NDT stream paint buffer", () => {
  it("publishes one ordered batch without dropping repeated or whitespace chunks", () => {
    const publish = vi.fn();
    const output = createTextFrameBuffer(new AbortController().signal, publish);
    const chunks = ["检测", "检测", " ", "\n", "", "🧪", "\ud83e", "\uddea"];
    chunks.forEach(output.push);
    expect(frames.size).toBe(1);
    expect(publish).not.toHaveBeenCalled();
    paint();
    expect(publish).toHaveBeenCalledExactlyOnceWith(chunks.join(""),
      chunks.reduce((bytes, text) => bytes + new TextEncoder().encode(text).length, 0));
    vi.advanceTimersByTime(100);
    expect(publish).toHaveBeenCalledTimes(1);
    output.dispose();
  });
  it("flushes the final suffix immediately even when no animation frame fires", () => {
    const publish = vi.fn();
    const output = createTextFrameBuffer(new AbortController().signal, publish);
    output.push("正文");
    output.push("\n\n来源：[标准](https://example.com/standard)");
    output.flush();
    output.dispose();
    expect(publish).toHaveBeenCalledTimes(1);
    expect(publish.mock.calls[0]?.[0]).toBe("正文\n\n来源：[标准](https://example.com/standard)");
    paint();
    vi.runAllTimers();
    expect(publish).toHaveBeenCalledTimes(1);
  });
  it("publishes background-tab output on the timer and cancels the stalled frame", () => {
    const publish = vi.fn();
    const output = createTextFrameBuffer(new AbortController().signal, publish);
    output.push("后台回答");
    vi.advanceTimersByTime(99);
    expect(publish).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(publish).toHaveBeenCalledExactlyOnceWith("后台回答", 12);
    expect(frames.size).toBe(0);
    output.dispose();
  });
  it("drops scheduled and late chunks after the conversation scope is aborted", () => {
    const controller = new AbortController();
    const publish = vi.fn();
    const output = createTextFrameBuffer(controller.signal, publish);
    output.push("上一范围");
    controller.abort();
    output.push("迟到正文");
    output.flush();
    paint();
    vi.runAllTimers();
    expect(publish).not.toHaveBeenCalled();
    expect(frames.size).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
  });
  it("retains accepted text and UTF-8 bytes when stop flushes before cancellation", () => {
    const controller = new AbortController();
    const publish = vi.fn();
    const output = createTextFrameBuffer(controller.signal, publish);
    const chunks = ["检测", "检测", " \n", "尾块"];
    chunks.forEach(output.push);
    output.flush();
    controller.abort();
    output.push("迟到内容");
    paint();
    vi.runAllTimers();
    expect(publish).toHaveBeenCalledExactlyOnceWith(chunks.join(""),
      chunks.reduce((bytes, chunk) => bytes + new TextEncoder().encode(chunk).length, 0));
    expect(frames.size).toBe(0);
  });
  it("keeps text/tool/checkpoint ordering and counts only text after the budget reset", () => {
    let content = "";
    let bytes = 0;
    const output = createTextFrameBuffer(new AbortController().signal, (text, count) => {
      content += text;
      bytes += count;
    });
    output.push("准备分析");
    output.flush(); // A running tool clears the preceding assistant prose.
    content = "";
    output.push("工具后的回答");
    output.flush(); // A context checkpoint resets the already-accounted bytes.
    bytes = 0;
    output.push(" \n尾块");
    paint();
    expect(content).toBe("工具后的回答 \n尾块");
    expect(bytes).toBe(new TextEncoder().encode(" \n尾块").length);
    output.dispose();
  });
});

describe("recovered NDT history cache", () => {
  it("reuses rows for tokens and invalidates on pages, runs, or joined run changes", () => {
    const normalize = vi.spyOn(messages, "normalizeNdtMessages");
    const history: ChatMessage[] = [
      { id: "old", seq: 10, type: "human", content: "历史问题", run_id: "old-run" },
      { id: "question", seq: 11, type: "human", content: "当前问题", run_id: "active" },
      { id: "answer", seq: 12, type: "ai", content: "持久化部分", run_id: "active" },
    ];
    const runs: RunRecord[] = [{ run_id: "active", thread_id: "thread", status: "running" }];
    const saved = createNdtLiveHistory();
    const first = saved(history, runs, "active");
    expect(first.map((item) => item.id)).toEqual(["old", "question"]);
    expect(saved(history, runs, "active")).toBe(first);
    expect(normalize).toHaveBeenCalledTimes(1);
    const older = mergeNdtHistory(history, [
      { id: "earlier", seq: 9, type: "ai", content: "更早回答", run_id: "old-run" },
    ]);
    expect(saved(older, runs, "active").map((item) => item.id))
      .toEqual(["earlier", "old", "question"]);
    saved(older, [{ ...runs[0]!, status: "success" }], "active");
    saved(older, runs, "other-run");
    expect(normalize).toHaveBeenCalledTimes(4);
    expect(saved(older, runs, "other-run").at(-1)?.content).toBe("持久化部分");
  });
  it("refreshes historical tool states when a run terminates without a tool result", () => {
    const history: ChatMessage[] = [{
      id: "tool", seq: 3, type: "ai", run_id: "older",
      content: { type: "ai", tool_calls: [{ id: "call", name: "ndt_action", args: { action: { operation: "project" } } }] },
    }];
    const saved = createNdtLiveHistory();
    const running = saved(history, [{ run_id: "older", thread_id: "thread", status: "running" }], "active");
    expect(running[0]?.actions?.[0]?.status).toBe("running");
    const ended = saved(history, [{ run_id: "older", thread_id: "thread", status: "interrupted" }], "active");
    expect(ended[0]?.actions?.[0]?.status).toBe("unconfirmed");
  });
  it("batches a 1000-token workload while normalizing unchanged history once", () => {
    const normalize = vi.spyOn(messages, "normalizeNdtMessages");
    const history: ChatMessage[] = Array.from({ length: 100 }, (_, index) => ({
      id: `history-${index}`, seq: index, run_id: index < 98 ? "old" : "active",
      type: index % 2 ? "ai" : "human", content: `消息 ${index}`,
    }));
    const chunks = Array.from({ length: 1000 }, (_, index) => index % 3 ? "检测" : " \n");
    const saved = createNdtLiveHistory();
    const runs: RunRecord[] = [];
    let content = "";
    let updates = 0;
    const output = createTextFrameBuffer(new AbortController().signal, (text) => {
      content += text;
      saved(history, runs, "active");
      updates += 1;
    });
    const started = performance.now();
    chunks.forEach((chunk, index) => {
      output.push(chunk);
      if (index % 10 === 9) paint();
    });
    output.flush();
    output.dispose();
    console.log("NDT_STREAM_AFTER", JSON.stringify({ updates, normalizations: normalize.mock.calls.length,
      normalizedRows: 99, elapsedMs: performance.now() - started, contentLength: content.length }));
    expect(content).toBe(chunks.join(""));
    expect(updates).toBe(100);
    expect(normalize).toHaveBeenCalledTimes(1);
  });
});
