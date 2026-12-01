import { describe, expect, it } from "vitest";

import { documentTitle, messageAnswerText, splitDocumentMessage } from "@/features/ndt/document-message";

describe("explicit business document boundaries", () => {
  it("keeps chat and document text separate without rewriting tables or units", () => {
    const body = "# 检测报告\r\n\r\n| 项目 | 结果 |\r\n| --- | --- |\r\n| 长度 | 1.20 m |\r\n";
    const parsed = splitDocumentMessage(`已整理资料。\r\n:::ndt-document{kind="report"}\r\n${body}:::\r\n请补充日期。`);
    expect(parsed.chat).toBe("已整理资料。\r\n请补充日期。");
    expect(parsed.documents).toEqual([{ kind: "report", content: body, complete: true }]);
  });
  it("never treats ordinary chat or a marker inside fenced examples as a document", () => {
    const text = '```markdown\n:::ndt-document{kind="report"}\n示例\n:::\n```\n\n# 检测报告\n这是一个标题示例。';
    expect(splitDocumentMessage(text)).toEqual({ chat: text, documents: [] });
  });
  it("preserves fenced code containing a closing marker inside the document", () => {
    const parsed = splitDocumentMessage(':::ndt-document{kind="plan"}\n# 方案\n~~~text\n:::\n~~~\n正文\n:::\n交接');
    expect(parsed.documents[0]).toEqual({ kind: "plan", content: "# 方案\n~~~text\n:::\n~~~\n正文\n", complete: true });
    expect(parsed.chat).toBe("交接");
  });
  it("retains incomplete drafts for preview while distinguishing them from savable documents", () => {
    expect(splitDocumentMessage(':::ndt-document{kind="report"}\n# 报告\n未完成').documents[0])
      .toEqual({ kind: "report", content: "# 报告\n未完成", complete: false });
  });
  it("retains the server-issued report preview ID without including it in the Markdown body", () => {
    const id = "48a7f17c76f84ad1a1f675f31d61ec8c";
    expect(splitDocumentMessage(`:::ndt-document{kind="report" preview="${id}"}\n# 报告\n:::`).documents)
      .toEqual([{ kind: "report", previewId: id, content: "# 报告\n", complete: true }]);
  });
  it("keeps multiple documents distinct and derives titles from the selected body", () => {
    const parsed = splitDocumentMessage(':::ndt-document{kind="plan"}\n# 方案 A\n:::\n说明\n:::ndt-document{kind="report"}\n# 报告 B\n:::');
    expect(parsed.documents).toHaveLength(2);
    expect(parsed.chat).toBe("说明\n");
    expect(documentTitle(parsed.documents[1]!.content, "report")).toBe("报告 B");
  });
  it("extracts persisted answer entries rather than losing documents in execution history", () => {
    expect(messageAnswerText({ id: "history", role: "assistant", content: "", execution: {
      type: "execution_trace", version: 1, run_id: "run", revision: 1, reset: true, entries: [
        { id: "answer", kind: "answer", actor_id: "lead", actor_label: "主智能体", order: 0, title: "回答", status: "completed", started_at: 1, text: "正文" },
      ],
    } })).toBe("正文");
  });
});
