import type { WordFormatOptions } from "@/features/exports/word-format";
import { apiErrorFromResponse, apiFetch, apiJson, jsonBody } from "@/shared/api/client";

import { mergeExecutionTrace, parseExecutionTrace, type ExecutionTrace } from "./execution-trace";

export interface ThreadRecord {
  thread_id: string;
  status: string;
  created_at?: string;
  updated_at?: string;
  metadata?: Record<string, unknown>;
  values?: Record<string, unknown>;
}

export interface ChatMessage {
  id?: string;
  run_id?: string;
  type?: string;
  role?: string;
  content?: unknown;
  additional_kwargs?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  event_type?: string;
  category?: string;
  seq?: number;
  created_at?: string;
}

export interface RunRecord {
  metadata?: Record<string, unknown>;
  error?: string | null;
  created_at?: string;
  run_id: string;
  thread_id: string;
  status: string;
  total_tokens?: number;
  message_count?: number;
  pending_approval?: boolean;
  can_resume_delivery?: boolean;
  ndt_delivery?: NdtDelivery | null;
  ndt_business_outcome?: {
    status: "completed" | "partial" | "blocked" | "waiting_approval" | "waiting_input";
    goals: { goal_id: string; status: "completed" | "partial" | "gap" }[];
  } | null;
}

export interface NdtDelivery {
  protocol_version: number;
  revision: number;
  state: "pending" | "persisted" | "unknown";
  final_message_id?: string | null;
  final_message_seq?: number | null;
  content_hash?: string | null;
  reason?: string | null;
}

export interface RunDeliveryResponse {
  run_id: string;
  ndt_delivery: NdtDelivery | null;
  message: ChatMessage | null;
}

export function readRunDelivery(threadId: string, runId: string, signal: AbortSignal) {
  return apiJson<RunDeliveryResponse>(
    `/api/threads/${encodeURIComponent(threadId)}/runs/${encodeURIComponent(runId)}/delivery`,
    { signal },
  );
}

export interface ContextBudget {
  used_tokens: number;
  input_limit: number;
  count_method: "model_estimate" | "byte_upper_bound";
  reserved_output_tokens: number;
  safety_margin_tokens: number;
  model_name?: string | null;
  summarization_enabled?: boolean;
  compression_threshold_percent?: number;
}

export interface ExecutionApproval {
  approval_id: string;
  phase_id: string;
  revision: number;
  state: "pending" | "decided" | "stale" | "cancelled";
  reason: string;
  summary: string;
  operation: string;
  kind?: "stage" | "budget" | "operation";
  queued_calls?: Array<{ operation: string; targets: string[] }>;
  resources: string[];
  tools?: string[];
  preview: string;
  budget?: { phase_model_calls?: number; phase_tool_calls?: number; next_phase_tool_calls?: number; seconds_remaining?: number;
    used_model_calls?: number; used_tool_calls?: number; remaining_tool_calls?: number; requested_calls?: Record<string, number>;
    boundary?: "tool_calls" | "model_calls" | "single_step" | null } | null;
  options: Array<{ id: "once" | "phase" | "adjust" | "stop"; label: string; description: string }>;
  decision?: { option_id: "once" | "phase" | "adjust" | "stop" | "decline"; actor?: "lead" } | null;
}

export interface RunApprovals {
  run_id: string;
  status?: string;
  approvals: ExecutionApproval[];
}

export type StreamActionStatus = "running" | "waiting" | "completed" | "no_results" | "unconfirmed" | "error";

export interface StreamAction {
  id: string;
  kind: "tool" | "status";
  status: StreamActionStatus;
  title: string;
  detail?: string;
  toolName?: string;
  wait_reason?: "parameters" | "approval";
}

export interface UploadLimits {
  max_files?: number;
  max_file_size_mb?: number;
  allowed_extensions?: string[];
}

export interface UploadList {
  files?: Array<{ filename: string; size?: number; content_type?: string }>;
}

export interface ThreadArtifact {
  name: string;
  path: string;
  relative_path: string;
  size: number;
  updated_at: string;
  mime_type?: string | null;
  download_url: string;
}

export interface ThreadArtifactsResponse {
  thread_id: string;
  artifacts: ThreadArtifact[];
  total: number;
  truncated: boolean;
}

export type ExecutionMode = "standard" | "deep";

export function normalizeExecutionMode(value: unknown): ExecutionMode {
  return value === "deep" ? "deep" : "standard";
}

