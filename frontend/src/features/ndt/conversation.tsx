"use client";

import { useIsMutating, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowUp,
  ArrowRight,
  BookOpen,
  ChartNoAxesCombined,
  ChevronRight,
  Ellipsis,
  FileText,
  Globe,
  House,
  LoaderCircle,
  Paperclip,
  Plus,
  RefreshCw,
  Square,
  Save,
  X,
} from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";

import {
  cancelRun,
  resumeRunDelivery,
  streamRun,
  listThreadArtifacts,
  uploadFiles,
  type ChatMessage,
  type RunRecord,
  type StreamAction,
  type ThreadRecord,
  type RunApprovals,
  type ExecutionApproval,
  type ContextBudget,
} from "@/features/chat/api";
import { executionText, hasCompleteExecutionAnswer, mergeExecutionTrace, type ExecutionTrace } from "@/features/chat/execution-trace";
import { buildTurns } from "@/features/chat/message-turns";
import type { LocalMessage } from "@/features/chat/message-utils";
import { MessageList } from "@/features/chat/message-view";
import { loadModels } from "@/features/settings/api";
import { ApiError, apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import { useNdtWorkspace } from "./agentic-shell";
import { getNdtDocumentPreview, type DocumentPreviewSaveReceipt, type NdtDeliverable } from "./api";
import { ApprovalDialog } from "./approval-dialog";
import { ContextProgress } from "./context-progress";
import {
  attachmentReferences,
  useConversationUploads,
} from "./conversation-attachments";
import { ConversationTemplatePicker, type ConversationTemplateRefs } from "./conversation-template-picker";
import { DocumentDraftDialog } from "./document-draft-dialog";
import { documentTitle, messageAnswerText, splitDocumentMessage } from "./document-message";
import {
  HISTORY_PAGE_SIZE,
  loadNdtHistoryPage,
  mergeNdtHistory,
} from "./history";
import { normalizeNdtMessages, visibleNdtAnswer, withApprovalDecisions } from "./messages";
import { reportPreviewSource, type ReportPreviewSource } from "./report-preview-source";
import { checkRunDelivery, createDeliveryBackoff, deliveryNotice, type DeliveryCheck } from "./run-delivery";
import { bindStreamFollow } from "./stream-follow";
import { createNdtLiveHistory, createTextFrameBuffer } from "./stream-rendering";
import { modes } from "./workbench";
import type { NdtMode } from "./workbench";

import styles from "./agentic.module.css";
import chrome from "./conversation-layout.module.css";

const businessOutcomeMessages: Record<NonNullable<RunRecord["ndt_business_outcome"]>["status"], string | null> = {
  completed: null,
  partial: "本轮完成了部分工作，仍有待补项。",
  blocked: "本轮目标受阻，请查看答复中的待补项。",
  waiting_input: "等待补充信息，请根据答复继续。",
  waiting_approval: null,
};
const starterPrompts = [
  { icon: BookOpen, label: "查找适用标准", text: "请结合我提供的检测方法、对象和用途，查找可能适用的标准并说明需核对的条款。" },
  { icon: FileText, label: "梳理方案要点", text: "请根据当前项目资料梳理检测方案的主要内容，并列出待补充的信息。" },
  { icon: ChartNoAxesCombined, label: "核对检测结果", text: "请结合当前项目中可用的分析结果，梳理指标、异常和需要人工复核的事项。" },
  { icon: FileText, label: "起草检测报告", text: "请根据当前项目已提供的资料组织报告正文，并注明仍待核实的内容。" },
];

function withExecution(message: LocalMessage, incoming: ExecutionTrace): LocalMessage {
  const execution = mergeExecutionTrace(message.execution, incoming);
  const followsTrace = !message.content.trim() || (message.execution && message.content === executionText(message.execution));
  return { ...message, execution, content: hasCompleteExecutionAnswer(execution) || followsTrace ? executionText(execution) : message.content };
}

function leaveMissingThread(caught: unknown, threadId: string, signal: AbortSignal) {
  if (!(caught instanceof ApiError) || caught.status !== 404 || caught.message !== `Thread ${threadId} not found`) return false;
  const current = new URL(window.location.href);
  if (!signal.aborted && current.pathname === "/workspace/ndt" && current.searchParams.get("thread") === threadId) {
    current.searchParams.delete("thread");
    current.searchParams.delete("session");
    window.history.replaceState(null, "", current.pathname + current.search);
  }
  return true;
}

function refreshRunOutputs(client: ReturnType<typeof useQueryClient>, owner: string, project: string, thread: string) {
  if (thread) void client.invalidateQueries({ queryKey: ["ndt", owner, project, "recent-threads"] });
  void client.invalidateQueries({ queryKey: project
    ? ["ndt", owner, project, "deliverables"]
    : ["ndt", owner, thread, "thread-artifacts"] });
}

function previewQueryKey(owner: string, project: string, thread: string, previewId: string) {
  return ["ndt", owner, project, thread, "document-preview", previewId];
}

const defaultRunOptions = { ndt_web_search_enabled: true, ndt_auto_approve_tools: true };
type RunOptions = typeof defaultRunOptions;

function runOptionsKey(owner: string, project: string, mode: NdtMode, thread: string) {
  return `ndt-run-options:${JSON.stringify([owner, project, mode, thread])}`;
}

function readRunOptions(key: string): RunOptions {
  try {
    const saved = JSON.parse(window.localStorage.getItem(key) ?? "null");
    return {
      ndt_web_search_enabled: saved?.ndt_web_search_enabled !== false,
      ndt_auto_approve_tools: saved?.ndt_auto_approve_tools !== false,
    };
  } catch {
    return defaultRunOptions;
  }
}

function saveRunOptions(key: string, options: RunOptions) {
  try { window.localStorage.setItem(key, JSON.stringify(options)); } catch { /* The current composer still owns the selection. */ }
}

function PreviewSaveStatus({ owner, project, thread, previewId, receipt }: {
  owner: string; project: string; thread: string; previewId: string;
  receipt?: DocumentPreviewSaveReceipt | NdtDeliverable;
}) {
  const state = useQuery({ queryKey: previewQueryKey(owner, project, thread, previewId),
    queryFn: ({ signal }) => getNdtDocumentPreview(project, thread, previewId, signal), enabled: !receipt && !!thread });
  const saved = receipt ?? state.data?.saved;
  return <span>{saved ? `已保存为第 ${saved.version} 版`
    : state.isError ? "保存状态待核对" : state.data ? "未保存草稿" : "正在核对保存状态…"}</span>;
}

export function NdtConversation({
  project,
  mode,
  initialThread = "",
  renderHeader,
  renderSidePanel,
  canOpenDocument,
  canAutoOpenDocument = true,
  openSavedDocument,
}: {
  project: string;
  mode: NdtMode;
  initialThread?: string;
  renderHeader?: (details: ReactNode, documentOpen: boolean, onCloseDocument: () => boolean) => ReactNode;
  renderSidePanel: (contextProgress: ReactNode, documentCanvas: ReactNode) => ReactNode;
  canOpenDocument?: () => boolean;
  canAutoOpenDocument?: boolean;
  openSavedDocument?: (id: string) => void;
}) {
  const { user, project: currentProject, newChat } = useNdtWorkspace();
  const params = useSearchParams();
  const previewFromUrl = !!project && mode === "report"
    && params.get("document_preview") === "true" && params.get("project") === project;
  const requestedPreview = previewFromUrl && !initialThread;
  const sourceDraft = previewFromUrl ? params.get("source_draft") ?? "" : "";
  const sourceVersion = previewFromUrl ? params.get("source_version") ?? "" : "";
  const expectsSourceVersion = previewFromUrl && params.has("source_version");
  const requestedAnalysis = params.get("inspect_analysis") ?? "";
  const analysisSeed = !initialThread && !!project && mode === "analysis" && params.get("project") === project
    && /^[A-Za-z0-9_-]{1,64}$/.test(requestedAnalysis) ? requestedAnalysis : "";
  const client = useQueryClient();
  const compressionSaving = useIsMutating({ mutationKey: ["ndt", user.id, "compression"] }) > 0;
  const models = useQuery({ queryKey: ["models"], queryFn: loadModels });
  const [model, setModel] = useState("");
  const [runOptions, setRunOptions] = useState(defaultRunOptions);
  const [documentPreview, setDocumentPreview] = useState(false);
  const [previewSource, setPreviewSource] = useState<ReportPreviewSource | null>(null);
  const previewEnabled = !!project && documentPreview;
  const [thread, setThread] = useState(initialThread);
  const [threadValid, setThreadValid] = useState(!initialThread);
  const [title, setTitle] = useState(modes[mode] as string);
  const [messages, setMessages] = useState<LocalMessage[]>([]);
  const visibleMessages = useRef(messages);
  visibleMessages.current = messages;
  const localReply = useRef<{ runId: string; messageId: string; previousStatus?: string; previousRevision?: number } | null>(null);
  const [input, setInput] = useState("");
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const [contextBudget, setContextBudget] = useState<ContextBudget | null>(null);
  const [contextOutputBytes, setContextOutputBytes] = useState(0);
  const [contextPressure, setContextPressure] = useState<number | null>(null);
  const attachments = useConversationUploads(user.id, project);
  const templatePickerId = useId();
  const [templatePickerOpen, setTemplatePickerOpen] = useState(false);
  const [templateSelection, setTemplateSelection] = useState<ConversationTemplateRefs>({});
  const hasSelectedTemplate = !!(templateSelection.plan ?? templateSelection.report);
  const [standaloneFiles, setStandaloneFiles] = useState<File[]>([]);
  const artifacts = useQuery({
    queryKey: ["ndt", user.id, thread, "thread-artifacts"],
    queryFn: () => listThreadArtifacts(thread),
    enabled: !project && !!thread && threadValid,
  });
  const clearAttachments = attachments.clear;
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [runId, setRunId] = useState("");
  const [notice, setNotice] = useState("");
  const [runChecked, setRunChecked] = useState(false);
  const [hasEarlier, setHasEarlier] = useState(false);
  const [loadingEarlier, setLoadingEarlier] = useState(false);
  const history = useRef<ChatMessage[]>([]);
  const historyRuns = useRef<RunRecord[]>([]);
  const [reload, setReload] = useState(0);
  const [remoteRun, setRemoteRun] = useState<RunRecord | null>(null);
  const effectiveWebSearchEnabled = !previewEnabled && (remoteRun
    ? remoteRun.metadata?.ndt_web_search_enabled === true && remoteRun.metadata.ndt_document_preview !== true
    : runOptions.ndt_web_search_enabled);
  const effectiveAutoApproveTools = remoteRun ? remoteRun.metadata?.ndt_auto_approve_tools === true : runOptions.ndt_auto_approve_tools;
  const [stoppingRun, setStoppingRun] = useState("");
  const stoppedRun = useRef("");
  const [businessRun, setBusinessRun] = useState<RunRecord | null>(null);
  const [deliveryRetry, setDeliveryRetry] = useState<RunRecord | null>(null);
  const [deliveryNoticeText, setDeliveryNoticeText] = useState("");
  const [approvals, setApprovals] = useState<RunApprovals | null>(null);
  const [saveAnswer, setSaveAnswer] = useState<LocalMessage | null>(null);
  const closeDocument = useRef<(() => boolean) | null>(null);
  const openedRunPreview = useRef("");
  const [documentSaves, setDocumentSaves] = useState<Record<string, DocumentPreviewSaveReceipt | NdtDeliverable>>({});
  const draftKeys = useRef(new Map<string, string>());
  useEffect(() => { draftKeys.current.clear(); }, [user.id, project, mode, initialThread]);
  useEffect(() => {
    const renamed = (event: Event) => {
      const detail = (event as CustomEvent<{ id: string; title: string }>)
        .detail;
      if (detail.id === thread) setTitle(detail.title);
    };
    window.addEventListener("ndt-thread-renamed", renamed);
    return () => window.removeEventListener("ndt-thread-renamed", renamed);
  }, [thread]);
  const controller = useRef<AbortController | null>(null);
  const activeOutput = useRef<ReturnType<typeof createTextFrameBuffer> | null>(null);
  const approvalRequest = useRef<AbortController | null>(null);
  const createdThread = useRef("");
  const loadedThread = useRef(initialThread);
  const previewSeeded = useRef(false);
  const chatColumnRef = useRef<HTMLDivElement>(null);
  const chatBodyRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const viewport = chatBodyRef.current;
    const content = chatColumnRef.current;
    if (viewport && content) return bindStreamFollow(viewport, content);
  }, [thread, project, mode]);
  useEffect(() => () => {
    controller.current?.abort();
    approvalRequest.current?.abort();
    activeOutput.current = null;
  }, []);
  useEffect(() => {
    const navigated = loadedThread.current !== initialThread;
    loadedThread.current = initialThread;
    // Publishing our new thread must not interrupt its in-flight stream.
    if (initialThread && initialThread === createdThread.current) {
      createdThread.current = "";
      return;
    }
    controller.current?.abort();
    approvalRequest.current?.abort();
    activeOutput.current = null;
    const current = new AbortController();
    controller.current = current;
    setThread(initialThread);
    setRunOptions(initialThread ? readRunOptions(runOptionsKey(user.id, project, mode, initialThread)) : defaultRunOptions);
    const selectedSource = reportPreviewSource({ deliverable_id: sourceDraft, version_id: sourceVersion });
    const invalidSourceVersion = expectsSourceVersion && selectedSource === null;
    setDocumentPreview(previewFromUrl);
    setPreviewSource(selectedSource);
    clearAttachments();
    setTemplatePickerOpen(false);
    setTemplateSelection({});
    setStandaloneFiles([]);
    setThreadValid(!initialThread && !invalidSourceVersion);
    setTitle(modes[mode]);
    setMessages([]);
    localReply.current = null;
    setContextBudget(null);
    setContextOutputBytes(0);
    setContextPressure(null);
    history.current = [];
    historyRuns.current = [];
    setHasEarlier(false);
    setLoadingEarlier(false);
    if (requestedPreview && !invalidSourceVersion) {
      const draftReference = selectedSource
        ? "请沿用所选报告版本的业务模板、章节和栏目，结合当前项目已提供的资料，"
        : sourceDraft && sourceDraft.length <= 64
        ? `请先读取成果中心的报告草稿（成果引用：${JSON.stringify(sourceDraft)}），沿用其业务模板、章节和栏目，结合当前项目已提供的资料，`
        : "请根据当前项目已提供的资料，";
      setInput(`${draftReference}生成可编辑的检测报告正文预览。仅作正文预览，不保存、不发布，不作缺少依据的检测判定。`);
    } else if (analysisSeed) {
      setInput(`请读取当前项目分析任务 ${analysisSeed} 的已接纳结果，解读已返回指标与图件，并指出需要复核的事项。`);
    } else if (navigated || previewSeeded.current) {
      setInput("");
    }
    previewSeeded.current = requestedPreview || !!analysisSeed;
    setBusy(false);
    setError(invalidSourceVersion ? "报告来源版本无效，请打开有效的报告对话。" : "");
    setNotice("");
    setRunId("");
    setRemoteRun(null);
    setStoppingRun("");
    stoppedRun.current = "";
    setBusinessRun(null);
    setDeliveryRetry(null);
    setDeliveryNoticeText("");
    setApprovals(null);
    setRunChecked(false);
    setSaveAnswer(null);
    openedRunPreview.current = "";
    setDocumentSaves({});
    if (invalidSourceVersion) {
      setLoading(false);
    } else if (initialThread) {
      setLoading(true);
      setThreadValid(false);
      setError("");
      setNotice("");
      void Promise.all([
        apiJson<ThreadRecord>(
          `/api/threads/${encodeURIComponent(initialThread)}`,
          { signal: current.signal },
        ),
        loadNdtHistoryPage(initialThread, current.signal),
      ])
        .then(([record, data]) => {
          if (current.signal.aborted) return;
          if (
            (record.metadata?.project_id ?? "") !== project ||
            record.metadata?.source !== "ndt-workbench" ||
            record.metadata?.ndt_mode !== mode
          )
            throw new Error(
              "此对话不属于当前项目或工作模式，请从最近对话重新打开。",
            );
          setTitle(
            typeof record.metadata?.title === "string"
              ? record.metadata.title
              : modes[mode],
          );
          if (project) {
            const boundSource = reportPreviewSource(record.metadata?.ndt_preview_source);
            if (boundSource) {
              if (selectedSource && (selectedSource.deliverable_id !== boundSource.deliverable_id || selectedSource.version_id !== boundSource.version_id)) {
                throw new Error("此对话绑定了另一报告版本，请打开对应的报告对话。");
              }
              setPreviewSource(boundSource);
              setDocumentPreview(true);
            }
          }
          setThreadValid(true);
          history.current = data;
          setHasEarlier(
            data.length === HISTORY_PAGE_SIZE && data[0]?.seq !== undefined,
          );
          setMessages(normalizeNdtMessages(data, historyRuns.current));
        })
        .catch((caught: unknown) => {
          if (leaveMissingThread(caught, initialThread, current.signal)) return;
          if (!current.signal.aborted) setError(String(caught));
        })
        .finally(() => {
          if (!current.signal.aborted) setLoading(false);
        });
    } else setLoading(false);
  }, [user.id, initialThread, project, mode, reload, clearAttachments, requestedPreview, previewFromUrl, sourceDraft, sourceVersion, expectsSourceVersion, analysisSeed]);
  useEffect(() => {
    if (!thread || !threadValid || (busy && !runId)) return;
    const current = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let reconnect: AbortController | null = null;
    let joinedRun = "";
    let joinedStatus = "";
    let streamRetryDelay = 3000;
    let streamRetryAt = 0;
    let lastEventSequence = -1;
    let pollRetryDelay = 3000;
    let observedActive = false;
    const deliveryDelay = createDeliveryBackoff();
    let live: LocalMessage | null = null;
    let output: ReturnType<typeof createTextFrameBuffer> | undefined;
    const savedHistory = createNdtLiveHistory();
    function visibleReply(run: RunRecord) {
      return localReply.current?.runId === run.run_id
        ? visibleMessages.current.find((item) => item.id === localReply.current?.messageId) : undefined;
    }
    function renderLive() {
      if (current.signal.aborted || !live) return;
      setMessages([...savedHistory(history.current, historyRuns.current, joinedRun), { ...live }]);
    }
    function joinRun(run: RunRecord) {
      if (run.run_id === stoppingRun) return;
      const preview = !!project && run.metadata?.ndt_document_preview === true;
      setDocumentPreview(preview);
      if (preview) {
        const boundSource = reportPreviewSource(run.metadata?.ndt_preview_source);
        if (boundSource) setPreviewSource(boundSource);
      }
      const sameRun = joinedRun === run.run_id;
      const samePause = (joinedStatus === "waiting_approval") === (run.status === "waiting_approval");
      if (sameRun && samePause && (run.status === "waiting_approval" || reconnect || Date.now() < streamRetryAt)) return;
      output?.flush();
      reconnect?.abort();
      if (!sameRun || !samePause) {
        streamRetryDelay = 3000;
        streamRetryAt = 0;
        if (!sameRun) lastEventSequence = -1;
      }
      const connection = new AbortController();
      reconnect = run.status === "waiting_approval" ? null : connection;
      joinedRun = run.run_id;
      joinedStatus = run.status;
      const saved = normalizeNdtMessages(history.current.filter((item) => item.run_id === run.run_id));
      if (!sameRun || !live) live = visibleReply(run) ?? {
        id: `running-${run.run_id}`, role: "assistant",
        content: saved.filter((item) => item.role === "assistant").at(-1)?.content ?? "",
        actions: saved.flatMap((item) => item.actions ?? []),
        execution: saved.reduce<ExecutionTrace | undefined>((value, item) => item.execution ? mergeExecutionTrace(value, item.execution) : value, undefined),
      };
      renderLive();
      if (run.status === "waiting_approval") return;
      let replayedText = false;
      let replayStarted = false;
      function startReplay() {
        if (replayStarted) return;
        replayStarted = true;
        setContextOutputBytes(0);
      }
      output = createTextFrameBuffer(connection.signal, (text, bytes) => {
        if (current.signal.aborted || !live) return;
        setContextOutputBytes((value) => value + bytes);
        live = { ...live, content: (replayedText ? live.content : "") + text };
        replayedText = true;
        renderLive();
      });
      const streamOutput = output;
      activeOutput.current = streamOutput;
      void streamRun({
        threadId: thread, agentId: "ndt", content: "",
        signal: connection.signal, resume: { runId: run.run_id },
        onExecution: (trace) => {
          if (current.signal.aborted || connection.signal.aborted || !live) return;
          streamOutput.flush(); startReplay();
          live = withExecution(live, trace);
          renderLive();
        },
        onEventId: (eventId) => {
          if (current.signal.aborted || connection.signal.aborted) return;
          // Bridge IDs carry a per-run sequence; replay and heartbeats are not new progress.
          const sequence = Number(/^\d+-(\d+)$/.exec(eventId)?.[1]);
          if (!Number.isSafeInteger(sequence) || sequence <= lastEventSequence) return;
          lastEventSequence = sequence;
          streamRetryDelay = 3000;
          streamRetryAt = 0;
          setError("");
        },
        onText: (chunk) => {
          if (current.signal.aborted || connection.signal.aborted || !live) return;
          startReplay();
          setError("");
          streamOutput.push(chunk);
        },
        onAction: (action) => {
          if (current.signal.aborted || connection.signal.aborted || !live) return;
          startReplay();
          streamOutput.flush();
          live = { ...live,
            actions: [...(live.actions ?? []).filter((old) => old.id !== action.id), action] };
          renderLive();
        },
        onApprovals: (value) => {
          if (!current.signal.aborted && !connection.signal.aborted) {
            streamOutput.flush();
            setApprovals(value);
          }
        },
        onContextBudget: (budget) => {
          if (!current.signal.aborted && !connection.signal.aborted) {
            streamOutput.flush();
            replayStarted = true;
            setContextBudget(budget); setContextOutputBytes(0);
          }
        },
      }).catch((caught: unknown) => {
        if (!current.signal.aborted && !connection.signal.aborted) {
          streamOutput.flush();
          setError(`${String(caught)}。正在重新连接原运行。`);
        }
      }).finally(() => {
        streamOutput.flush(); streamOutput.dispose();
        if (activeOutput.current === streamOutput) activeOutput.current = null;
        if (reconnect === connection) {
          reconnect = null;
          if (!current.signal.aborted && !connection.signal.aborted) {
            refreshRunOutputs(client, user.id, project, thread);
            streamRetryAt = Date.now() + streamRetryDelay;
            streamRetryDelay = Math.min(streamRetryDelay * 2, 30000);
          }
        }
      });
    }
    setRunChecked(false);
    async function poll() {
      try {
        const listedRuns = await apiJson<RunRecord[]>(
          `/api/threads/${encodeURIComponent(thread)}/runs`,
          { signal: current.signal },
        );
        if (current.signal.aborted) return;
        const runs = listedRuns.filter((run) => run.thread_id === thread);
        if (busy) {
          // Status reads also cover an initial POST whose final SSE frame/EOF
          // never arrives. Close that transport, then recover the same run.
          const streaming = runs.find((run) => run.run_id === runId);
          if (streaming && ["pending", "running"].includes(streaming.status)) observedActive = true;
          const progressed = observedActive || streaming?.status !== localReply.current?.previousStatus
            || (streaming?.ndt_delivery?.revision ?? 0) > (localReply.current?.previousRevision ?? 0);
          if (streaming && progressed && ["waiting_approval", "success", "error", "timeout", "interrupted"].includes(streaming.status)) {
            activeOutput.current?.flush();
            controller.current?.abort();
            controller.current = new AbortController();
            activeOutput.current = null;
            setBusy(false);
            refreshRunOutputs(client, user.id, project, thread);
          } else timer = setTimeout(() => void poll(), 3000);
          return;
        }
        const previousRuns = new Map(
          historyRuns.current.map((run) => [run.run_id, run.status]),
        );
        historyRuns.current = runs;
        const visibleRunIds = new Set(
          history.current.map((item) => item.run_id),
        );
        const newlyEndedVisibleRun = runs.some(
          (run) =>
            visibleRunIds.has(run.run_id) &&
            previousRuns.get(run.run_id) !== run.status &&
            ["success", "error", "timeout", "interrupted"].includes(run.status),
        );
        const newlySettledRun = runs.some((run) => previousRuns.has(run.run_id)
          && previousRuns.get(run.run_id) !== run.status
          && ["waiting_approval", "success", "error", "timeout", "interrupted"].includes(run.status));
        if (newlySettledRun && !current.signal.aborted)
          refreshRunOutputs(client, user.id, project, thread);
        const active =
          runs.find((run) => ["pending", "running", "waiting_approval"].includes(run.status)) ??
          null;
        const latest = [...runs].sort((a, b) =>
          (b.created_at ?? "").localeCompare(a.created_at ?? ""),
        )[0];
        const recoverable = !active && latest?.thread_id === thread && latest.can_resume_delivery === true ? latest : null;
        setDeliveryRetry(recoverable);
        if (
          !active &&
          latest &&
          ["error", "timeout", "interrupted"].includes(latest.status) &&
          !(latest.status === "interrupted" && latest.run_id === (stoppedRun.current || stoppingRun))
        ) {
          setError(recoverable ? "上次运行停在答复环节。" : latest.status === "timeout"
            ? "上次运行超时。" : "上次运行未完成。");
        }
        setRemoteRun(active);
        if (stoppingRun && !active && latest?.run_id === stoppingRun) {
          setStoppingRun("");
          setNotice(latest.status === "interrupted" ? "运行已停止。" : "");
        }
        if (active?.status === "waiting_approval") {
          const pending = await apiJson<RunApprovals>(`/api/threads/${encodeURIComponent(thread)}/runs/${encodeURIComponent(active.run_id)}/approvals`, { signal: current.signal });
          if (!current.signal.aborted) setApprovals(pending);
        } else setApprovals(null);
        let after = history.current.at(-1)?.seq;
        let historyUpdated = false;
        while (!current.signal.aborted) {
          const data = await loadNdtHistoryPage(thread, current.signal, {
            after,
          });
          if (current.signal.aborted) return;
          if (data.length) {
            historyUpdated = true;
            if (after === undefined)
              setHasEarlier(
                data.length === HISTORY_PAGE_SIZE && data[0]?.seq !== undefined,
              );
            history.current = mergeNdtHistory(history.current, data);
          }
          const next = data.at(-1)?.seq;
          if (
            data.length < HISTORY_PAGE_SIZE ||
            next === undefined ||
            next === after
          )
            break;
          after = next;
        }
        let delivery: DeliveryCheck | undefined;
        if (!active && latest && ["success", "error", "timeout", "interrupted"].includes(latest.status)) {
          if (!live) {
            live = visibleReply(latest) ?? null;
            if (live) joinedRun = latest.run_id;
          }
          output?.flush();
          reconnect?.abort();
          setDeliveryNoticeText("正在核对最终答复，稍后自动更新。");
          delivery = await checkRunDelivery(latest, history.current, current.signal);
          if (current.signal.aborted) return;
          const receipt = delivery.receipt;
          if (receipt) historyRuns.current = runs.map((run) => run.run_id === latest.run_id
            ? { ...run, ndt_delivery: receipt } : run);
          if (delivery.message) history.current = mergeNdtHistory(history.current, [delivery.message]);
        }
        const awaitingDelivery = delivery !== undefined && delivery.state !== "persisted";
        setDeliveryNoticeText(delivery && awaitingDelivery ? deliveryNotice(delivery) : "");
        if (active) {
          joinRun(active);
          if (live && historyUpdated) {
            const savedMessages = normalizeNdtMessages(history.current.filter((item) => item.run_id === active.run_id));
            const savedActions = savedMessages.flatMap((item) => item.actions ?? []);
            const actions = new Map((live.actions ?? []).map((action) => [action.id, action]));
            for (const action of savedActions)
              if (!actions.has(action.id) || action.status !== "running") actions.set(action.id, action);
            live = { ...live, actions: [...actions.values()] };
            for (const message of savedMessages)
              if (message.execution) live = withExecution(live, message.execution);
          }
          renderLive();
        } else if (awaitingDelivery) {
          // Unrelated history and a terminal run are not proof of its final reply.
          // Keep every already-visible chunk while the durable receipt is pending.
          if (live) renderLive();
          else if (historyUpdated || newlyEndedVisibleRun) setMessages(normalizeNdtMessages(history.current, historyRuns.current));
        } else if (!current.signal.aborted && (delivery?.state === "persisted" || historyUpdated || newlyEndedVisibleRun)) {
          output?.flush();
          reconnect?.abort();
          joinedRun = "";
          live = null;
          setMessages(normalizeNdtMessages(history.current, historyRuns.current));
        }
        setBusinessRun(!active && latest?.thread_id === thread && latest.status === "success" && latest.ndt_business_outcome
          ? latest
          : null);
        setRunChecked(true);
        pollRetryDelay = 3000;
        if (!current.signal.aborted && (active || awaitingDelivery || recoverable))
          timer = setTimeout(() => void poll(), active || !delivery || !latest ? 3000 : deliveryDelay(latest, delivery));
      } catch (caught) {
        if (leaveMissingThread(caught, thread, current.signal)) return;
        if (!current.signal.aborted) {
          setError(`${String(caught)}。正在重新读取运行状态。`);
          timer = setTimeout(() => void poll(), pollRetryDelay);
          pollRetryDelay = Math.min(pollRetryDelay * 2, 30000);
        }
      }
    }
    void poll();
    return () => {
      current.abort();
      reconnect?.abort();
      clearTimeout(timer);
    };
  }, [thread, busy, runId, reload, threadValid, project, mode, client, user.id, stoppingRun]);
  async function loadEarlier() {
    const before = history.current[0]?.seq;
    if (before === undefined || loadingEarlier || busy || !threadValid) return;
    const signal = controller.current!.signal;
    setLoadingEarlier(true);
    try {
      const data = await loadNdtHistoryPage(thread, signal, { before });
      if (signal.aborted) return;
      history.current = mergeNdtHistory(history.current, data);
      setMessages(normalizeNdtMessages(history.current, historyRuns.current));
      setHasEarlier(data.length === HISTORY_PAGE_SIZE);
    } catch (caught) {
      if (!signal.aborted) setError(String(caught));
    } finally {
      if (!signal.aborted) setLoadingEarlier(false);
    }
  }
  function changeRunOption(key: keyof RunOptions, enabled: boolean) {
    const options = { ...runOptions, [key]: enabled };
    setRunOptions(options);
    if (thread) saveRunOptions(runOptionsKey(user.id, project, mode, thread), options);
  }

  async function send(prompt?: string) {
    const signal = controller.current!.signal;
    const pendingFiles = project ? [] : standaloneFiles;
    const defaultText = project
      ? "请根据本次附件处理检测数据并回复。"
      : "请处理本次上传的文件并回复。";
    const content =
      (prompt ?? input).trim() ||
      (attachments.uploads.length || pendingFiles.length
        ? defaultText
        : "");
    const selected = attachments.uploads;
    if (
      !content ||
      attachments.uploading ||
      attachments.uploads.some((item) => !item.dataset) ||
      compressionSaving ||
      busy ||
      loading ||
      loadingEarlier ||
      !threadValid ||
      remoteRun ||
      (thread && !runChecked)
    )
      return;
    setBusy(true);
    setContextBudget(null);
    setContextOutputBytes(0);
    setError("");
    setNotice("");
    setRunId("");
    let currentThread = thread;
    let output: ReturnType<typeof createTextFrameBuffer> | undefined;
    try {
      if (!currentThread) {
        currentThread = createId();
        const created = await apiJson<ThreadRecord>("/api/threads", {
          method: "POST",
          signal,
          body: jsonBody({
            thread_id: currentThread,
            assistant_id: "ndt",
            metadata: {
              project_id: project,
              source: "ndt-workbench",
              ndt_mode: mode,
              title: content.slice(0, 60),
              ...(previewEnabled && previewSource ? { ndt_preview_source: previewSource } : {}),
            },
          }),
        });
        if (signal.aborted) return;
        createdThread.current = created.thread_id;
        saveRunOptions(runOptionsKey(user.id, project, mode, created.thread_id), runOptions);
        setThread(created.thread_id);
        setTitle(content.slice(0, 60));
        const query = new URLSearchParams(params.toString());
        query.set("project", project);
        query.set("mode", mode);
        query.set("thread", created.thread_id);
        // Publish client conversation state without starting a page transition.
        window.history.replaceState(null, "", `/workspace/ndt?${query}`);
        void client.invalidateQueries({
          queryKey: ["ndt", user.id, project, "recent-threads"],
        });
        currentThread = created.thread_id;
      }
      const uploaded: Array<{ filename: string; size: number }> = [];
      if (pendingFiles.length) {
        const result = await uploadFiles(currentThread, pendingFiles, signal);
        if (!result.success || result.files.length !== pendingFiles.length)
          throw new Error("会话文件上传未完成，请检查文件名与大小后重试");
        uploaded.push(...result.files);
      }
      const attachmentLabels = [
        ...selected.map(({ file, companion, dataset }) =>
          `${file.name}${companion ? ` + ${companion.name}` : ""} · v${dataset!.version}`),
        ...uploaded.map((file) => file.filename),
      ];
      const answerId = createId();
      setMessages((items) => [
        ...items,
        { id: createId(), role: "user", content, attachmentLabels },
        { id: answerId, role: "assistant", content: "" },
      ]);
      setInput("");
      output = createTextFrameBuffer(signal, (chunk, bytes) => {
        setContextOutputBytes((current) => current + bytes);
        setMessages((items) => items.map((item) =>
          item.id === answerId ? { ...item, content: item.content + chunk } : item,
        ));
      });
      const streamOutput = output;
      activeOutput.current = streamOutput;
      const runMetadata = { ...runOptions, ndt_web_search_enabled: effectiveWebSearchEnabled, ndt_document_preview: previewEnabled };
      await streamRun({
        threadId: currentThread,
        agentId: "ndt",
        onExecution: (trace) => {
          if (signal.aborted) return;
          streamOutput.flush();
          setMessages((items) => items.map((item) => item.id === answerId ? withExecution(item, trace) : item));
        },
        content,
        files: uploaded,
        attachmentLabels,
        context: {
          project_id: project,
          ndt_mode: mode,
          ...runMetadata,
          ...(previewEnabled && previewSource ? { ndt_preview_source: previewSource } : {}),
          ...(selected.length
            ? { ndt_dataset_attachments: attachmentReferences(selected) }
            : {}),
          ...(project && hasSelectedTemplate ? { ndt_template_refs: templateSelection } : {}),
          output_language: "zh-CN",
          ...(model ? { model_name: model } : {}),
        },
        signal,
        onRunId: (id) => {
          if (!signal.aborted) {
            localReply.current = { runId: id, messageId: answerId };
            setRunId(id);
            attachments.remember(currentThread, selected);
            clearAttachments();
            setTemplatePickerOpen(false);
            setTemplateSelection({});
            setStandaloneFiles([]);
          }
        },
        onApprovals: (value) => {
          if (!signal.aborted) {
            streamOutput.flush();
            setApprovals(value);
            if (value.approvals.some((item) => item.state === "pending"))
              setRemoteRun({ run_id: value.run_id, thread_id: currentThread, status: "waiting_approval", metadata: runMetadata });
          }
        },
        onText: (chunk) => {
          streamOutput.push(chunk);
        },
        onContextBudget: (budget) => {
          if (!signal.aborted) { streamOutput.flush(); setContextBudget(budget); setContextOutputBytes(0); }
        },
        onAction: (action: StreamAction) => {
          if (!signal.aborted) {
            streamOutput.flush();
            setMessages((items) =>
              items.map((item) =>
                item.id === answerId
                  ? {
                      ...item,
                      actions: [
                        ...(item.actions ?? []).filter(
                          (old) => old.id !== action.id,
                        ),
                        action,
                      ],
                    }
                  : item,
              ),
            );
          }
        },
      });
    } catch (caught) {
      if (!signal.aborted) {
        setError(`${String(caught)}。请重新读取对话确认运行状态，再继续提问。`);
        setInput(content);
      }
    } finally {
      output?.flush();
      output?.dispose();
      if (activeOutput.current === output) activeOutput.current = null;
      if (!signal.aborted) {
        setBusy(false);
        refreshRunOutputs(client, user.id, project, currentThread);
      }
    }
  }
  async function cancel() {
    const run = remoteRun?.run_id ?? runId;
    const scope = controller.current;
    if (!run || stoppingRun || !scope || scope.signal.aborted) return;
    setStoppingRun(run);
    try {
      await cancelRun(thread, run, scope.signal);
      if (scope.signal.aborted || controller.current !== scope) return;
      stoppedRun.current = run;
      activeOutput.current?.flush();
      approvalRequest.current?.abort();
      scope.abort();
      controller.current = new AbortController();
      setRunChecked(false);
      setBusy(false);
      setNotice("已请求停止，正在确认运行状态。");
      refreshRunOutputs(client, user.id, project, thread);
    } catch (caught) {
      if (!scope.signal.aborted) {
        setStoppingRun("");
        setError(String(caught));
      }
    }
  }

  async function decideApproval(option: string, instruction: string, key: string, selected?: ExecutionApproval) {
    const pending = approvals?.approvals.find((item) => item.state === "pending" && (!selected ||
      item.approval_id === selected.approval_id && item.revision === selected.revision));
    if (!pending || !approvals) throw new Error("该授权申请已更新");
    approvalRequest.current?.abort();
    const decision = new AbortController();
    approvalRequest.current = decision;
    const result = await apiJson<{ status: string; cursor?: string | null }>(
      `/api/threads/${encodeURIComponent(thread)}/runs/${encodeURIComponent(approvals.run_id)}/approvals/${encodeURIComponent(pending.approval_id)}/decision`,
      { method: "POST", signal: decision.signal, body: jsonBody({ option_id: option, revision: pending.revision, idempotency_key: key, instruction }) });
    const latest = await apiJson<RunApprovals>(`/api/threads/${encodeURIComponent(thread)}/runs/${encodeURIComponent(approvals.run_id)}/approvals`, { signal: decision.signal });
    if (decision.signal.aborted) return;
    setApprovals(latest);
    if (latest.approvals.some((item) => item.state === "pending")) return;
    if (!["pending", "running"].includes(result.status)) return;
    followRunSegment(approvals.run_id, result);
  }

  async function retryFinalAnswer() {
    if (deliveryRetry?.thread_id !== thread || !threadValid || busy || remoteRun) return;
    const originalRun = deliveryRetry.run_id;
    if (localReply.current?.runId === originalRun) localReply.current = { ...localReply.current,
      previousStatus: deliveryRetry.status, previousRevision: deliveryRetry.ndt_delivery?.revision };
    approvalRequest.current?.abort();
    const request = new AbortController();
    approvalRequest.current = request;
    setBusy(true);
    setError("");
    try {
      const result = await resumeRunDelivery(thread, originalRun, request.signal);
      if (request.signal.aborted) return;
      setDeliveryRetry(null);
      if (["pending", "running"].includes(result.status)) {
        followRunSegment(originalRun, result, true, deliveryRetry);
      } else {
        setBusy(false);
      }
    } catch (caught) {
      if (!request.signal.aborted) {
        setBusy(false);
        setError(`答复恢复状态尚未确认：${String(caught)}。正在核对原运行。`);
      }
    }
  }

  function followRunSegment(originalRun: string, result: { status: string; cursor?: string | null }, finalOnly = false, previousRun = historyRuns.current.find((run) => run.run_id === originalRun)) {
    activeOutput.current?.flush();
    controller.current?.abort();
    const current = new AbortController();
    controller.current = current;
    setBusy(true); setError("");
    setRemoteRun({ run_id: originalRun, thread_id: thread, status: result.status,
      metadata: historyRuns.current.find((run) => run.run_id === originalRun)?.metadata });
    const answerId = createId();
    localReply.current = { runId: originalRun, messageId: answerId,
      previousStatus: previousRun?.status, previousRevision: previousRun?.ndt_delivery?.revision };
    setRunId(originalRun);
    const assistant: LocalMessage = { id: answerId, role: "assistant", content: "" };
    if (finalOnly) {
      const original = normalizeNdtMessages(history.current.filter((item) => item.run_id === originalRun));
      const execution = original.find((item) => item.execution)?.execution;
      if (execution) assistant.execution = { ...execution, entries: execution.entries.filter((entry) => entry.kind !== "answer") };
      assistant.actions = original.flatMap((item) => item.actions ?? []);
      setMessages([...createNdtLiveHistory()(history.current, historyRuns.current, originalRun), assistant]);
    } else {
      setMessages((items) => {
        const previous = items.at(-1);
        if (previous?.role !== "assistant" || (previous.execution && previous.execution.run_id !== originalRun)) {
          return [...items, assistant];
        }
        return [...items.slice(0, -1), { ...previous, id: answerId, content: messageAnswerText(previous) }];
      });
    }
    let receivedText = false;
    const output = createTextFrameBuffer(current.signal, (chunk, bytes) => {
      setContextOutputBytes((value) => value + bytes);
      const firstChunk = !receivedText;
      receivedText = true;
      setMessages((items) => items.map((item) => item.id === answerId
        ? { ...item, content: item.content + (firstChunk && item.content ? "\n\n" : "") + chunk }
        : item));
    });
    activeOutput.current = output;
    void streamRun({ threadId: thread, agentId: "ndt", content: "", signal: current.signal,
      resume: { runId: originalRun, cursor: result.cursor },
      onExecution: (trace) => {
        if (current.signal.aborted) return;
        output.flush();
        // Replay snapshots already include the paused segment. Store them separately from new text deltas.
        setMessages((items) => items.map((item) => item.id === answerId
          ? { ...item, execution: mergeExecutionTrace(item.execution, trace) }
          : item));
      },
      onApprovals: (value) => { if (!current.signal.aborted) { output.flush(); setApprovals(value); } },
      onText: output.push,
      onContextBudget: (budget) => { if (!current.signal.aborted) { output.flush(); setContextBudget(budget); setContextOutputBytes(0); } },
      onAction: (action) => { if (!current.signal.aborted) { output.flush(); setMessages((items) => items.map((item) => item.id === answerId ? { ...item, actions: [...(item.actions ?? []).filter((old) => old.id !== action.id), action] } : item)); } },
    }).catch((caught: unknown) => { if (!current.signal.aborted) setError(`${String(caught)}。请重新读取对话确认运行状态。`); })
      .finally(() => {
        output.flush(); output.dispose();
        if (activeOutput.current === output) activeOutput.current = null;
        if (!current.signal.aborted) {
          setBusy(false);
          refreshRunOutputs(client, user.id, project, thread);
        }
      });
  }
  const composer = (
    <form
      className={`${styles.composer} ${chrome.composer}`}
      onSubmit={(e) => {
        e.preventDefault();
        void send();
      }}
    >
      {attachments.uploads.length > 0 && (
        <ul className={styles.attachments} aria-label="本次检测附件">
          {attachments.uploads.map((item) => (
            <li key={item.key}>
              <div>
                <span>
                  {item.file.name}
                  {item.companion || item.previous ? ` + ${item.companion?.name ?? item.previous?.filename}` : ""}
                </span>
                <small role={item.error ? "alert" : "status"}>
                  {item.error
                    ? `上传未确认：${item.error}`
                    : item.dataset
                      ? "已存入当前项目"
                      : "正在上传…"}
                </small>
              </div>
              {item.error && (
                <button
                  type="button"
                  disabled={busy || attachments.uploading}
                  onClick={() =>
                    void attachments.upload([item], controller.current!.signal)
                  }
                >
                  重试
                </button>
              )}
              <button
                type="button"
                className={styles.iconButton}
                aria-label={`移除附件 ${item.file.name}`}
                title="从本条消息移除，已保存的项目数据会保留"
                disabled={busy || attachments.uploading}
                onClick={() =>
                  attachments.setUploads((rows) =>
                    rows.filter((row) => row.key !== item.key),
                  )
                }
              >
                <X size={16} />
              </button>
            </li>
          ))}
        </ul>
      )}
      {standaloneFiles.length > 0 && (
        <ul className={styles.attachments} aria-label="本次会话文件">
          {standaloneFiles.map((file, index) => (
            <li key={`${file.name}:${index}`}>
              <div>{file.name}<small>发送时上传到当前会话</small></div>
              <button type="button" className={styles.iconButton} aria-label={`移除文件 ${file.name}`} disabled={busy}
                onClick={() => setStandaloneFiles((files) => files.filter((_, i) => i !== index))}>
                <X size={16} />
              </button>
            </li>
          ))}
        </ul>
      )}
      {!project && !!artifacts.data?.artifacts.length && (
        <ul className={styles.attachments} aria-label="会话生成文件">
          {artifacts.data.artifacts.map((file) => (
            <li key={file.path}>
              <a href={file.download_url} download>{file.name}</a>
            </li>
          ))}
        </ul>
      )}
      <textarea
        ref={composerInput}
        aria-label="发送给 NDT 助手"
        placeholder={thread ? "继续提问…" : "输入检测问题、波形复核或报告起草需求…"}
        value={input}
        rows={2}
        required={!attachments.uploads.length && !standaloneFiles.length}
        onChange={(e) => setInput(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            if (!loading) void send();
          }
        }}
      />
      {!!project && templatePickerOpen && (
        <ConversationTemplatePicker
          id={templatePickerId}
          owner={user.id}
          project={project}
          selection={templateSelection}
          disabled={busy || !!remoteRun || loading}
          onSelect={(kind, reference) => setTemplateSelection((current) => ({ ...current, [kind]: reference }))}
        />
      )}
      <div className={`${styles.composerToolbar} ${chrome.composerToolbar}`}>
        <div className={chrome.composerTools}>
        <label
          className={`${styles.iconButton} ${styles.uploadControl}`}
          title={
            project
              ? "上传检测文件，保存到当前项目"
              : "上传文件到当前会话"
          }
          data-disabled={attachments.uploading || busy}
        >
          <Paperclip size={18} aria-hidden="true" />
          <input
            className={styles.uploadInput}
            type="file"
            multiple
            disabled={attachments.uploading || busy}
            aria-label={project ? "检测附件文件" : "会话文件"}
            onChange={(event) => {
              const files = Array.from(event.currentTarget.files ?? []);
              event.currentTarget.value = "";
              if (!files.length) return;
              if (!project) {
                setStandaloneFiles((current) => [...current, ...files]);
                return;
              }
              try {
                const added = attachments.prepare(files, thread ?? undefined);
                setError("");
                void attachments.upload(added, controller.current!.signal);
              } catch (caught) {
                setError(String(caught));
              }
            }}
          />
        </label>
        <button
          type="button"
          className={styles.webSearchButton}
          aria-label="联网搜索"
          aria-pressed={effectiveWebSearchEnabled}
          title={`联网搜索已${effectiveWebSearchEnabled ? "开启" : "关闭"}`}
          disabled={busy || !!remoteRun || loading || previewEnabled}
          onClick={() => changeRunOption("ndt_web_search_enabled", !runOptions.ndt_web_search_enabled)}
        >
          <Globe size={17} aria-hidden="true" />
        </button>
        {!!project && (
          <button
            type="button"
            className={chrome.templateToggle}
            aria-expanded={templatePickerOpen}
            aria-controls={templatePickerOpen ? templatePickerId : undefined}
            data-selected={hasSelectedTemplate}
            disabled={busy || !!remoteRun || loading}
            onClick={() => setTemplatePickerOpen((open) => !open)}
          >
            <FileText size={15} aria-hidden="true" />
            {hasSelectedTemplate ? "模板已选" : "业务模板"}
          </button>
        )}
        <label className={styles.compressionToggle} title="在本轮预算内自动分配工具额度；关闭后追加额度由你确认。操作仍按当前任务授权与权限执行。">
          <input type="checkbox" role="switch" aria-label="自动分配工具额度" checked={effectiveAutoApproveTools}
            disabled={busy || !!remoteRun || loading}
            onChange={(event) => changeRunOption("ndt_auto_approve_tools", event.target.checked)} />
          自动分配额度
        </label>
        {!!project && <label className={styles.compressionToggle} title="生成可编辑的报告正文，本轮不保存或发布成果">
          <input type="checkbox" aria-label="仅生成报告正文" checked={previewEnabled}
            disabled={busy || !!remoteRun || loading}
            onChange={(event) => setDocumentPreview(event.target.checked)} />
          仅生成报告正文
        </label>}
        </div>
        <div className={chrome.composerActions}>
        <select className={chrome.modelPicker}
          aria-label="选择模型"
          value={model}
          onChange={(e) => setModel(e.target.value)}
          disabled={busy || !!remoteRun || models.isPending || compressionSaving}
        >
          <option value="">NDT 默认模型</option>
          {models.data?.models.map((item) => (
            <option key={item.name} value={item.name}>
              {item.display_name ?? item.name}
            </option>
          ))}
        </select>
        {(busy && runId) || remoteRun ? (
          <button
            className={`${styles.send} ${chrome.stop}`}
            type="button"
            aria-label="请求停止"
            title="请求停止"
            disabled={!!stoppingRun}
            onClick={() => void cancel()}
          >
            <Square size={15} aria-hidden="true" />
          </button>
        ) : (
          <button
            className={styles.send}
            aria-label={busy ? "处理中…" : "发送"}
            title={busy ? "处理中…" : "发送"}
            disabled={
              attachments.uploading ||
              attachments.uploads.some((item) => !item.dataset) ||
              compressionSaving ||
              busy ||
              !!remoteRun ||
              loading ||
              loadingEarlier ||
              (!!thread && !runChecked) ||
              (!input.trim() && !attachments.uploads.length && !standaloneFiles.length)
            }
          >
            {busy ? <LoaderCircle size={16} className={chrome.pendingSendIcon} aria-hidden="true" /> : <ArrowUp size={18} aria-hidden="true" />}
          </button>
        )}
        </div>
      </div>
    </form>
  );
  const pendingApprovals = approvals?.approvals.filter((item) => item.state === "pending") ?? [];
  const approvalWaiting = pendingApprovals.length > 0 || remoteRun?.status === "waiting_approval";
  useEffect(() => {
    if (thread) void client.invalidateQueries({ queryKey: ["ndt", user.id, project, "recent-threads"] });
  }, [approvalWaiting, client, thread, user.id, project]);
  const latestMessage = messages.at(-1);
  const previewRun = remoteRun?.run_id ?? runId;
  useEffect(() => {
    if (!previewEnabled || !canAutoOpenDocument || !threadValid || !(busy || remoteRun) || !previewRun
      || openedRunPreview.current === previewRun || saveAnswer || latestMessage?.role !== "assistant"
      || !splitDocumentMessage(messageAnswerText(latestMessage)).documents.length) return;
    openedRunPreview.current = previewRun;
    setSaveAnswer(latestMessage);
  }, [previewEnabled, canAutoOpenDocument, threadValid, busy, remoteRun, previewRun, saveAnswer, latestMessage]);
  const activeRun = saveAnswer?.execution?.run_id;
  const documentTurns = saveAnswer ? buildTurns(messages) : [];
  const activeDocument = saveAnswer && (documentTurns.find(({ assistant }) => assistant?.id === saveAnswer.id)?.assistant ??
    (activeRun ? documentTurns.find(({ assistant }) => assistant?.execution?.run_id === activeRun)?.assistant : undefined) ?? saveAnswer);
  function openDocument(answer: LocalMessage) {
    if (!canOpenDocument || canOpenDocument()) setSaveAnswer(answer);
  }
  const contextProgress = <ContextProgress key={`${user.id}:${project}:${mode}:${thread}:${model}`} owner={user.id} thread={thread} project={project} mode={mode}
    model={model} draft={input} enabled={threadValid && !loading} active={busy || !!remoteRun} webSearchEnabled={effectiveWebSearchEnabled}
    live={contextBudget} outputBytes={contextOutputBytes} onPressureChange={setContextPressure} />;
  const documentCanvas = saveAnswer && activeDocument && <DocumentDraftDialog key={`${user.id}:${project}:${thread}:${saveAnswer.id}`}
    message={{ ...activeDocument, id: saveAnswer.id }} owner={user.id} project={project} thread={thread}
    live={activeDocument === documentTurns.at(-1)?.assistant && (busy || !!remoteRun)}
    requestKeys={draftKeys.current} defaultKind={mode === "plan" ? "plan" : "report"} receipts={documentSaves}
    closeRef={closeDocument} onClose={() => setSaveAnswer(null)}
    onOpenSaved={openSavedDocument && ((id) => { setSaveAnswer(null); openSavedDocument(id); })}
    onSaved={(receipt, document, previewId, recovered) => {
      const key = `${thread}:${activeDocument.execution?.run_id ?? saveAnswer.id}:${document}`;
      setDocumentSaves((prior) => ({ ...prior, [key]: receipt }));
      if (previewId) void client.invalidateQueries({ queryKey: previewQueryKey(user.id, project, thread, previewId) });
      refreshRunOutputs(client, user.id, project, thread);
      setNotice(recovered ? "已从成果库核实保存版本。" : "正文草稿已保存。");
    }} />;
  const runStatus = stoppingRun ? "正在停止" : approvalWaiting ? "等待授权"
    : remoteRun?.status === "pending" ? "排队中" : busy || remoteRun ? "运行中" : "";
  function closeAnswerCanvas() {
    return !saveAnswer || closeDocument.current?.() === true;
  }
  function reloadConversation() {
    if (closeAnswerCanvas()) setReload((value) => value + 1);
  }
  function leaveConversation() {
    return closeAnswerCanvas() && (!canOpenDocument || canOpenDocument());
  }
  const heading = (
    <div className={chrome.threadHeader}>
      {currentProject && <span className={chrome.projectName} title={currentProject.name}>{currentProject.name}</span>}
      {currentProject && <ChevronRight size={13} aria-hidden="true" />}
      {thread ? <h1 title={title}>{title}</h1> : <strong>智能体工作台</strong>}
      {thread && runStatus && <span className={chrome.threadStatus} data-waiting={approvalWaiting}>
        {runStatus}
      </span>}
      {thread && <>
        <Link href="/workspace/ndt" className={styles.iconButton} aria-label="返回工作台首页" title="返回工作台首页"
          onNavigate={(event) => { if (!leaveConversation()) event.preventDefault(); }}>
          <House size={16} aria-hidden="true" />
        </Link>
        {error && <button type="button" className={styles.iconButton} aria-label="重新读取对话"
          title="重新读取对话" disabled={busy || loading} onClick={reloadConversation}>
          <RefreshCw size={15} aria-hidden="true" />
        </button>}
        <details className={chrome.threadActions}>
          <summary className={styles.iconButton} aria-label="会话操作" title="会话操作">
            <Ellipsis size={17} aria-hidden="true" />
          </summary>
          <div>
            <button type="button" onClick={(event) => {
              if (!leaveConversation()) return;
              event.currentTarget.closest("details")?.removeAttribute("open");
              newChat();
            }}><Plus size={15} aria-hidden="true" />另起对话</button>
            {!error && <button type="button" disabled={busy || loading} onClick={(event) => {
              event.currentTarget.closest("details")?.removeAttribute("open");
              reloadConversation();
            }}><RefreshCw size={15} aria-hidden="true" />重新读取对话</button>}
          </div>
        </details>
      </>}
    </div>
  );
  const conversation = (
    <section className={styles.conversation} aria-label="智能体对话">
      {thread ? (
          <div className={chrome.chatScroll} ref={chatBodyRef}>
            <div className={styles.chatColumn} ref={chatColumnRef}>
              {loading && <p role="status" className={chrome.loading}><LoaderCircle size={14} aria-hidden="true" />正在读取对话…</p>}
              {hasEarlier && (
                <button
                  type="button"
                  className={chrome.loadHistory}
                  disabled={loadingEarlier || busy}
                  onClick={() => void loadEarlier()}
                >
                  {loadingEarlier ? "正在读取…" : "加载更早的消息"}
                </button>
              )}
              <MessageList
                messages={withApprovalDecisions(messages, approvals)}
                prepareAssistantContent={visibleNdtAnswer}
                isRunning={busy || !!remoteRun}
                ndtPresentation
                awaitingApproval={approvalWaiting}
                assistantName="NDT 智能体"
                onRegenerate={
                  threadValid &&
                  !loading &&
                  !loadingEarlier &&
                  !busy &&
                  !compressionSaving &&
                  !remoteRun &&
                  !deliveryRetry &&
                  (!thread || runChecked)
                    ? (prompt) => void send(prompt)
                    : undefined
                }
                renderAssistantActions={(answer) => {
                  const text = messageAnswerText(answer);
                  const documents = splitDocumentMessage(text).documents;
                  if (!text.trim() || !project || documents.length) return null;
                  const label = "整理为成果";
                  return <button type="button" title={label} aria-label={label}
                    disabled={busy || !!remoteRun || !!saveAnswer} onClick={() => openDocument(answer)}>
                    <Save size={15} />
                  </button>;
                }}
                renderAssistantFooter={(answer) => {
                  const document = splitDocumentMessage(messageAnswerText(answer)).documents[0];
                  if (!document) return null;
                  const saved = documentSaves[`${thread}:${answer.execution?.run_id ?? answer.id}:0`];
                  let status = "正在编写正文…";
                  if (saved) status = `已保存为第 ${saved.version} 版`;
                  else if (document.complete) status = project ? "成果正文" : "会话正文预览";
                  return <div className={`${styles.documentEntry} ${chrome.documentEntry}`}>
                    <FileText size={22} aria-hidden="true" />
                    <div><strong>{documentTitle(document.content, document.kind)}</strong>
                      {document.complete && document.previewId && project
                        ? <PreviewSaveStatus owner={user.id} project={project} thread={thread} previewId={document.previewId} receipt={saved} />
                        : <span>{status}</span>}</div>
                    <button type="button" disabled={!!saveAnswer} onClick={() => openDocument(answer)}>在画布中查看</button>
                  </div>;
                }}
              />
              {pendingApprovals[0] && <ApprovalDialog key={approvals?.run_id}
                approval={pendingApprovals[0]} pending={pendingApprovals} count={pendingApprovals.length}
                disabled={!!stoppingRun} onDecision={decideApproval} />}
              {contextPressure && (
                <p className={styles.contextWarning} role="status">
                  上下文已达到输入预算的 {contextPressure}%，自动压缩已关闭。请开启自动压缩后继续对话。
                </p>
              )}
            </div>
          </div>
      ) : (
        <div className={chrome.welcomeScroll}>
          <div className={chrome.welcome}>
            <h1>工程结构无损检测大模型</h1>
            {!input.trim() && <section className={chrome.quickPrompts} aria-label="快捷提示">
              {starterPrompts.map(({ icon: Icon, label, text }) => (
                <button key={label} type="button" disabled={busy || loading} onClick={() => {
                  setInput(text);
                  composerInput.current?.focus();
                }}>
                  <Icon size={17} aria-hidden="true" />
                  <span><strong>{label}</strong><small>{text}</small></span>
                  <ArrowRight size={15} aria-hidden="true" />
                </button>
              ))}
            </section>}
          </div>
        </div>
      )}
      <div className={chrome.composerDock}>
      {models.error && (
        <p className={styles.messageNotice} role="status">
          模型列表读取失败，将使用后端默认模型。
          <button onClick={() => void models.refetch()}>重试</button>
        </p>
      )}
      {error && (
        <p className={styles.messageNotice} role="alert">
          {error}
          {!busy && !remoteRun && threadValid && deliveryRetry ? (
            <button type="button" onClick={() => void retryFinalAnswer()}>重试生成最终答复</button>
          ) : !busy && !remoteRun && threadValid && !deliveryNoticeText && (
            <button
              type="button"
              onClick={() => {
                const last = [...messages]
                  .reverse()
                  .find((item) => item.role === "user");
                if (last) setInput(last.content);
                setError("");
              }}
            >
              重新编辑并发送
            </button>
          )}
        </p>
      )}
      {deliveryNoticeText && <p className={styles.messageNotice} role="status">{deliveryNoticeText}</p>}
      {!busy && !remoteRun && businessRun?.thread_id === thread && businessRun.ndt_business_outcome
        && businessOutcomeMessages[businessRun.ndt_business_outcome.status] && (
        <p className={styles.messageNotice} role="status">
          {businessOutcomeMessages[businessRun.ndt_business_outcome.status]}
        </p>
      )}
      {notice && (
        <p className={styles.messageNotice} role="status">
          {notice}
        </p>
      )}
      {composer}
      </div>
    </section>
  );
  return (
    <>
      {renderHeader?.(heading, !!documentCanvas, closeAnswerCanvas)}
      {conversation}
      {renderSidePanel(contextProgress, documentCanvas)}
    </>
  );
}
