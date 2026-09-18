import { apiJson, jsonBody } from "@/shared/api/client";
import type { ThreadRecord } from "@/features/chat/api";

export const GOVERNMENT_PROJECT_ASSISTANT_ID = "government-project-declaration";

function runtimeRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

/** Keep the runtime prompt aligned with the declaration agent's bound tools. */
export function withGovernmentProjectRuntimeContext(
  context: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    ...context,
    government_project_tools: {
      knowledge: true,
      plan: true,
      ...runtimeRecord(context.government_project_tools),
      web: true,
    },
    government_project_capabilities: {
      planMode: true,
      thinking: true,
      subagent: true,
      memory: true,
      knowledgeRag: true,
      documentConversion: true,
      guardrail: true,
      ...runtimeRecord(context.government_project_capabilities),
      webSearch: true,
    },
  };
}

export function createDeclarationThread(
  threadId: string,
  metadata: Record<string, unknown>,
) {
  return apiJson<ThreadRecord>("/api/threads", {
    method: "POST",
    body: jsonBody({
      thread_id: threadId,
      assistant_id: GOVERNMENT_PROJECT_ASSISTANT_ID,
      metadata,
    }),
  });
}

