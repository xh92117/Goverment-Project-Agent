import { describe, expect, it } from "vitest";

import { attachmentReferences, groupConversationFiles } from "../../src/features/ndt/conversation-attachments";
import { normalizeNdtMessages } from "../../src/features/ndt/messages";

const file = (name: string) => new File(["sample"], name);
describe("conversation dataset attachments", () => {
  it("pairs companion files regardless of selection order and preserves unsupported originals", () => {
    const groups = groupConversationFiles([file("one.oac3"), file("one.bin"), file("unknown.dat"), file("missing.bin")]);
    expect(groups).toHaveLength(3);
    expect(groups[0]?.file.name).toBe("one.bin");
    expect(groups[0]?.companion?.name).toBe("one.oac3");
    expect(groups[1]?.companion).toBeUndefined();
    expect(groups[2]?.companion).toBeUndefined();
  });
  it("rejects duplicates and never submits unconfirmed uploads", () => {
    expect(() => groupConversationFiles([file("one.bin"), file("ONE.bin")])).toThrow("同名");
    expect(() => attachmentReferences(groupConversationFiles([file("one.bin")]))).toThrow("保存成功");
  });
  it("restores display labels separately from the authored request", () => {
    const content = "请汇总本次数据。\n- 按试件编号排序";
    const messages = normalizeNdtMessages([{
      type: "human",
      content: { type: "human", content, additional_kwargs: { ndt_attachment_labels: ["readings.csv · v1", "waves.csv · v2"] } },
    }]);
    expect(messages[0]?.content).toBe(content);
    expect(messages[0]?.attachmentLabels).toEqual(["readings.csv · v1", "waves.csv · v2"]);
  });
});
