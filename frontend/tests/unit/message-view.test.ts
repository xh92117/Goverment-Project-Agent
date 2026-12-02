import { readFileSync } from "node:fs";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { buildTurns } from "@/features/chat/message-turns";
import type { LocalMessage } from "@/features/chat/message-utils";
import { MessageList } from "@/features/chat/message-view";

describe("message turns", () => {
  it("collapses regenerated answers into the original user turn", () => {
    const turns = buildTurns([
      { id: "user-1", role: "user", content: "Please explain tunnel lining detection." },
      { id: "assistant-1", role: "assistant", content: "Old answer." },
      { id: "user-2", role: "user", content: "Please explain tunnel lining detection." },
      { id: "assistant-2", role: "assistant", content: "New answer." },
    ]);

    expect(turns).toHaveLength(1);
    expect(turns[0]?.user?.id).toBe("user-1");
    expect(turns[0]?.assistantIds).toEqual(["assistant-2"]);
    expect(turns[0]?.assistant?.content).toBe("New answer.");
  });

  it("keeps NDT actions compact while preserving the legacy order and expansion", () => {
    const action = { id: "tool", kind: "tool" as const, title: "读取证据", status: "running" as const };
    const message: LocalMessage = { id: "answer", role: "assistant", content: "当前结论", actions: [action] };
    const live = renderToStaticMarkup(createElement(MessageList, { messages: [message], isRunning: true }));
    const compact = renderToStaticMarkup(createElement(MessageList, { messages: [message], isRunning: true, ndtPresentation: true }));
    const settled = renderToStaticMarkup(createElement(MessageList, {
      messages: [{ ...message, actions: [{ ...action, status: "completed" }] }],
    }));

    expect(live).toContain('<details class="stream-action-panel" open="">');
    expect(live.indexOf("工具调用过程")).toBeLessThan(live.indexOf("当前结论"));
    expect(compact).toContain('<details class="stream-action-panel">');
    expect(compact).toContain("1 个进行中");
    expect(settled).toContain('<details class="stream-action-panel">');
    expect(settled.indexOf("当前结论")).toBeLessThan(settled.indexOf("工具调用过程"));
  });

  it("routes assistant markdown through the shared renderer with streaming state", () => {
    const source = readFileSync(
      new URL("../../src/features/chat/message-view.tsx", import.meta.url),
      "utf8",
    );

    expect(source).toContain('import { MarkdownRenderer } from "@/features/chat/markdown-renderer"');
    expect(source.replace(/\s+/g, " ")).toContain("<MarkdownRenderer content={assistant.content} isStreaming={isStreaming} onCopied={onCopied} />");
    expect(source).toContain('["msg", "ai", isStreaming && "streaming"]');
  });

  it("shows the user label only in the avatar", () => {
    const source = readFileSync(
      new URL("../../src/features/chat/message-view.tsx", import.meta.url),
      "utf8",
    );

    expect(source).toContain('<div className="msg-avatar">我</div>');
    expect(source).not.toContain('<div className="msg-name">我</div>');
  });
});
