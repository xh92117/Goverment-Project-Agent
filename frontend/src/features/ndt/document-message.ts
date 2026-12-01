import { executionText, hasCompleteExecutionAnswer } from "@/features/chat/execution-trace";
import type { LocalMessage } from "@/features/chat/message-utils";

export interface MessageDocument {
  kind: "plan" | "report";
  content: string;
  complete: boolean;
  previewId?: string;
}

/** Explicit display boundaries only. They never assert source validity or approval. */
export function splitDocumentMessage(text: string) {
  const documents: MessageDocument[] = [];
  const chat: string[] = [];
  const lines = text.split(/(?<=\n)/);
  let document: MessageDocument | undefined;
  let fence: { character: string; length: number } | undefined;
  for (const line of lines) {
    const plain = line.replace(/\r?\n$/, "");
    const code = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(plain);
    if (code) {
      const marker = code[1]!;
      if (!fence) fence = { character: marker[0]!, length: marker.length };
      else if (marker.startsWith(fence.character) && marker.length >= fence.length && !code[2]!.trim()) fence = undefined;
      if (document) document.content += line;
      else chat.push(line);
      continue;
    }
    if (!fence && !document) {
      const opening = /^:::ndt-document\{kind="(plan|report)"(?: preview="([a-f0-9]{32})")?\}$/.exec(plain);
      if (opening) {
        document = { kind: opening[1] as MessageDocument["kind"], content: "", complete: false };
        if (document.kind === "report" && opening[2]) document.previewId = opening[2];
        documents.push(document);
        continue;
      }
    }
    if (!fence && document && plain === ":::") {
      document.complete = true;
      document = undefined;
      continue;
    }
    if (document) document.content += line;
    else chat.push(line);
  }
  return { chat: chat.join(""), documents };
}

export function messageAnswerText(message: LocalMessage) {
  if (message.execution && (hasCompleteExecutionAnswer(message.execution) || !message.content.trim()))
    return executionText(message.execution);
  return message.content;
}

export function documentTitle(content: string, kind: MessageDocument["kind"]) {
  const heading = /^ {0,3}#\s+(.+?)(?:\s+#+)?\s*$/m.exec(content)?.[1];
  return (heading ?? (kind === "plan" ? "检测方案草稿" : "检测报告草稿")).slice(0, 200);
}
