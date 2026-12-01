import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";

import { cancelRun, extractStreamActions, streamRun, type ExecutionApproval } from "@/features/chat/api";
import { ApprovalDialog } from "@/features/ndt/approval-dialog";
afterEach(() => vi.unstubAllGlobals());

it("shows the queued action, its target and the counts for each decision", () => {
  const stage: ExecutionApproval = { approval_id: "a", phase_id: "reader", revision: 1, state: "pending", kind: "stage",
    reason: "工具额度用完", operation: "继续当前任务", summary: "核对补充资料", resources: ["本次项目"],
    queued_calls: [{ operation: "read_file", targets: ["notes.txt"] }], tools: ["read_file"], preview: "",
    budget: { used_tool_calls: 8, phase_tool_calls: 8 }, options: [
      { id: "once", label: "仅允许下一步", description: "执行 1 次，随后汇总。" },
      { id: "phase", label: "允许本阶段继续", description: "" },
    ] };
  const markup = (approval: ExecutionApproval) => renderToStaticMarkup(createElement(ApprovalDialog,
    { approval, count: 1, onDecision: vi.fn() }));
  expect(markup(stage)).toContain("读取文件 · notes.txt");
  expect(markup(stage)).toContain("本次项目");
  expect(markup(stage)).toContain("本阶段已用 8 / 8 次");
  expect(markup(stage)).toContain("再执行 8 次");
  expect(markup(stage)).toContain("执行 1 次");
  expect(markup(stage)).not.toContain("<dialog");
  expect(markup(stage)).not.toContain('checked=""');
  expect(markup({ ...stage, kind: "budget", queued_calls: undefined, budget: { requested_calls: { web_fetch: 2 } } }))
    .toContain("读取网页 2 次");
});

it("delivers approval SSE without converting waiting into completion", async () => {
  const approvals = { run_id: "same-run", status: "waiting_approval", approvals: [{ approval_id: "a", state: "pending" }] };
  const fetch = vi.fn().mockResolvedValue(new Response(`event: approval\ndata: ${JSON.stringify(approvals)}\n\n`));
  vi.stubGlobal("fetch", fetch);
  const onApprovals = vi.fn();
  await streamRun({ threadId: "thread", agentId: "ndt", content: "query", onText: vi.fn(), onApprovals });
  expect(onApprovals).toHaveBeenCalledWith(approvals);
  expect(extractStreamActions({ type: "tool", name: "ndt_action", tool_call_id: "paused", content: JSON.stringify({ state: "waiting_approval" }) })[0]?.status).toBe("waiting");
});

it("joins the original run with its continuation cursor and sends no new user message", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response('event: messages\ndata: [{"type":"AIMessageChunk","content":"continued"},{}]\n\n'));
  vi.stubGlobal("fetch", fetch);
  const onText = vi.fn();
  await streamRun({ threadId: "thread", agentId: "ndt", content: "", resume: { runId: "same-run", cursor: "123-7" }, onText });
  expect(String(fetch.mock.calls[0]?.[0])).toContain("/runs/same-run/stream");
  expect(fetch.mock.calls[0]?.[1]).not.toHaveProperty("body");
  expect(new Headers(fetch.mock.calls[0]?.[1]?.headers).get("Last-Event-ID")).toBe("123-7");
  expect(onText).toHaveBeenCalledWith("continued");
});

it("accepts an empty 202 cancellation response from the gateway", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 202 }));
  vi.stubGlobal("fetch", fetch);
  await expect(cancelRun("thread", "run")).resolves.toBeUndefined();
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/threads/thread/runs/run/cancel"),
    expect.objectContaining({ method: "POST" }));
});
