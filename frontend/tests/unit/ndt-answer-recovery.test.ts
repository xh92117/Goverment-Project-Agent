import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { buildTurns } from "@/features/chat/message-turns";
import type { LocalMessage } from "@/features/chat/message-utils";
import { MessageList } from "@/features/chat/message-view";
import { messageAnswerText } from "@/features/ndt/document-message";
import { normalizeNdtMessages } from "@/features/ndt/messages";

vi.mock("streamdown", () => ({ defaultRemarkPlugins: {}, Streamdown: ({ children }: { children: ReactNode }) => createElement("div", null, children) }));

const execution = { type: "execution_trace" as const, version: 1 as const, run_id: "run", revision: 1, reset: true, entries: [
  { id: "tool", kind: "tool" as const, actor_id: "lead", actor_label: "主智能体", order: 0, title: "整理检索进度", status: "error" as const, started_at: 1 },
] };

describe("final answers alongside execution history", () => {
  it.each(["unconfirmed", "running", "completed"] as const)("shows and exports persisted delivery instead of an incomplete %s trace", (status) => {
    const trace = { ...execution, entries: [...execution.entries, {
      id: "answer", kind: "answer" as const, actor_id: "lead", actor_label: "主智能体", order: 1,
      title: "回答", status, started_at: 1, text: "正在处理", truncated: status === "completed",
    }] };
    const messages = normalizeNdtMessages([
      { role: "user", content: "生成报告", run_id: "run" },
      { event_type: "execution.trace", content: trace, run_id: "run" },
      { type: "ai", content: "来源尚待核定，未保存正文。", run_id: "run" },
    ]);
    const answer = buildTurns(messages)[0]!.assistant!;
    expect(answer.content).toBe("来源尚待核定，未保存正文。");
    expect(messageAnswerText(answer)).toBe(answer.content);
    const html = renderToStaticMarkup(createElement(MessageList, { messages }));
    expect(html).toContain(answer.content);
    expect(html).not.toContain("正在处理");
    expect(html).toContain("整理检索进度");
  });
  it("keeps partial live trace text visible when no fallback exists", () => {
    const messages: LocalMessage[] = [{ id: "live", role: "assistant", content: "", execution: { ...execution, entries: [{
      id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1,
      title: "回答", status: "running", started_at: 1, text: "正在生成的正文",
    }] } }];
    const html = renderToStaticMarkup(createElement(MessageList, { messages, isRunning: true }));
    expect(html).toContain("正在生成的正文");
  });
  it("renders a persisted safe answer even when the trace only contains failed tools", () => {
    const messages = normalizeNdtMessages([
      { role: "user", content: "已开启", run_id: "run" },
      { event_type: "execution.trace", content: execution, run_id: "run" },
      { event_type: "llm.ai.response", content: { type: "ai", content: "网页研究尚未完成语义复核。" }, run_id: "run" },
    ]);
    const html = renderToStaticMarkup(createElement(MessageList, { messages }));
    expect(html).toContain("网页研究尚未完成语义复核。");
    expect(html).toContain("整理检索进度");
  });
  it("does not expose a raw answer when a completed gated trace answer exists", () => {
    const trace = { ...execution, entries: [...execution.entries, {
      id: "answer", kind: "answer" as const, actor_id: "lead", actor_label: "主智能体", order: 1, title: "回答", status: "completed" as const, started_at: 1, text: "安全缺口说明",
    }] };
    const html = renderToStaticMarkup(createElement(MessageList, { messages: [
      { id: "m", role: "assistant", content: "不可显示的旧结论", execution: trace },
    ] }));
    expect(html).toContain("安全缺口说明");
    expect(html).not.toContain("不可显示的旧结论");
  });
  it("keeps document actions after the answer and tolerates empty trace answers", () => {
    const messages: LocalMessage[] = [{ id: "m", role: "assistant", content: "实际正文已就绪", execution: { ...execution, entries: [
      ...execution.entries, { id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1, title: "回答", status: "completed", started_at: 1, text: "" },
    ] } }];
    expect(buildTurns(messages)[0]?.assistant?.content).toBe("实际正文已就绪");
    const html = renderToStaticMarkup(createElement(MessageList, { messages, renderAssistantFooter: () => createElement("button", null, "查看正文") }));
    expect(html.indexOf("查看正文")).toBeGreaterThan(html.indexOf("实际正文已就绪"));
  });
});

