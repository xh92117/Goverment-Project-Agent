import { describe, expect, it } from "vitest";

import { normalizeMessages } from "@/features/chat/message-utils";
import { normalizeNdtMessages, visibleNdtAnswer } from "@/features/ndt/messages";

describe("normalizeMessages", () => {
  it("keeps chat messages and hides tool payloads from history", () => {
    const messages = normalizeMessages({
      messages: [
        { type: "human", content: "帮我检索指南", seq: 1 },
        { type: "tool", content: "Knowledge index search found 10 records", seq: 2 },
        { type: "ai", content: "已为你整理政策要点。", seq: 3 },
        {
          type: "ai",
          content:
            '{"results":[{"entry":{"index_id":"idx_1","file_path":"guide.docx","summary":"raw"}}]}',
          seq: 4,
        },
      ],
    });

    expect(messages).toEqual([
      { id: "seq-1", role: "user", content: "帮我检索指南" },
      { id: "seq-3", role: "assistant", content: "已为你整理政策要点。" },
    ]);
  });
});

describe("normalizeNdtMessages", () => {
  it("keeps tool-call narration out of the answer and hides artifact metadata", () => {
    const messages = normalizeNdtMessages([
      { type: "human", content: "写报告" },
      { type: "ai", content: "I'll delegate the report draft.", tool_calls: [{ id: "call-1", name: "ndt_action", args: {} }] },
      { type: "tool", name: "ndt_action", tool_call_id: "call-1", content: JSON.stringify({ state: "succeeded" }) },
      { type: "ai", content: "## 报告草稿已生成\n\n**成果 ID：** abc（kind=report, content_hash def）\n\n**报告结构**\n\n1. 项目概况" },
    ] as Parameters<typeof normalizeNdtMessages>[0]);
    expect(messages.some((message) => message.content.includes("I'll delegate"))).toBe(false);
    expect(visibleNdtAnswer(messages.at(-1)!.content)).toBe("## 报告草稿已生成\n\n**报告结构**\n\n1. 项目概况");
    expect(visibleNdtAnswer(messages.at(-1)!.content, "请给出成果 ID")).toContain("成果 ID");
    expect(messages.flatMap((message) => message.actions ?? [])[0]?.status).toBe("completed");
  });
  it("does not restore an id-less tool chunk as a still-running child agent", () => {
    const messages = normalizeNdtMessages([
      { type: "human", content: "分析数据", seq: 1 },
      { type: "ai", content: "", tool_call_chunks: [{ name: "ndt_action", index: 0, args: "{}" }], seq: 2 },
      { type: "tool", name: "ndt_action", tool_call_id: "call-real", content: JSON.stringify({ state: "succeeded", data: { expert: "ndt-data-analyst" } }), seq: 3 },
      { type: "ai", content: "分析完成", seq: 4 },
    ] as Parameters<typeof normalizeNdtMessages>[0]);
    expect(messages.find((message) => message.content === "分析完成")?.actions)
      .toEqual([expect.objectContaining({ id: "tool:call-real", status: "completed" })]);
  });

  it("closes a call without a result when its persisted run has ended", () => {
    const raw = [
      { type: "human", content: "分析数据", run_id: "run-1", seq: 1 },
      { type: "ai", content: "", run_id: "run-1", tool_calls: [{ id: "call-1", name: "ndt_action", args: { action: { operation: "delegate" } } }], seq: 2 },
      { type: "ai", content: "请告知如何继续。", run_id: "run-1", seq: 3 },
    ] as Parameters<typeof normalizeNdtMessages>[0];
    const completed = normalizeNdtMessages(raw, [{ run_id: "run-1", thread_id: "thread", status: "success" }]);
    expect(completed.flatMap((message) => message.actions ?? [])).toEqual([
      expect.objectContaining({ id: "tool:call-1", status: "unconfirmed", title: "工具结果未确认" }),
    ]);
    const active = normalizeNdtMessages(raw, [{ run_id: "run-1", thread_id: "thread", status: "running" }]);
    expect(active.flatMap((message) => message.actions ?? [])[0]?.status).toBe("running");
  });

  it("preserves the actual tool result after a run ends", () => {
    const raw = [
      { type: "ai", content: "", run_id: "run-1", tool_calls: [{ id: "call-1", name: "ndt_action", args: {} }], seq: 1 },
      { type: "tool", name: "ndt_action", run_id: "run-1", tool_call_id: "call-1", content: JSON.stringify({ state: "succeeded" }), seq: 2 },
      { type: "ai", content: "已完成", run_id: "run-1", seq: 3 },
    ] as Parameters<typeof normalizeNdtMessages>[0];
    const messages = normalizeNdtMessages(raw, [{ run_id: "run-1", thread_id: "thread", status: "success" }]);
    expect(messages.flatMap((message) => message.actions ?? [])[0]?.status).toBe("completed");
  });
});
