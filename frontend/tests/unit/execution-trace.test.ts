import { afterEach, describe, expect, it, vi } from "vitest";

import { extractStreamActions, streamRun, toolLabel, type ChatMessage, type RunApprovals } from "@/features/chat/api";
import { executionText, groupExecutionEntries, mergeExecutionTrace, parseExecutionTrace, type ExecutionEntry, type ExecutionTrace } from "@/features/chat/execution-trace";
import { buildTurns } from "@/features/chat/message-turns";
import { normalizeNdtMessages, withApprovalDecisions } from "@/features/ndt/messages";
import { ApiError } from "@/shared/api/client";

const trace = (revision: number, text: string, reset = false): ExecutionTrace => ({
  type: "execution_trace", version: 1, run_id: "r", revision, reset,
  entries: [{ id: "answer", order: 1, kind: "answer", actor_id: "lead", actor_label: "主智能体", title: "回答", status: "completed", started_at: 1, text }],
});
afterEach(() => vi.unstubAllGlobals());

describe("execution trace", () => {
  it("shows flat and historical NDT assignments without displaying draft content", () => {
    const call = (name: string, args: unknown) => extractStreamActions({
      type: "ai", tool_calls: [{ id: "dispatch", name, args }],
    })[0];
    const job = { role: "资料核对员", task: "核对编号" };
    expect(call("delegate_temporary", job)?.detail).toBe("资料核对员：核对编号");
    expect(call("ndt_action", { action: { operation: "delegate_temporary", ...job } })?.detail)
      .toBe("资料核对员：核对编号");
    expect(call("delegate_expert", JSON.stringify({ expert: "ndt-report-writer", task: "起草" }))?.detail)
      .toBe("报告专家：起草");
    expect(call("create_plan", { nodes: [{}, {}] })?.detail).toBe("2 个任务节点");
    expect(call("inspect_plan", { node_id: "verify" })?.detail).toBe("节点 verify");
    expect(call("resume_plan", { expected_revision: 2 })?.detail).toBe("计划修订 2");
    expect(call("create_draft", { draft: { title: "检测方案", content: "内部原文" } })?.detail).toBe("检测方案");
    expect(toolLabel("get_analysis_result")).toBe("读取分析结果");
    expect(extractStreamActions({ type: "tool", name: "publish_result", tool_call_id: "publish",
      content: JSON.stringify({ state: "waiting_approval" }) })[0])
      .toMatchObject({ status: "waiting", wait_reason: "approval", title: "发布分析结果等待处理" });
  });

  it("distinguishes confirmed zero, unknown and failed receipts, including old message envelopes", () => {
    const result = (content: unknown, fields = {}) => extractStreamActions({ type: "tool", name: "web_search", tool_call_id: "q", content, ...fields })[0];
    expect(result("redacted", { result_status: "no_results" })?.title).toContain("0 条结果");
    expect(result([{ type: "text", text: '{"status":"ok","results":[]}' }])?.status).toBe("no_results");
    expect(result('{"status":"pending","results":[]}')?.status).toBe("unconfirmed");
    expect(result('{"status":"ok","results":[]}', { status: "error" })?.status).toBe("error");
    expect(result({ status: "ok", content: "Error: a phrase quoted by the document" })?.status).toBe("completed");
    expect(result({ status: "rejected", error: "服务拒绝了读取" })?.detail).toBe("服务拒绝了读取");
  });

  it("recovers a historical zero only from the same run, actor and tool", () => {
    const entry: ExecutionEntry = { id: "t", order: 0, kind: "tool", actor_id: "lead", actor_label: "主智能体",
      tool_call_id: "q", title: "web_search", status: "unconfirmed", started_at: 1 };
    const snapshot = { ...trace(1, "总计"), entries: [entry, { ...entry, id: "child", actor_id: "expert" }, ...trace(1, "总计").entries] };
    const receipt = (run_id: string, name: string): ChatMessage => ({ event_type: "llm.tool.result", run_id,
      content: { type: "tool", name, tool_call_id: "q", content: '{"status":"ok","results":[]}' } });
    const statuses = (message: ChatMessage) => normalizeNdtMessages([
      { event_type: "execution.trace", content: snapshot, run_id: "r" }, message,
    ])[0]?.execution?.entries.slice(0, 2).map((e) => e.status);
    expect(statuses(receipt("other", "web_search"))).toEqual(["unconfirmed", "unconfirmed"]);
    expect(statuses(receipt("r", "other_tool"))).toEqual(["unconfirmed", "unconfirmed"]);
    expect(statuses(receipt("r", "web_search"))).toEqual(["no_results", "unconfirmed"]);
  });

  it.each([true, false])("keeps reused call IDs in their own turns, with explicit run IDs %s", (withRuns) => {
    const turn = (id: string, body: string): ChatMessage[] => {
      const scope = withRuns ? { run_id: id } : {};
      return [
        { ...scope, type: "human", content: "核对运行" },
        { ...scope, event_type: "llm.tool.call", content: { type: "ai", tool_calls: [{ id: "again", name: "web_fetch" }] } },
        { ...scope, event_type: "llm.tool.result", content: { type: "tool", name: "web_fetch", tool_call_id: "again", content: body } },
        { ...scope, type: "ai", id, content: "回答" },
      ];
    };
    const a = turn("a", "first page"), b = turn("b", "Fetch blocked: outside the scope.");
    const rows = withRuns ? [a[0]!, a[1]!, b[0]!, b[1]!, a[2]!, b[2]!, b[3]!, a[3]!] : [...a, ...b];
    const answers = normalizeNdtMessages(rows);
    expect(answers.find((row) => row.id === "a")?.actions?.map((s) => s.status)).toEqual(["completed"]);
    expect(answers.find((row) => row.id === "b")?.actions?.map((s) => s.status)).toEqual(["error"]);
  });
  it("reads legacy snapshots as status and shows only the lead answer", () => {
    const snapshot = trace(1, "已验收并交付");
    const draft = { ...snapshot.entries[0]!, id: "old", actor_id: "child", kind: "model" as const,
      reasoning: "私有推理", detail: "未审错误摘要", text: "子结论" };
    const safe = parseExecutionTrace({ ...snapshot, entries: [...snapshot.entries, draft] })!;
    expect(executionText(safe)).toBe("已验收并交付");
    expect(safe.entries[1]).toMatchObject({ id: "old", status: "completed" });
    expect(JSON.stringify(safe)).not.toMatch(/私有推理|未审错误摘要|子结论/);
  });
  it("nests each expert under its own lead call and numbers repeated expert assignments", () => {
    const row = (fields: Partial<ExecutionEntry>): ExecutionEntry => ({ ...trace(1, "").entries[0]!, ...fields });
    const assignment = (id: string, actor: string, parent: string) => row({ id, kind: "task", actor_id: actor,
      actor_label: "标准专家", title: "标准专家", parent_id: parent });
    const first = assignment("first-task", "expert-a", "delegate-a");
    const second = assignment("second-task", "expert-b", "delegate-b");
    const callA = row({ id: "call-a", kind: "tool", tool_call_id: "delegate-a" });
    const callB = row({ id: "call-b", kind: "tool", tool_call_id: "delegate-b" });
    const child = row({ id: "read-b", kind: "tool", actor_id: "expert-b", parent_id: "delegate-b" });
    const unmatched = row({ id: "unmatched", kind: "tool", actor_id: "expert-b", parent_id: "delegate-a" });
    const grouped = groupExecutionEntries([callA, first, callB, second, child, unmatched]);
    expect(grouped.roots).toEqual([callA, callB, unmatched]);
    expect(grouped.children.get(callA.id)).toEqual([first]);
    expect(grouped.children.get(callB.id)).toEqual([second]);
    expect(grouped.children.get(second.id)).toEqual([child]);
    expect([...grouped.taskNumbers.values()]).toEqual([1, 2]);
  });

  it("preserves an explicit HTTP rejection so submission recovery can classify it", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "提交参数无效" }), { status: 422 })));
    const request = streamRun({ threadId: "t", agentId: "ndt", content: "生成报告", onText: vi.fn() });
    await expect(request).rejects.toBeInstanceOf(ApiError);
    await expect(request).rejects.toMatchObject({ status: 422, message: "提交参数无效" });
  });
  it("scopes committed approval feedback to its run and leaves actual write results untouched", () => {
    const paused = trace(3, "");
    paused.entries = ["once", "stop", "write"].map((id, order) => ({
      id: id === "write" ? "tool:write" : `approval:${id}`, order, kind: "tool", actor_id: id,
      actor_label: "专家", title: "保存草稿", status: "waiting", started_at: 1,
    }));
    const rows: RunApprovals = { run_id: "r", approvals: ["once", "stop"].map((id) => ({
      approval_id: id, phase_id: id, revision: 1, state: "decided", reason: "", summary: "",
      operation: "保存草稿", resources: [], preview: "", options: [], decision: { option_id: id as "once" | "stop" },
    })) };
    const messages = [{ id: "message", role: "assistant" as const, content: "", execution: paused }];
    const display = withApprovalDecisions(messages, rows)[0]!.execution!;
    expect(display.entries.map((entry) => entry.status)).toEqual(["completed", "cancelled", "waiting"]);
    expect(withApprovalDecisions(messages, { ...rows, run_id: "other" })[0]).toBe(messages[0]);
    expect(withApprovalDecisions(messages, null)).toBe(messages);
    expect(paused.entries.every((entry) => entry.status === "waiting")).toBe(true);
  });
  it("names fixed expert operations and does not restore terminal runs as still awaiting approval", () => {
    expect(toolLabel("ndt:draft_create")).toBe("保存新草稿");
    expect(toolLabel("ndt:draft_read")).toBe("读取草稿正文");
    const waiting = trace(1, "");
    waiting.entries[0] = { ...waiting.entries[0]!, kind: "tool", status: "waiting", title: "审批：保存草稿" };
    const restored = normalizeNdtMessages([{event_type: "execution.trace", content: waiting}], [{run_id: "r", thread_id: "t", status: "success"}]);
    expect(restored[0]?.execution?.entries[0]?.status).toBe("unconfirmed");
    expect(parseExecutionTrace(waiting)).not.toBeNull();
  });
  it("replaces reconnect snapshots, ignores older deltas and preserves repeated text", () => {
    const snapshot = trace(8, "查 查\n完整", true);
    const state = mergeExecutionTrace(trace(1, "查"), snapshot);
    expect(mergeExecutionTrace(state, trace(3, "旧的"))).toBe(state);
    expect(executionText(state)).toBe("查 查\n完整");
    expect(parseExecutionTrace({ ...snapshot, version: 9 })).toBeNull();
    expect(parseExecutionTrace({ ...snapshot, entries: [{ ...snapshot.entries[0], reasoning: {} }] })).toBeNull();
  });

  it("restores one timeline from overlapping journal records without duplicating the answer", () => {
    const messages = normalizeNdtMessages([
      { type: "human", content: "查天气", seq: 1 },
      { event_type: "execution.trace", content: trace(1, "查"), seq: 2 },
      { type: "ai", content: "查 查\n完整", seq: 3 },
      { event_type: "execution.trace", content: trace(8, "查 查\n完整", true), seq: 4 },
    ]);
    const answer = buildTurns(messages)[0]?.assistant;
    expect(answer?.content).toBe("查 查\n完整");
    expect(answer?.execution?.entries).toHaveLength(1);
  });

  it("coalesces paginated run snapshots before marking missing results and hides duplicate legacy output", () => {
    const first = trace(1, "");
    first.entries = [{ ...first.entries[0]!, id: "tool", kind: "tool", status: "running" }];
    const completed = trace(4, "完整回答", true);
    completed.entries.unshift({ ...first.entries[0]!, status: "completed", ended_at: 2 });
    const messages = normalizeNdtMessages([
      { event_type: "execution.trace", run_id: "r", content: first, seq: 2 },
      { type: "ai", run_id: "r", content: "准备检索", seq: 3 },
      { event_type: "execution.trace", run_id: "r", content: completed, seq: 4 },
      { event_type: "execution.trace", run_id: "r", content: first, seq: 5 },
      { type: "ai", run_id: "r", content: "完整回答", seq: 6 },
      { type: "human", run_id: "next", content: "下一问", seq: 7 },
      { type: "ai", run_id: "legacy", content: "旧版回答", seq: 8 },
    ], [{ run_id: "r", thread_id: "t", status: "success" }]);
    expect(messages).toHaveLength(3);
    expect(messages[0]?.execution?.revision).toBe(4);
    expect(messages[0]?.execution?.entries.every((entry) => entry.status === "completed")).toBe(true);
    expect(buildTurns(messages)[0]?.assistant?.content).toBe("完整回答");
    expect(messages.slice(1).map((message) => message.content)).toEqual(["下一问", "旧版回答"]);
  });

  it("preserves legacy text when a trace has no complete answer and rejects mismatched run envelopes", () => {
    const partial = trace(2, "前段");
    partial.entries[0]!.truncated = true;
    const messages = normalizeNdtMessages([
      { type: "human", run_id: "r", content: "问题" },
      { event_type: "execution.trace", run_id: "r", content: partial },
      { type: "ai", run_id: "r", content: "前段和完整后文" },
      { event_type: "execution.trace", run_id: "wrong", content: trace(10, "错误绑定") },
    ]);
    expect(messages.map((message) => message.content)).toContain("前段和完整后文");
    expect(messages.filter((message) => message.execution)).toHaveLength(1);
    expect(messages[0]?.role).toBe("user");
  });

  it("decodes split UTF-8/CRLF snapshots and keeps legacy messages and approvals compatible", async () => {
    const frames = [
      `event: custom\r\ndata: ${JSON.stringify(trace(8, "查 查", true))}\r\n\r\n`,
      `event: custom\r\ndata: ${JSON.stringify(trace(1, "旧的"))}\r\n\r\n`,
      `event: messages\r\ndata: ${JSON.stringify([{ type: "ai", content: "正文" }, {}])}\r\n\r\n`,
      `event: approval\r\ndata: ${JSON.stringify({ run_id: "r", approvals: [] })}\r\n\r\n`,
    ].join("");
    const bytes = new TextEncoder().encode(frames);
    const fetch = vi.fn().mockResolvedValue(new Response(new ReadableStream({ start(controller) {
      for (let i = 0; i < bytes.length; i++) controller.enqueue(bytes.slice(i, i + 1));
      controller.close();
    } })));
    vi.stubGlobal("fetch", fetch);
    const onExecution = vi.fn(), onText = vi.fn(), onAction = vi.fn(), onApprovals = vi.fn();
    await streamRun({ threadId: "t", agentId: "ndt", content: "", resume: { runId: "r" }, onExecution, onText, onAction, onApprovals });
    expect(onExecution).toHaveBeenCalledTimes(1);
    expect(onExecution.mock.calls[0]?.[0].entries[0].text).toBe("查 查");
    expect(onText).toHaveBeenCalledWith("正文");
    expect(onApprovals).toHaveBeenCalledTimes(1);
    expect(onAction).not.toHaveBeenCalled();
    expect(fetch.mock.calls[0]?.[1].headers.get("X-NDT-Execution-Stream")).toBe("1");
  });
});
