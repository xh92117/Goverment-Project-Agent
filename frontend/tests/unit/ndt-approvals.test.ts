import { afterEach, expect, it, vi } from "vitest";

import { extractStreamActions, streamRun } from "@/features/chat/api";
afterEach(() => vi.unstubAllGlobals());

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
