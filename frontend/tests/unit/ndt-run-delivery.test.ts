import { createHash } from "node:crypto";

import { afterEach, describe, expect, it, vi } from "vitest";

import type { ChatMessage, NdtDelivery, RunRecord } from "@/features/chat/api";
import type * as ChatModule from "@/features/chat/api";
import { normalizeNdtMessages } from "@/features/ndt/messages";
import { checkRunDelivery, createDeliveryBackoff } from "@/features/ndt/run-delivery";

const read = vi.hoisted(() => vi.fn());
vi.mock("@/features/chat/api", async (original) => ({ ...await original<typeof ChatModule>(), readRunDelivery: read }));

const answer = "答复正文\n保留空白、中文与 🧭。  ";
const receipt: NdtDelivery = { protocol_version: 1, revision: 2, state: "persisted", final_message_id: "final-2",
  final_message_seq: 8, content_hash: createHash("sha256").update(answer, "utf8").digest("hex") };
const row: ChatMessage = { run_id: "run", seq: 8, event_type: "llm.message", content: { id: "final-2", type: "ai", content: answer } };
const run: RunRecord = { run_id: "run", thread_id: "thread", status: "success", ndt_delivery: receipt };
afterEach(() => { vi.resetAllMocks(); vi.unstubAllGlobals(); });

describe("NDT final reply receipt", () => {
  it("matches the same-run message, nested AI ID and sequence while preserving the verified UTF-8 body", async () => {
    read.mockResolvedValue({ run_id: "run", ndt_delivery: receipt, message: row });
    expect(await checkRunDelivery(run, [], new AbortController().signal)).toMatchObject({ state: "persisted", answer, message: row });
  });

  it.each([
    ["other run", { ...row, run_id: "other" }],
    ["other sequence", { ...row, seq: 7 }],
    ["row ID is not AI ID", { ...row, id: "final-2", content: { id: "old", type: "ai", content: answer } }],
    ["empty body", { ...row, content: { id: "final-2", type: "ai", content: "" } }],
  ] as const)("does not accept %s as final delivery", async (_, message) => {
    read.mockResolvedValue({ run_id: "run", ndt_delivery: receipt, message });
    expect((await checkRunDelivery(run, [row], new AbortController().signal)).state).toBe("unknown");
  });

  it("accepts the server-verified pair on intranet HTTP without WebCrypto", async () => {
    vi.stubGlobal("crypto", undefined);
    read.mockResolvedValue({ run_id: "run", ndt_delivery: receipt, message: row });
    expect(await checkRunDelivery(run, [], new AbortController().signal)).toMatchObject({ state: "persisted", answer });
  });

  it.each([
    { ...receipt, revision: 1 }, { ...receipt, protocol_version: 2 }, { ...receipt, content_hash: "wrong" },
  ])("does not accept a stale or invalid receipt %j", async (ndt_delivery) => {
    read.mockResolvedValue({ run_id: "run", ndt_delivery, message: row });
    expect((await checkRunDelivery(run, [], new AbortController().signal)).state).toBe("unknown");
  });

  it("keeps old runs readable without inventing a final-message receipt", async () => {
    expect(await checkRunDelivery({ ...run, ndt_delivery: null }, [row], new AbortController().signal))
      .toMatchObject({ state: "persisted", legacy: true, answer });
    expect((await checkRunDelivery({ ...run, ndt_delivery: null }, [], new AbortController().signal)).state).toBe("unknown");
    expect(read).not.toHaveBeenCalled();
  });

  it("backs off unchanged reads indefinitely and resets for a new receipt revision", () => {
    const delay = createDeliveryBackoff();
    const pending = { state: "pending" as const, legacy: false, receipt: { ...receipt, state: "pending" as const } };
    expect(Array.from({ length: 8 }, () => delay(run, pending))).toEqual([3000, 6000, 12000, 24000, 30000, 30000, 30000, 30000]);
    expect(delay(run, { ...pending, receipt: { ...pending.receipt, revision: 3 } })).toBe(3000);
  });

  it("discards a delivery read that arrives after the scope was disposed", async () => {
    const controller = new AbortController();
    read.mockImplementation(async () => { controller.abort(); return { run_id: "run", ndt_delivery: receipt, message: row }; });
    await expect(checkRunDelivery(run, [], controller.signal)).rejects.toThrow();
  });

  it("shows the pinned final AI instead of an older complete trace answer", () => {
    const messages = normalizeNdtMessages([
      { run_id: "run", seq: 4, event_type: "execution.trace", content: {
        type: "execution_trace", version: 1, run_id: "run", revision: 1, reset: true, entries: [
          { id: "old-answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 1,
            title: "答复", status: "completed", started_at: 1, text: "旧答复" },
        ],
      } }, row,
    ], [run]);
    expect(messages.filter((message) => message.content).map((message) => message.content)).toEqual([answer]);
    expect(messages.flatMap((message) => message.execution?.entries ?? []).some((entry) => entry.text === "旧答复")).toBe(false);
  });
});
