import { afterEach, describe, expect, it, vi } from "vitest";

import { extractStreamActions, streamRun } from "@/features/chat/api";
import { normalizeNdtMessages } from "@/features/ndt/messages";
import {
  cancelAnalysis,
  createCandidate,
  exportDraft,
  ndtKey,
  type Analysis,
} from "@/features/ndt/workbench-api";

afterEach(() => vi.unstubAllGlobals());

describe("NDT workbench contracts", () => {
  it("restores the specialist name with its completed operation", () => {
    const actions = extractStreamActions({
      type: "tool",
      name: "ndt_action",
      tool_call_id: "expert",
      content: JSON.stringify({
        state: "succeeded",
        data: { expert: "ndt-plan-engineer", answer: "草稿" },
      }),
    });
    expect(actions[0]?.status).toBe("completed");
    expect(actions[0]?.detail).toBe("方案专家");
  });
  it("restores persisted waiting tool events without exposing tool payload as prose", () => {
    const messages = normalizeNdtMessages([
      { type: "human", content: "检查参数" },
      {
        type: "tool",
        content: {
          type: "tool",
          name: "ndt_action",
          tool_call_id: "wait",
          content: JSON.stringify({ state: "waiting_parameters" }),
        },
      },
      { type: "ai", content: "请补充参数。" },
    ]);
    expect(messages.map((message) => message.content)).toEqual([
      "检查参数",
      "请补充参数。",
    ]);
    expect(messages[1]?.actions?.[0]?.title).toBe("等待补充参数");
    expect(messages[1]?.actions?.[0]?.status).toBe("waiting");
  });
  it("keeps project/owner query scopes distinct and propagates abort to writes", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("{}"));
    vi.stubGlobal("fetch", fetchMock);
    const controller = new AbortController();
    await createCandidate("A/B", "plan", "create-key", controller.signal);
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      "/api/ndt/projects/A%2FB/deliverables/candidate",
    );
    expect(fetchMock.mock.calls[0]?.[1].signal).toBe(controller.signal);
    expect(ndtKey("alice", "A")).not.toEqual(ndtKey("bob", "A"));
    expect(ndtKey("alice", "A")).not.toEqual(ndtKey("alice", "B"));
  });

  it("passes the selected template reference unchanged with its source binding", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response("{}"));
    vi.stubGlobal("fetch", fetchMock);
    const reference = {
      schema_version: "ndt-library-v2" as const, scope: "private" as const, owner: "alice",
      generation: "published", document_id: "template", revision: "2", anchor: "source",
      source_sha256: "source-hash", content_sha256: "content-hash", context_start: 4, context_end: 28,
    };
    await createCandidate("project", "report", "same-create-key", undefined, reference);
    expect(JSON.parse(fetchMock.mock.calls[0]?.[1].body as string)).toEqual({ kind: "report", template_reference: reference });
    expect(new Headers(fetchMock.mock.calls[0]?.[1].headers as HeadersInit).get("Idempotency-Key")).toBe("same-create-key");
  });

  it("does not download error responses or discard cancellation revisions", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response('{"detail":"conflict"}', { status: 409 }),
      );
    vi.stubGlobal("fetch", fetchMock);
    await expect(exportDraft("draft", "v/2", "docx")).rejects.toThrow(
      "conflict",
    );
    expect(fetchMock.mock.calls[0]?.[0]).toContain(
      "/versions/v%2F2/export?format=docx",
    );
    fetchMock.mockResolvedValue(new Response("{}"));
    await cancelAnalysis(
      "A",
      { analysis_id: "job", revision: 12 } as Analysis,
      "cancel-key",
    );
    expect(JSON.parse(fetchMock.mock.calls[1]?.[1].body as string)).toEqual({
      expected_revision: 12,
    });
  });

  it.each(["waiting_parameters", "blocked", "failed", "interrupted"])(
    "preserves real tool state %s",
    (state) => {
      const actions = extractStreamActions({
        type: "tool",
        name: "ndt_action",
        tool_call_id: "call",
        content: JSON.stringify({ state, error_code: "missing_parameters" }),
      });
      expect(actions[0]?.status).not.toBe("completed");
      expect(actions[0]?.detail).toBe("missing_parameters");
    },
  );

  it("uses the NDT agent and project context without manufacturing success at EOF", async () => {
    const event = {
      type: "ai",
      tool_calls: [
        {
          id: "call",
          name: "ndt_action",
          args: { action: { operation: "project" } },
        },
      ],
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(`event: updates\ndata: ${JSON.stringify(event)}\n\n`),
      );
    vi.stubGlobal("fetch", fetchMock);
    const action = vi.fn();
    await streamRun({
      threadId: "thread",
      agentId: "ndt",
      content: "读取项目",
      context: { project_id: "A" },
      onText: vi.fn(),
      onAction: action,
    });
    const body = JSON.parse(fetchMock.mock.calls[0]?.[1].body as string);
    expect(body.assistant_id).toBe("ndt");
    expect(body.context).toEqual({ project_id: "A" });
    expect(action).toHaveBeenCalledTimes(1);
    expect(action.mock.calls[0]?.[0].status).toBe("running");
  });
});
