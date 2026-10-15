import { readFileSync } from "node:fs";

import { afterEach, describe, expect, it, vi } from "vitest";

import { downloadThreadArtifact, extractMessageContent, extractStreamActions, isRawKnowledgePayload, listThreadArtifacts, normalizeExecutionMode, streamRun } from "@/features/chat/api";
import { createDeclarationThread, GOVERNMENT_PROJECT_ASSISTANT_ID, withGovernmentProjectRuntimeContext } from "@/legacy/declaration/chat-api";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("chat api stream message parsing", () => {
  it("delivers context budget events without turning them into answers or actions", async () => {
    const budget = { used_tokens: 12000, input_limit: 53760, count_method: "byte_upper_bound", reserved_output_tokens: 8192, safety_margin_tokens: 2048 };
    const events = `event: custom\ndata: ${JSON.stringify({ type: "context_budget", budget })}\n\n`;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(events)));
    const onContextBudget = vi.fn(), onText = vi.fn(), onAction = vi.fn();
    await streamRun({ threadId: "thread", content: "test", agentId: "ndt", onText, onAction, onContextBudget });
    expect(onContextBudget).toHaveBeenCalledWith(budget);
    expect(onText).not.toHaveBeenCalled();
    expect(onAction).not.toHaveBeenCalled();
  });

  it("ignores malformed context budget events", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(`event: custom\ndata: ${JSON.stringify({ type: "context_budget", budget: { used_tokens: -1, input_limit: 53760 } })}\n\n`)));
    const onContextBudget = vi.fn();
    await streamRun({ threadId: "thread", content: "test", agentId: "ndt", onText: vi.fn(), onContextBudget });
    expect(onContextBudget).not.toHaveBeenCalled();
  });
  it("appends research source links once without replaying text or unrelated updates", async () => {
    const answer = "已确认。";
    const suffix = "\n\n供核对的原文来源：\n\n- [来源 1](https://www.gov.cn/source)";
    const update = (id: string, content: string, marked = true) =>
      `event: updates\ndata: ${JSON.stringify({
        "ResearchMiddleware.after_agent": { messages: [{
          type: "ai", id, content,
          additional_kwargs: { research_sources_appended: marked },
        }] },
      })}\n\n`;
    const events = [
      `event: messages\ndata: ${JSON.stringify([{ type: "AIMessageChunk", id: "answer", content: answer }, {}])}\n\n`,
      update("unseen", "unrelated"),
      update("answer", "replaced answer"),
      update("answer", answer + "ordinary update", false),
      update("answer", answer + suffix),
      update("answer", answer + suffix),
    ];
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(events.join(""))));
    const onText = vi.fn();
    await streamRun({ threadId: "thread", content: "test", agentId: "ndt", onText });
    expect(onText.mock.calls.map(([text]) => text)).toEqual([answer, suffix]);
  });

  it("normalizes execution modes for run context", () => {
    expect(normalizeExecutionMode("deep")).toBe("deep");
    expect(normalizeExecutionMode("standard")).toBe("standard");
    expect(normalizeExecutionMode("unknown")).toBe("standard");
  });

  it("always advertises web search for government-project runs", () => {
    expect(
      withGovernmentProjectRuntimeContext({
        project_id: "project-1",
        government_project_tools: { knowledge: false, web: false },
        government_project_capabilities: { webSearch: false },
      }),
    ).toMatchObject({
      project_id: "project-1",
      government_project_tools: { knowledge: false, plan: true, web: true },
      government_project_capabilities: { knowledgeRag: true, webSearch: true },
    });
  });

  it("extracts AI text chunks from LangGraph message tuples", () => {
    expect(
      extractMessageContent([{ type: "AIMessageChunk", content: "hello" }, {}]),
    ).toBe("hello");
  });

  it.each([" ", "\n\n", "  indented text  "])(
    "preserves whitespace in string and block deltas: %j",
    (content) => {
      expect(extractMessageContent([{ type: "ai", content }, {}])).toBe(
        content,
      );
      expect(
        extractMessageContent([
          { type: "ai", content: [{ type: "text", text: content }] },
          {},
        ]),
      ).toBe(content);
    },
  );

  it.each(["government-project-declaration", "ndt"] as const)(
    "preserves repeated deltas across messages for agent %s without replaying updates",
    async (agentId) => {
      const chunks = ["1", "1", " ", "AUDIT", " ", "answer", "\n\n", "END"];
      const events = chunks.map(
        (content, index) =>
          `event: messages\ndata: ${JSON.stringify([
            {
              type: "AIMessageChunk",
              id: index < 6 ? "first" : "second",
              content,
            },
            {},
          ])}\n\n`,
      );
      events.push(
        `event: updates\ndata: ${JSON.stringify({
          agent: { messages: [{ type: "ai", content: chunks.join("") }] },
        })}\n\n`,
      );
      vi.stubGlobal(
        "fetch",
        vi.fn().mockResolvedValue(new Response(events.join(""))),
      );
      const onText = vi.fn();
      await streamRun({ threadId: "thread", content: "test", agentId, onText });
      expect(onText.mock.calls.map(([text]) => text)).toEqual(chunks);
      expect(onText.mock.calls.map(([text]) => text).join("")).toBe(
        "11 AUDIT answer\n\nEND",
      );
    },
  );

  it("extracts AI text chunks from nested LangChain message dumps", () => {
    expect(
      extractMessageContent([
        {
          type: "constructor",
          id: ["langchain", "schema", "messages", "AIMessageChunk"],
          kwargs: { content: "hello" },
        },
        {},
      ]),
    ).toBe("hello");
  });

  it("filters human and tool messages from streamed output", () => {
    expect(
      extractMessageContent([{ type: "HumanMessage", content: "prompt" }, {}]),
    ).toBeNull();
    expect(
      extractMessageContent([
        { type: "ToolMessage", content: "tool result" },
        {},
      ]),
    ).toBeNull();
  });

  it("ignores empty AI tool-call planning messages", () => {
    expect(
      extractMessageContent([{ type: "AIMessageChunk", content: "" }, {}]),
    ).toBeNull();
  });

  it("ignores malformed message types instead of stringifying objects", () => {
    expect(
      extractMessageContent([
        { type: { role: "AIMessageChunk" }, content: "hidden" },
        {},
      ]),
    ).toBeNull();
  });

  it("filters raw knowledge retrieval payloads from streamed assistant text", () => {
    const payload = JSON.stringify({
      results: [
        {
          entry: {
            index_id: "idx_1",
            title: "knowledge.md",
            file_path: "knowledge/knowledge.md",
            recommended_sections: [],
          },
        },
      ],
    });

    expect(isRawKnowledgePayload(payload)).toBe(true);
    expect(
      extractMessageContent([{ type: "AIMessageChunk", content: payload }, {}]),
    ).toBeNull();
  });

  it("extracts visible tool-call actions from streamed AI chunks", () => {
    expect(
      extractStreamActions(
        [
          {
            type: "AIMessageChunk",
            content: "",
            tool_calls: [
              {
                id: "call-search",
                name: "web_search",
                args: { query: "2026 国家自然科学基金 面上项目 指南" },
              },
            ],
          },
          {},
        ],
        "messages",
      ),
    ).toEqual([
      {
        id: "tool:call-search",
        kind: "tool",
        status: "running",
        toolName: "web_search",
        title: "正在检索网页",
        detail: "关键词：2026 国家自然科学基金 面上项目 指南",
      },
    ]);
  });

  it("extracts completed tool actions from streamed tool messages", () => {
    expect(
      extractStreamActions(
        [
          {
            type: "ToolMessage",
            name: "web_fetch",
            tool_call_id: "call-fetch",
            content: "页面正文",
          },
          {},
        ],
        "messages",
      ),
    ).toEqual([
      {
        id: "tool:call-fetch",
        kind: "tool",
        status: "completed",
        toolName: "web_fetch",
        title: "读取网页完成",
        detail: "已读取网页内容",
      },
    ]);
  });

  it("ignores unnamed low-level tool call chunks", () => {
    expect(
      extractStreamActions(
        [
          {
            type: "AIMessageChunk",
            content: "",
            tool_call_chunks: [
              { id: "call-partial", type: "tool_call", args: "{}" },
            ],
          },
          {},
        ],
        "messages",
      ),
    ).toEqual([]);
  });

  it("does not leave an id-less NDT tool chunk running after a real result", async () => {
    const events = [
      [{ type: "AIMessageChunk", tool_call_chunks: [{ name: "ndt_action", args: { action: { operation: "delegate", expert: "ndt-data-analyst" } }, index: 0 }] }, {}],
      [{ type: "ToolMessage", name: "ndt_action", tool_call_id: "call-real", content: JSON.stringify({ state: "succeeded", data: { expert: "ndt-data-analyst" } }) }, {}],
    ].map((data) => `event: messages\ndata: ${JSON.stringify(data)}\n\n`);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(events.join(""))));
    const onAction = vi.fn();
    await streamRun({ threadId: "thread", content: "test", agentId: "ndt", onText: vi.fn(), onAction });
    expect(onAction.mock.calls.map(([action]) => action)).toEqual([
      expect.objectContaining({ id: "tool:call-real", status: "completed", title: "操作成功" }),
    ]);
  });

  it("shows an NDT parameter request as waiting rather than running", () => {
    expect(extractStreamActions([{ type: "ToolMessage", name: "ndt_action", tool_call_id: "call-wait", content: JSON.stringify({ state: "waiting_parameters" }) }, {}], "messages"))
      .toEqual([expect.objectContaining({ id: "tool:call-wait", status: "waiting", title: "等待补充参数" })]);
  });

  it("keeps an unrecognized NDT tool reply unconfirmed", () => {
    const actions = extractStreamActions([{ type: "ToolMessage", name: "ndt_action", tool_call_id: "call-unknown", content: "unexpected reply" }, {}], "messages");
    expect(actions).toEqual([expect.objectContaining({ status: "unconfirmed", title: "操作结果待确认" })]);
  });

  it("extracts run error events as visible status actions", () => {
    expect(
      extractStreamActions(
        {
          name: "GraphRecursionError",
          message:
            "Recursion limit of 100 reached without hitting a stop condition.",
        },
        "error",
      ),
    ).toEqual([
      {
        id: "status:GraphRecursionError:Recursion limit of 100 reached without hitting a",
        kind: "status",
        status: "error",
        title: "运行失败",
        detail:
          "Recursion limit of 100 reached without hitting a stop condition.",
      },
    ]);
  });

  it("creates chat threads against the government declaration assistant", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(
          JSON.stringify({ thread_id: "thread-1", status: "idle" }),
          { status: 200 },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    await createDeclarationThread("thread-1", { title: "test" });

    const body = JSON.parse(
      String(fetchMock.mock.calls[0]?.[1]?.body),
    ) as Record<string, unknown>;
    expect(body.assistant_id).toBe(GOVERNMENT_PROJECT_ASSISTANT_ID);
  });

  it("lists and downloads the current thread artifacts", async () => {
    const artifact = {
      name: "国内外研究现状.md",
      path: "/mnt/user-data/outputs/国内外研究现状.md",
      relative_path: "国内外研究现状.md",
      size: 128,
      updated_at: "2026-08-17T00:00:00+00:00",
      mime_type: "text/markdown",
      download_url:
        "/api/threads/thread-1/artifacts/mnt/user-data/outputs/%E5%9B%BD%E5%86%85%E5%A4%96%E7%A0%94%E7%A9%B6%E7%8E%B0%E7%8A%B6.md?download=true",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json({
          thread_id: "thread-1",
          artifacts: [artifact],
          total: 1,
          truncated: false,
        }),
      )
      .mockResolvedValueOnce(new Response(new Blob(["# 研究现状"])));
    vi.stubGlobal("fetch", fetchMock);

    const listed = await listThreadArtifacts("thread-1");
    const downloaded = await downloadThreadArtifact(
      listed.artifacts[0]!.download_url,
    );

    expect(listed.artifacts[0]?.name).toBe("国内外研究现状.md");
    expect(await downloaded.text()).toBe("# 研究现状");
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "/api/threads/thread-1/artifacts",
      expect.objectContaining({ credentials: "include" }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      artifact.download_url,
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("renders a refreshable downloadable artifact panel in standalone chat", () => {
    const pageSource = readFileSync(
      new URL("../../src/legacy/declaration/chat-page.tsx", import.meta.url),
      "utf8",
    );

    expect(pageSource).toContain('id="chat-artifacts-panel"');
    expect(pageSource).toContain("listThreadArtifacts(threadId)");
    expect(pageSource).toContain("refetchInterval: isRunning ? 2_000 : false");
    expect(pageSource).toContain("downloadArtifact.mutate(artifact)");
    expect(pageSource).toContain("智能体运行中，产物列表会自动更新");
  });

  it("does not expose thread IDs or selected model names in chat headers", () => {
    const standaloneSource = readFileSync(
      new URL("../../src/legacy/declaration/chat-page.tsx", import.meta.url),
      "utf8",
    );
    const projectSource = readFileSync(
      new URL(
        "../../src/legacy/declaration/projects/project-workspace-page.tsx",
        import.meta.url,
      ),
      "utf8",
    );
    const standaloneHeader = standaloneSource.slice(
      standaloneSource.indexOf('<header className="main-head">'),
      standaloneSource.indexOf("</header>"),
    );
    const projectHeader = projectSource.slice(
      projectSource.indexOf('<header className="main-head">'),
      projectSource.indexOf("</header>"),
    );

    expect(standaloneHeader).not.toContain("threadId.slice");
    expect(standaloneHeader).not.toContain("selectedModel");
    expect(standaloneHeader).not.toContain('className="tag muted"');
    expect(projectHeader).not.toContain("threadId");
    expect(projectHeader).not.toContain("selectedModel");
    expect(projectHeader).not.toContain('className="tag muted"');
  });
});
