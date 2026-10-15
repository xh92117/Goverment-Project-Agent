import { describe, expect, it } from "vitest";

import { normalizeNdtMessages } from "@/features/ndt/messages";

describe("historical expert actions", () => {
  it("shows the actual temporary role rather than a fixed programming role", () => {
    const raw = [
      {
        id: "temporary-message",
        type: "ai",
        content: "",
        tool_calls: [
          {
            id: "temporary-1",
            name: "ndt_action",
            args: {
              action: {
                operation: "delegate_temporary",
                role: "会议纪要整理人员",
                task: "提取行动项",
                tools: [],
              },
            },
          },
        ],
      },
      {
        type: "tool",
        name: "ndt_action",
        tool_call_id: "temporary-1",
        content: JSON.stringify({
          state: "succeeded",
          data: {
            expert: "temporary",
            role: "会议纪要整理人员",
            answer: "已整理",
          },
        }),
      },
    ];
    const messages = normalizeNdtMessages(raw);
    const actions = messages.flatMap((message) => message.actions ?? []);
    expect(
      actions.find((action) => action.id === "tool:temporary-1")?.status,
    ).toBe("completed");
    expect(JSON.stringify(actions)).toContain("会议纪要整理人员");
  });

  it("updates a completed call on its original message only", () => {
    const raw = [
      {
        id: "dispatch-message",
        type: "ai",
        content: "我先请标准专家核验。",
        tool_calls: [
          {
            id: "delegate-1",
            name: "ndt_action",
            args: {
              action: {
                operation: "delegate",
                expert: "ndt-standards-expert",
                task: "核验标准",
              },
            },
          },
        ],
      },
      {
        type: "tool",
        name: "ndt_action",
        tool_call_id: "delegate-1",
        content: JSON.stringify({
          state: "succeeded",
          data: { expert: "ndt-standards-expert", answer: "已核验" },
        }),
      },
      { id: "answer", type: "ai", content: "标准核验已完成。" },
    ];
    const messages = normalizeNdtMessages(raw);
    const states = messages
      .flatMap((message) => message.actions ?? [])
      .filter((action) => action.id === "tool:delegate-1")
      .map((action) => action.status);
    expect(states).toEqual(["completed"]);
  });
});