describe("NDT answer presentation", () => {
  it("keeps one trusted answer below a completed disclosure and above its actions", () => {
    const messages: LocalMessage[] = [{ id: "m", role: "assistant", content: "不可显示的旧结论", execution: {
      ...execution, entries: [
        ...execution.entries,
        { id: "answer-1", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1, title: "回答", status: "completed", started_at: 1, text: "初步核验" },
        { id: "tool-2", kind: "tool", actor_id: "expert", actor_label: "资料专家", order: 2, title: "复核来源", status: "completed", started_at: 1 },
        { id: "draft", kind: "answer", actor_id: "expert", actor_label: "资料专家", order: 3, title: "回答", status: "completed", started_at: 1, text: "不可展示的专家草稿" },
        { id: "answer-2", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 4, title: "回答", status: "completed", started_at: 1, text: "可交付结论" },
      ],
    } }];
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages, ndtPresentation: true,
      renderAssistantFooter: () => createElement("button", null, "查看正文"),
    }));
    expect(html).toContain('data-response-phase="settled"');
    expect(html).toMatch(/<details[^>]*data-ndt-trace=""[^>]*>/);
    expect(html).not.toMatch(/<details[^>]*\bopen=""/);
    expect(html.match(/data-ndt-answer/g)).toHaveLength(1);
    expect(html.match(/初步核验/g)).toHaveLength(1);
    expect(html.match(/可交付结论/g)).toHaveLength(1);
    expect(html).not.toContain("不可显示的旧结论");
    expect(html).not.toContain("不可展示的专家草稿");
    expect(html.indexOf("复核来源")).toBeLessThan(html.indexOf("初步核验"));
    expect(html.indexOf("查看正文")).toBeGreaterThan(html.indexOf("可交付结论"));
    expect(html.indexOf("回答操作")).toBeGreaterThan(html.indexOf("查看正文"));
  });

  it("uses an active cursor for available text and removes it during authorization", () => {
    const messages: LocalMessage[] = [{ id: "m", role: "assistant", content: "", execution: {
      ...execution, entries: [{ id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1,
        title: "回答", status: "running", started_at: 1, text: "正在生成的正文" }],
    } }];
    const props = { messages, ndtPresentation: true, isRunning: true };
    const live = renderToStaticMarkup(createElement(MessageList, props));
    expect(live).toContain('data-response-phase="streaming"');
    expect(live).toContain('class="stream-cursor"');
    expect(live).toContain("正在生成的正文");

    const waiting = renderToStaticMarkup(createElement(MessageList, { ...props, awaitingApproval: true }));
    expect(waiting).toContain('data-response-phase="waiting"');
    expect(waiting).toContain("等待授权");
    expect(waiting).toContain("正在生成的正文");
    expect(waiting).not.toContain('class="stream-cursor"');
  });

  it("keeps a long running trace collapsed before the first answer", () => {
    const messages: LocalMessage[] = [{ id: "m", role: "assistant", content: "", execution: {
      ...execution, entries: Array.from({ length: 12 }, (_, order) => ({
        ...execution.entries[0]!, id: `tool-${order}`, order, status: "running",
      })),
    } }];
    const html = renderToStaticMarkup(createElement(MessageList, { messages, ndtPresentation: true, isRunning: true }));
    expect(html).toContain('data-response-phase="working"');
    expect(html).toContain("正在调用工具");
    expect(html).toContain("执行中 · 12 步");
    expect(html).not.toMatch(/<details[^>]*\bopen=""/);
    expect(html).not.toContain('class="stream-cursor"');
  });

  it.each([
    ["completed", "已完成 1 步推理与工具调用 (0.9s)"],
    ["unconfirmed", "执行结束 · 结果未确认"],
    ["error", "执行结束 · 部分步骤失败"],
  ] as const)("summarizes %s tool work while the lead model streams the answer", (status, summary) => {
    const lead = { actor_id: "lead", actor_label: "主智能体" };
    const messages: LocalMessage[] = [{ id: "m", role: "assistant", content: "正在交付正文", execution: {
      ...execution,
      entries: [
        { ...execution.entries[0]!, title: "search_public_standards", status, started_at: 100, ended_at: 1000 },
        { ...lead, id: "model", kind: "model", title: "生成回复", status: "running", order: 1, started_at: 1000 },
        { ...lead, id: "answer", kind: "answer", title: "回答", status: "running", order: 2, started_at: 1200, text: "正在交付正文" },
      ],
    } }];
    const html = renderToStaticMarkup(createElement(MessageList, { messages, ndtPresentation: true, isRunning: true }));
    expect(html).toContain('data-response-phase="streaming"');
    expect(html).toContain(summary);
    expect(html).toContain("检索公共标准");
    expect(html).toContain("生成回复");
    expect(html).not.toMatch(/<details[^>]*\bopen=""/);
    expect(html.includes('data-complete="true"')).toBe(status === "completed");
  });
});