export function searchThreads(
  limit = 80,
  metadata: Record<string, unknown> = {},
) {
  return apiJson<ThreadRecord[]>("/api/threads/search", {
    method: "POST",
    body: jsonBody({ limit, offset: 0, metadata }),
  });
}

export function patchThread(
  threadId: string,
  metadata: Record<string, unknown>,
) {
  return apiJson<ThreadRecord>(`/api/threads/${encodeURIComponent(threadId)}`, {
    method: "PATCH",
    body: jsonBody({ metadata }),
  });
}

export function deleteThread(threadId: string) {
  return apiJson<{ success: boolean; message: string }>(
    `/api/threads/${encodeURIComponent(threadId)}`,
    { method: "DELETE" },
  );
}

export function getThreadMessages(threadId: string) {
  return apiJson<{ messages?: ChatMessage[] } | ChatMessage[]>(
    `/api/threads/${encodeURIComponent(threadId)}/messages`,
  );
}

export function listRuns(threadId: string) {
  return apiJson<RunRecord[]>(
    `/api/threads/${encodeURIComponent(threadId)}/runs`,
  );
}

export async function cancelRun(threadId: string, runId: string, signal?: AbortSignal) {
  const response = await apiFetch(
    `/api/threads/${encodeURIComponent(threadId)}/runs/${encodeURIComponent(runId)}/cancel`,
    { method: "POST", signal },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
}

export function resumeRunDelivery(threadId: string, runId: string, signal?: AbortSignal) {
  return apiJson<{ status: string; cursor?: string | null }>(
    `/api/threads/${encodeURIComponent(threadId)}/runs/${encodeURIComponent(runId)}/resume-delivery`,
    { method: "POST", signal },
  );
}

export function tokenUsage(threadId: string) {
  return apiJson<{
    total_tokens: number;
    total_input_tokens: number;
    total_output_tokens: number;
    total_runs: number;
  }>(`/api/threads/${encodeURIComponent(threadId)}/token-usage`);
}

export function uploadFiles(threadId: string, files: File[], signal?: AbortSignal) {
  const form = new FormData();
  files.forEach((file) => form.append("files", file));
  return apiJson<{ success: boolean; files: Array<{ filename: string; size: number }> }>(
    `/api/threads/${encodeURIComponent(threadId)}/uploads`,
    {
      method: "POST",
      body: form,
      signal,
    },
  );
}

export function uploadFile(threadId: string, file: File, signal?: AbortSignal) {
  return uploadFiles(threadId, [file], signal);
}

export function uploadLimits(threadId: string) {
  return apiJson<UploadLimits>(
    `/api/threads/${encodeURIComponent(threadId)}/uploads/limits`,
  );
}

export function uploadList(threadId: string) {
  return apiJson<UploadList>(
    `/api/threads/${encodeURIComponent(threadId)}/uploads/list`,
  );
}

export function listThreadArtifacts(threadId: string) {
  return apiJson<ThreadArtifactsResponse>(
    `/api/threads/${encodeURIComponent(threadId)}/artifacts`,
  );
}

export async function downloadThreadArtifact(downloadUrl: string) {
  const response = await apiFetch(downloadUrl);
  if (!response.ok) {
    throw new Error(`产物下载失败：HTTP ${response.status}`);
  }
  return response.blob();
}

export async function exportConversationDocx(input: {
  title: string;
  messages: Array<{ role: "user" | "assistant"; content: string }>;
  wordFormat?: WordFormatOptions;
}) {
  const response = await apiFetch("/api/exports/conversation.docx", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: jsonBody({
      title: input.title,
      messages: input.messages,
      word_format: input.wordFormat
        ? {
            body_font: input.wordFormat.bodyFont,
            body_font_size_pt: input.wordFormat.bodyFontSizePt,
            line_spacing: input.wordFormat.lineSpacing,
            heading_font: input.wordFormat.headingFont,
            heading_start_level: input.wordFormat.headingStartLevel,
          }
        : undefined,
    }),
  });
  if (!response.ok) {
    throw new Error(`导出失败：HTTP ${response.status}`);
  }
  return response.blob();
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function compactText(value: unknown, maxLength = 120): string | undefined {
  let text = "";
  if (typeof value === "string") {
    text = value;
  } else if (Array.isArray(value)) {
    text = value
      .map((item) => {
        if (typeof item === "string") return item;
        const record = asRecord(item);
        return asString(record?.text) ?? asString(record?.content) ?? "";
      })
      .join("");
  } else if (value !== undefined && value !== null) {
    try {
      text = JSON.stringify(value);
    } catch {
      text =
        value instanceof Error
          ? value.message
          : Object.prototype.toString.call(value);
    }
  }
  const normalized = text.replace(/\s+/g, " ").trim();
  if (!normalized) return undefined;
  return normalized.length > maxLength
    ? `${normalized.slice(0, maxLength - 1)}...`
    : normalized;
}

export function isWorkerMessage(metadata: unknown) {
  const data = asRecord(metadata);
  const origins = [data?.caller, ...(Array.isArray(data?.tags) ? data.tags : [])];
  return origins.some((origin) => typeof origin === "string"
    && (origin.startsWith("subagent:") || origin === "middleware:approval_review"));
}

export function extractMessageContent(payload: unknown): string | null {
  if (!Array.isArray(payload) || payload.length === 0) return null;
  const message = payload[0];
  if (!message || typeof message !== "object") return null;
  const record = message as Record<string, unknown>;
  const nested = asRecord(record.kwargs) ?? asRecord(record.data) ?? null;

  const rawType =
    asString(record.type) ??
    asString(record.role) ??
    asString(record.name) ??
    (Array.isArray(record.id) ? record.id.join(".") : asString(record.id)) ??
    asString(nested?.type) ??
    asString(nested?.role);
  if (!rawType) return null;
  const type = rawType.toLowerCase();
  if (type.includes("human") || type.includes("tool")) return null;

  const content = "content" in record ? record.content : nested?.content;
  if (typeof content === "string") {
    if (!content) return null;
    return isRawKnowledgePayload(content) ? null : content;
  }
  if (Array.isArray(content)) {
    const text = content
      .map((block): string => {
        if (typeof block === "string") return block;
        const recordBlock = asRecord(block);
        if (typeof recordBlock?.text === "string") return recordBlock.text;
        return typeof recordBlock?.content === "string"
          ? recordBlock.content
          : "";
      })
      .join("");
    if (!text) return null;
    return isRawKnowledgePayload(text) ? null : text;
  }
  return null;
}

const NDT_EXPERT_LABELS: Record<string, string> = {
  "ndt-standards-expert": "标准专家",
  "ndt-policy-expert": "政策专家",
  "ndt-plan-engineer": "方案专家",
  "ndt-data-analyst": "数据专家",
  "ndt-report-writer": "报告专家",
  "ndt-quality-reviewer": "质量复核专家",
};

const NDT_OPERATIONS: Record<string, string> = {
  delegate_expert: "delegate",
  delegate_temporary: "delegate_temporary",
  create_plan: "plan",
  inspect_plan: "plan",
  resume_plan: "plan",
  get_project: "project",
  get_capabilities: "capabilities",
  list_deliverables: "deliverables",
  read_draft: "draft_read",
  create_draft: "draft_create",
  update_draft: "draft_update",
  list_published_results: "published_results",
  list_demo_results: "demo_result_list",
  read_demo_result: "demo_result_read",
  check_demo_input: "demo_input_check",
  calculate_demo: "demo_calculate",
  list_datasets: "datasets",
  get_dataset: "dataset",
  list_analyses: "analyses",
  list_software: "software_catalog",
  match_software: "software_match",
  get_software_sop: "software_sop",
  preflight_software: "software_preflight",
  submit_analysis: "submit",
  get_analysis_status: "status",
  get_analysis_result: "result",
  publish_result: "result_publish",
  wait_parameters: "wait_parameters",
  resume_analysis: "resume",
  cancel_analysis: "analysis_cancel",
  retry_analysis: "analysis_retry",
  list_actions: "trace",
};

const TOOL_LABELS: Record<string, string> = {
  create_plan: "创建任务计划",
  inspect_plan: "查看任务计划",
  resume_plan: "接续任务计划",
  "ndt:software_match": "匹配分析软件",
  "ndt:demo_result_list": "列出演示结果",
  "ndt:demo_result_read": "读取演示结果",
  "ndt:demo_input_check": "校验演示输入",
  "ndt:demo_calculate": "计算演示结果",
  "ndt:search_private_standards": "检索私有标准",
  "ndt:read_private_standard": "读取私有标准原文",
  "ndt:read_public_standard": "读取公共标准原文",
  "ndt:project": "读取项目资料",
  "ndt:datasets": "列出数据集",
  "ndt:dataset": "读取数据集",
  "ndt:capabilities": "读取分析能力",
  "ndt:analyses": "列出分析任务",
  "ndt:status": "查询分析状态",
  "ndt:result": "读取分析结果",
  "ndt:published_results": "读取已发布结果",
  "ndt:deliverables": "列出项目成果",
  "ndt:draft_read": "读取草稿正文",
  "ndt:draft_create": "保存新草稿",
  "ndt:draft_update": "保存草稿修订",
  "ndt:search": "检索标准",
  "ndt:evidence": "读取标准证据",
  "ndt:materials_search": "检索知识资料",
  "ndt:materials_read": "读取知识资料",
  "ndt:software_catalog": "读取软件目录",
  "ndt:software_sop": "读取软件操作规程",
  "ndt:software_preflight": "检查分析条件",
  "ndt:submit": "提交分析任务",
  "ndt:wait_parameters": "等待补充参数",
  "ndt:resume": "恢复分析任务",
  "ndt:analysis_cancel": "取消分析任务",
  "ndt:analysis_retry": "重试分析任务",
  "ndt:analysis_delete": "删除分析任务",
  "ndt:result_publish": "发布分析结果",
  "ndt:trace": "读取执行记录",
  "ndt:plan": "执行任务计划",
  "ndt:delegate": "委派专家",
  "ndt:delegate_temporary": "委派临时专家",
  stage_progress: "汇报阶段结果",
  ndt_action: "处理 NDT 项目任务",
  delegate: "委派专家",
  delegate_temporary: "委派临时专家",
  web_search: "检索网页",
  web_fetch: "读取网页",
  web_extract: "提取网页字段",
  research_progress: "整理检索进度",
  research_review: "复核网页证据",
  research_extend: "申请网页工具额度",
  read_knowledge_handoff: "读取已交接证据",
  search_public_knowledge: "检索公共资料",
  "ndt:search_public_standards": "检索公共标准",
  search_private_knowledge: "检索私有资料",
  read_public_evidence: "读取公共原文",
  read_private_evidence: "读取私有原文",
  read_conversation_file: "读取会话文件",
  knowledge_search: "检索知识库",
  knowledge_search_index: "检索知识库索引",
  knowledge_read_file: "读取知识库文件",
  glob: "查找文件",
  ls: "列出文件",
  read_file: "读取文件",
  task: "调用子任务",
  ask_clarification: "请求澄清",
  present_files: "整理文件",
};

export function toolLabel(toolName?: string) {
  if (!toolName) return "工具调用";
  return TOOL_LABELS[toolName] ?? TOOL_LABELS[`ndt:${NDT_OPERATIONS[toolName] ?? toolName}`] ?? NDT_EXPERT_LABELS[toolName] ?? toolName.replace(/_/g, " ");
}

function toolTitle(toolName: string | undefined, status: StreamActionStatus) {
  const label = toolLabel(toolName);
  if (status === "running") return `正在${label}`;
  if (status === "error") return `${label}失败`;
  if (status === "unconfirmed") return `${label}结果未确认`;
  if (status === "waiting") return `${label}等待处理`;
  if (status === "no_results") return `${label}完成，0 条结果`;
  return `${label}完成`;
}

function toolCallDetail(toolName: string | undefined, args: unknown) {
  const record = asRecord(args);
  if (toolName === "ndt_action" || (toolName && NDT_OPERATIONS[toolName])) {
    const params = asRecord(decodeToolContent(args));
    const action = toolName === "ndt_action" ? asRecord(params?.action) : params;
    const operation = toolName === "ndt_action" ? action?.operation : NDT_OPERATIONS[toolName];
    if (action && operation === "delegate_temporary")
      return compactText(
        `${asString(action.role) ?? "临时子智能体"}：${asString(action.task) ?? ""}`,
        150,
      );
    if (action && operation === "delegate")
      return compactText(
        `${NDT_EXPERT_LABELS[String(action.expert)] ?? String(action.expert)}：${asString(action.task) ?? ""}`,
        150,
      );
    if (operation === "plan") {
      if (Array.isArray(action?.nodes)) return `${action.nodes.length} 个任务节点`;
      if (action?.list_saved) return "已保存的计划";
      const node = asString(action?.node_id) ?? asString(action?.inspect_node_id);
      if (node) return compactText(`节点 ${node}`);
      if (typeof action?.expected_revision === "number")
        return `计划修订 ${action.expected_revision}`;
    }
    if (toolName === "ndt_action") return asString(operation) ?? undefined;
    return compactText(asString(asRecord(action?.draft)?.title) ?? asString(action?.title)
      ?? asString(action?.software_id) ?? asString(action?.filename));
  }
  const primary =
    asString(record?.query) ??
    asString(record?.url) ??
    asString(record?.task) ??
    asString(record?.prompt) ??
    asString(record?.description) ??
    compactText(args);
  if (!primary) return undefined;
  if (toolName === "web_fetch") return compactText(primary, 150);
  if (toolName === "web_extract") {
    const fields = asString(record?.fields);
    return compactText(fields ? `字段：${fields}` : primary, 150);
  }
  if (toolName === "web_search") {
    const engine = asString(record?.engine);
    return compactText(
      engine ? `关键词：${primary} · 引擎：${engine}` : `关键词：${primary}`,
      150,
    );
  }
  if (toolName === "knowledge_search" || toolName === "knowledge_search_index")
    return compactText(`关键词：${primary}`, 150);
  return compactText(primary, 150);
}

function toolResultDetail(
  toolName: string | undefined,
  content: unknown,
  status: StreamActionStatus,
) {
  if (status === "error")
    return compactText(content, 150) ?? "工具执行返回错误";
  if (status !== "completed") return undefined;
  if (toolName === "web_search") return "已返回网页检索结果";
  if (toolName === "web_fetch") return "已读取网页内容";
  if (toolName === "web_extract") return "已提取网页字段";
  if (toolName === "knowledge_search") return "已返回知识库检索结果";
  if (toolName === "knowledge_search_index") return "已返回知识库索引结果";
  if (toolName === "knowledge_read_file") return "已读取知识库文件";
  if (toolName === "task") return "子任务已返回结果";
  return "已返回工具结果";
}

function getNestedRecord(record: Record<string, unknown>) {
  return asRecord(record.kwargs) ?? asRecord(record.data) ?? null;
}

function extractToolCallsFromRecord(
  record: Record<string, unknown>,
): StreamAction[] {
  const nested = getNestedRecord(record);
  const actions: StreamAction[] = [];
  const candidates = [record, nested].filter(Boolean) as Record<
    string,
    unknown
  >[];

  candidates.forEach((candidate) => {
    const toolCalls = candidate.tool_calls ?? candidate.tool_call_chunks;
    if (!Array.isArray(toolCalls)) return;
    toolCalls.forEach((rawCall) => {
      const call = asRecord(rawCall);
      if (!call) return;
      const fn = asRecord(call.function);
      const name =
        asString(call.name) ?? asString(call.tool_name) ?? asString(fn?.name);
      const callId = asString(call.id) ?? asString(call.tool_call_id);
      if (!callId || !name) return;
      const args = call.args ?? call.arguments ?? fn?.arguments ?? call.input;
      actions.push({
        id: `tool:${callId}`,
        kind: "tool",
        status: "running",
        toolName: name,
        title: toolTitle(name, "running"),
        detail: toolCallDetail(name, args),
      });
    });
  });
  return actions;
}

function extractToolResultFromRecord(
  record: Record<string, unknown>,
): StreamAction | null {
  const nested = getNestedRecord(record);
  const rawType =
    asString(record.type) ??
    asString(record.role) ??
    asString(record.name) ??
    asString(nested?.type) ??
    asString(nested?.role);
  const type = rawType?.toLowerCase() ?? "";
  const toolCallId =
    asString(record.tool_call_id) ?? asString(nested?.tool_call_id);
  if (!toolCallId || (!type.includes("tool") && !("tool_call_id" in record)))
    return null;
  const toolName = asString(record.name) ?? asString(nested?.name) ?? undefined;
  const content = "content" in record ? record.content : nested?.content;
  const envelopeError = record.status === "error" || nested?.status === "error"
    || [asRecord(record.additional_kwargs)?.error, asRecord(nested?.additional_kwargs)?.error].some(Boolean);
  const received = decodeToolContent(content);
  const result = asRecord(received);
  const wire = record.result_status ?? nested?.result_status;
  const receipt = envelopeError ? "error" : isResultStatus(wire) ? wire : legacyResultStatus(received);
  if (toolName === "ndt_action" || (toolName && NDT_OPERATIONS[toolName])) {
    const state = asString(result?.state);
    const labels: Record<string, string> = {
      running: "执行中",
      succeeded: "操作成功",
      waiting_parameters: "等待补充参数",
      waiting_approval: "等待审批",
      blocked: "操作受阻",
      failed: "操作失败",
      interrupted: "操作已中断",
    };
    let status: StreamActionStatus = "unconfirmed";
    if (receipt === "error") status = "error";
    else if (state === "running") status = "running";
    else if (state === "succeeded") status = "completed";
    else if (state === "waiting_parameters" || state === "waiting_approval") status = "waiting";
    return {
      id: `tool:${toolCallId}`,
      kind: "tool",
      toolName,
      status,
      title: toolName !== "ndt_action" ? toolTitle(toolName, status)
        : status === "error" ? (state && ["failed", "blocked", "interrupted"].includes(state) ? labels[state]! : "操作失败")
        : state ? (labels[state] ?? `操作状态：${state}`) : "操作结果待确认",
      ...(status === "waiting" ? { wait_reason: state === "waiting_parameters" ? "parameters" as const : "approval" as const } : {}),
      detail:
        asString(result?.error_code) ??
        (asRecord(result?.data)?.expert === "temporary"
          ? asString(asRecord(result?.data)?.role) ?? "临时子智能体"
          : undefined) ??
        NDT_EXPERT_LABELS[String(asRecord(result?.data)?.expert)] ??
        undefined,
    };
  }
  return {
    id: `tool:${toolCallId}`,
    kind: "tool",
    status: receipt,
    toolName,
    title: toolTitle(toolName, receipt),
    detail: toolResultDetail(toolName, asString(result?.error) ?? content, receipt),
  };
}

function isResultStatus(value: unknown): value is StreamActionStatus {
  return value === "completed" || value === "error" || value === "waiting" || value === "no_results" || value === "unconfirmed";
}

function decodeToolContent(content: unknown): unknown {
  if (Array.isArray(content)) {
    const text = content.map((block) => typeof block === "string" ? block : asString(asRecord(block)?.text) ?? "").join("\n").trim();
    if (text) return decodeToolContent(text);
    const media = content.some((block) => {
      const item = asRecord(block);
      return item && typeof item.type === "string" && ["image", "image_url", "audio", "file", "resource"].includes(item.type)
        && [item.image_url, item.data, item.base64, item.resource, item.url, item.source].some(Boolean);
    });
    return media ? content : null;
  }
  if (typeof content !== "string") return content;
  try { return JSON.parse(content) as unknown; } catch { return content.trim(); }
}

// Old saved ToolMessages predate the server's result_status field. Interpret the
// receipt envelope only; text quoted inside a successful document is user data.
function legacyResultStatus(value: unknown): StreamActionStatus {
  if (value == null || value === "" || (Array.isArray(value) && !value.length)) return "unconfirmed";
  if (typeof value === "string")
    return /^(?:error|fetch blocked|fetch request failed|invalid url|toolexception):/i.test(value) ? "error" : "completed";
  const result = asRecord(value);
  if (!result) return "completed";
  const states = [result.status, result.state].filter((s) => s !== undefined).map((s) => typeof s === "string" ? s.toLowerCase() : "");
  if (result.isError === true || result.is_error === true || result.success === false || result.ok === false || result.error
    || states.some((s) => ["error", "failed", "rejected", "blocked", "denied", "cancelled", "interrupted", "timeout", "timed_out"].includes(s))) return "error";
  if (states.some((s) => s === "waiting_parameters" || s === "waiting_approval")) return "waiting";
  const success = ["completed", "done", "ok", "success", "succeeded", "recorded"];
  if (Array.isArray(result.results) && result.results.length === 0 && states.every((s) => s === "empty" || success.includes(s))) return "no_results";
  if (states.some((s) => !success.includes(s))) return "unconfirmed";
  return "results" in result && !result.results ? "unconfirmed" : "completed";
}

function extractStatusFromRecord(
  record: Record<string, unknown>,
  eventType?: string,
): StreamAction | null {
  const kind =
    asString(record.type) ??
    asString(record.event) ??
    asString(record.status) ??
    asString(record.name);
  const message =
    asString(record.message) ??
    asString(record.title) ??
    asString(record.detail) ??
    asString(record.status);
  const isStatusEvent = eventType === "custom" || eventType === "error";
  if (!message || (!isStatusEvent && !kind)) return null;
  const status: StreamActionStatus =
    eventType === "error" ? "error" : "running";
  const detail =
    status === "error"
      ? compactText(message, 180)
      : asString(record.detail) && asString(record.detail) !== message
        ? (asString(record.detail) ?? undefined)
        : undefined;
  return {
    id: `status:${kind ?? eventType ?? "event"}:${message.slice(0, 48)}`,
    kind: "status",
    status,
    title: status === "error" ? "运行失败" : message,
    detail,
  };
}

function extractStreamError(payload: unknown): string | null {
  const record = asRecord(payload);
  if (!record) return null;
  return (
    asString(record.message) ??
    asString(record.error) ??
    asString(record.detail)
  );
}

export function extractStreamActions(
  payload: unknown,
  eventType?: string,
): StreamAction[] {
  const actions: StreamAction[] = [];
  const seen = new Set<string>();

  function add(action: StreamAction | null) {
    if (!action) return;
    const key = `${action.id}:${action.status}:${action.title}:${action.detail ?? ""}`;
    if (seen.has(key)) return;
    seen.add(key);
    actions.push(action);
  }

  function walk(value: unknown, depth = 0) {
    if (depth > 5) return;
    if (Array.isArray(value)) {
      value.forEach((item) => walk(item, depth + 1));
      return;
    }
    const record = asRecord(value);
    if (!record) return;

    const toolResult = extractToolResultFromRecord(record);
    if (toolResult) {
      add(toolResult);
      return;
    }
    extractToolCallsFromRecord(record).forEach(add);
    if (eventType === "custom" || eventType === "error")
      add(extractStatusFromRecord(record, eventType));

    Object.values(record).forEach((child) => {
      if (child && typeof child === "object") walk(child, depth + 1);
    });
  }

  walk(payload);
  return actions;
}

export function isRawKnowledgePayload(content: string) {
  const trimmed = content.trim();
  if (!trimmed.startsWith("{") && !trimmed.startsWith("[")) return false;
  try {
    const parsed = JSON.parse(trimmed) as unknown;
    const root = Array.isArray(parsed) ? parsed[0] : parsed;
    if (!root || typeof root !== "object") return false;
    const record = root as Record<string, unknown>;
    const results = record.results;
    if (!Array.isArray(results)) return false;
    return results.some((item) => {
      const entry = asRecord(item);
      if (!entry) return false;
      const payload = asRecord(entry.entry) ?? entry;
      return (
        "index_id" in payload ||
        "file_path" in payload ||
        "recommended_sections" in payload ||
        "summary" in payload
      );
    });
  } catch {
    return false;
  }
}

export async function streamRun({
  threadId,
  content,
  files,
  attachmentLabels,
  context,
  signal,
  onText,
  onRunId,
  onAction,
  agentId,
  resume,
  onApprovals,
  onContextBudget,
  onEventId,
  onExecution,
}: {
  threadId: string;
  content: string;
  files?: Array<{ filename: string; size: number }>;
  attachmentLabels?: string[];
  context?: Record<string, unknown>;
  signal?: AbortSignal;
  onText: (chunk: string) => void;
  onRunId?: (runId: string) => void;
  onAction?: (action: StreamAction) => void;
  agentId: string;
  resume?: { runId: string; cursor?: string | null };
  onApprovals?: (value: RunApprovals) => void;
  onContextBudget?: (value: ContextBudget) => void;
  onEventId?: (eventId: string) => void;
  onExecution?: (trace: ExecutionTrace) => void;
}) {
  const response = await apiFetch(
    resume ? `/api/threads/${encodeURIComponent(threadId)}/runs/${encodeURIComponent(resume.runId)}/stream` : `/api/threads/${encodeURIComponent(threadId)}/runs/stream`,
    resume ? { signal, headers: { ...(resume.cursor ? { "Last-Event-ID": resume.cursor } : {}), ...(agentId === "ndt" && onExecution ? { "X-NDT-Execution-Stream": "1" } : {}) } } : {
      method: "POST",
      signal,
      headers: { "Content-Type": "application/json", ...(agentId === "ndt" && onExecution ? { "X-NDT-Execution-Stream": "1" } : {}) },
      body: jsonBody({
        assistant_id: agentId,
        input: { messages: [{
          type: "human", content,
          ...((files?.length || attachmentLabels?.length) ? { additional_kwargs: {
            ...(files?.length ? { files } : {}),
            ...(attachmentLabels?.length ? { ndt_attachment_labels: attachmentLabels } : {}),
          } } : {}),
        }] },
        context,
        stream_mode: ["messages", "updates", "custom"],
        if_not_exists: "create",
        on_disconnect: "continue",
      }),
    },
  );

  if (!response.ok) throw await apiErrorFromResponse(response);
  if (!response.body) {
    throw new Error(`流式请求失败：HTTP ${response.status}`);
  }

  const location = response.headers.get("Content-Location");
  const runId = resume?.runId ?? location?.split("/").filter(Boolean).at(-1);
  if (runId) onRunId?.(runId);

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const actionSignatures = new Map<string, string>();
  const latestActions = new Map<string, StreamAction>();
  let runError: string | null = null;
  const streamedText = new Map<string, string>();
  let execution: ExecutionTrace | undefined;

  function emitAction(action: StreamAction) {
    const signature = `${action.status}:${action.title}:${action.detail ?? ""}:${action.toolName ?? ""}`;
    if (actionSignatures.get(action.id) === signature) return;
    actionSignatures.set(action.id, signature);
    latestActions.set(action.id, action);
    onAction?.(action);
  }

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const events = buffer.split(/\r\n\r\n|\n\n|\r\r/);
    buffer = events.pop() ?? "";
    for (const event of events) {
      const lines = event.split(/\r\n|\n|\r/);
      const eventType = lines
        .find((line) => line.startsWith("event:"))
        ?.slice(6)
        .trim();
      const dataLines = lines
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).trim());
      if (dataLines.length === 0) continue;
      const raw = dataLines.join("\n");
      if (raw === "[DONE]" || raw === "null") continue;

      try {
        const parsed = JSON.parse(raw) as unknown;
        if (agentId === "ndt" && Array.isArray(parsed) && isWorkerMessage(parsed[1])) continue;
        const eventId = lines.find((line) => line.startsWith("id:"))?.slice(3).trim();
        const custom = asRecord(parsed);
        if (eventType === "custom" && custom?.type === "execution_trace") {
          const trace = parseExecutionTrace(parsed);
          if (onExecution && trace && (!runId || trace.run_id === runId)) {
            const next = mergeExecutionTrace(execution, trace);
            if (next !== execution && !signal?.aborted) { execution = next; onExecution(next); }
            if (eventId && !signal?.aborted) onEventId?.(eventId);
          }
          continue;
        }
        if (eventType === "custom" && custom?.type === "context_budget") {
          const budget = asRecord(custom.budget);
          if (budget && typeof budget.used_tokens === "number" && Number.isFinite(budget.used_tokens)
            && budget.used_tokens >= 0 && typeof budget.input_limit === "number" && Number.isFinite(budget.input_limit)
            && budget.input_limit >= 0 && ["model_estimate", "byte_upper_bound"].includes(String(budget.count_method))) {
            onContextBudget?.(budget as unknown as ContextBudget);
            if (eventId && !signal?.aborted) onEventId?.(eventId);
          }
          continue;
        }
        if (eventType === "approval") onApprovals?.(parsed as RunApprovals);
        extractStreamActions(parsed, eventType).forEach(emitAction);
        if (eventType === "error") {
          runError = extractStreamError(parsed) ?? "运行失败";
        }
        if (!eventType || eventType === "messages") {
          const text = extractMessageContent(parsed);
          // LangGraph messages are deltas; repeated text and whitespace are meaningful.
          if (text !== null) {
            const message = asRecord(Array.isArray(parsed) ? parsed[0] : null);
            const nested = asRecord(message?.kwargs) ?? asRecord(message?.data);
            const id = asString(message?.id) ?? asString(nested?.id);
            if (id) streamedText.set(id, (streamedText.get(id) ?? "") + text);
            onText(text);
          }
        } else if (eventType === "updates" && agentId === "ndt") {
          // The research middleware appends links after model streaming ends.
          // Render only that suffix, never replay ordinary state snapshots.
          for (const update of Object.values(asRecord(parsed) ?? {})) {
            const messages = asRecord(update)?.messages;
            if (!Array.isArray(messages)) continue;
            for (const item of messages) {
              const message = asRecord(item);
              const id = asString(message?.id);
              if (!id || asRecord(message?.additional_kwargs)?.research_sources_appended !== true) continue;
              const previous = streamedText.get(id);
              const full = extractMessageContent([message, {}]);
              if (previous === undefined || !full?.startsWith(previous)) continue;
              const suffix = full.slice(previous.length);
              if (suffix) onText(suffix);
              streamedText.set(id, full);
            }
          }
        }
        if (eventId && !signal?.aborted) onEventId?.(eventId);
      } catch {
        // Ignore non-JSON SSE payloads.
      }
    }
  }

  for (const action of latestActions.values()) {
    if (
      agentId === "ndt" ||
      action.status !== "running" ||
      action.kind !== "tool"
    )
      continue;
    emitAction({
      ...action,
      status: "completed",
      title: toolTitle(action.toolName, "completed"),
      detail: action.detail ?? "已完成",
    });
  }
  if (runError) throw new Error(runError);
}
