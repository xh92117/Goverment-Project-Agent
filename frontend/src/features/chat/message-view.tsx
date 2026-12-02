"use client";

import {
  CheckCircle2Icon,
  CopyIcon,
  Loader2Icon,
  RefreshCwIcon,
  Trash2Icon,
  TriangleAlertIcon,
  WrenchIcon,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState, type RefObject } from "react";
import { toast } from "sonner";

import type { StreamAction } from "@/features/chat/api";
import { MarkdownRenderer } from "@/features/chat/markdown-renderer";
import { buildTurns } from "@/features/chat/message-turns";
import {
  prepareAssistantContent,
  stripEmoji,
} from "@/features/chat/message-utils";
import type { LocalMessage } from "@/features/chat/message-utils";
import type { AssistantCitation } from "@/features/chat/message-utils";
import { writeClipboardText } from "@/shared/lib/clipboard";

import { ExecutionTimeline } from "./execution-timeline";
import { executionText, hasCompleteExecutionAnswer } from "./execution-trace";

import styles from "./message-view.module.css";

function copyText(content: string, onCopied?: () => void) {
  void writeClipboardText(content).then(() => onCopied?.()).catch(() => undefined);
}

function UserMessage({
  message,
  onCopied,
  onDelete,
  onRegenerate,
}: {
  message: LocalMessage;
  onCopied?: () => void;
  onDelete?: () => void;
  onRegenerate?: () => void;
}) {
  return (
    <div className="msg user">
      <div className="msg-avatar">我</div>
      <div className="msg-body">
        <div className="msg-content">
          <p>{message.content}</p>
          {message.attachmentLabels?.length ? (
            <ul aria-label="附件">
              {message.attachmentLabels.map((label, index) => (
                <li key={index}>{label}</li>
              ))}
            </ul>
          ) : null}
        </div>
        <div className="user-message-actions" aria-label="用户消息操作">
          <button
            type="button"
            title="复制消息"
            onClick={() => copyText(message.content, onCopied)}
          >
            <CopyIcon />
            复制
          </button>
          <button
            type="button"
            title="删除本轮消息"
            disabled={!onDelete}
            onClick={onDelete}
          >
            <Trash2Icon />
            删除
          </button>
          <button
            type="button"
            title="重新生成回答"
            disabled={!onRegenerate}
            onClick={onRegenerate}
          >
            <RefreshCwIcon />
            重新生成
          </button>
        </div>
      </div>
    </div>
  );
}

function StreamActionIcon({ action }: { action: StreamAction }) {
  if (action.status === "completed" || action.status === "no_results") return <CheckCircle2Icon size={14} />;
  if (action.status === "error") return <TriangleAlertIcon size={14} />;
  if (action.status === "unconfirmed") return <TriangleAlertIcon size={14} />;
  if (action.status === "running") return <Loader2Icon size={14} />;
  return <WrenchIcon size={14} />;
}

function streamActionSummary(actions: StreamAction[]) {
  const running = actions.filter(
    (action) => action.status === "running",
  ).length;
  const errors = actions.filter((action) => action.status === "error").length;
  const unconfirmed = actions.filter(
    (action) => action.status === "unconfirmed",
  ).length;
  const waiting = actions.filter(
    (action) => action.status === "waiting",
  ).length;
  if (running) return `${running} 个进行中`;
  if (errors) return `${errors} 个失败`;
  if (unconfirmed) return `${unconfirmed} 项结果未确认`;
  if (waiting) return `${waiting} 项待补充参数`;
  return "已完成";
}

function StreamActionList({
  actions,
  isStreaming,
  compact = false,
}: {
  actions: StreamAction[];
  isStreaming?: boolean;
  compact?: boolean;
}) {
  const hasRunningAction = actions.some(
    (action) => action.status === "running",
  );
  const shouldForceOpen = !compact && (isStreaming === true || hasRunningAction);
  const [open, setOpen] = useState(shouldForceOpen);

  useEffect(() => {
    setOpen(shouldForceOpen);
  }, [shouldForceOpen]);

  return (
    <details
      className="stream-action-panel"
      open={open}
      onToggle={(event) =>
        setOpen(shouldForceOpen ? true : event.currentTarget.open)
      }
    >
      <summary>
        <span className="stream-action-summary-main">
          <WrenchIcon size={14} />
          工具调用过程
        </span>
        <span className="stream-action-summary-meta">
          {actions.length} 项 · {streamActionSummary(actions)}
        </span>
      </summary>
      <div className="stream-action-list" aria-label="运行步骤">
        {actions.map((action) => (
          <div key={action.id} className={`stream-action ${action.status}`}>
            <span className="stream-action-icon">
              <StreamActionIcon action={action} />
            </span>
            <span className="stream-action-text">
              <span className="stream-action-title">{action.title}</span>
              {action.detail ? (
                <span className="stream-action-detail">{action.detail}</span>
              ) : null}
            </span>
          </div>
        ))}
      </div>
    </details>
  );
}

function CitationList({ citations }: { citations: AssistantCitation[] }) {
  if (!citations.length) return null;
  return (
    <div className="citation-list">
      <div className="citation-list-title">回答中提到的引用（未核验）</div>
      <div className="citation-items">
        {citations.map((citation, index) => (
          <div
            key={`${citation.kind}-${citation.title}-${index}`}
            className={`citation-item ${citation.kind}`}
          >
            <span className="citation-kind">
              {citation.kind === "knowledge" ? "知识库标记" : citation.href ? "网页链接" : "引用标记"}
            </span>
            <span className="citation-main">
              {citation.href ? (
                <a href={citation.href} target="_blank" rel="noreferrer">
                  {citation.title}
                </a>
              ) : (
                citation.title
              )}
              {citation.detail ? (
                <span className="citation-detail">{citation.detail}</span>
              ) : null}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

function AssistantMessage({
  assistantName,
  message,
  userPrompt,
  assistantIds,
  isStreaming,
  onRegenerate,
  onCopied,
  actions,
  footer,
  prepareContent,
  ndtPresentation = false,
  awaitingApproval = false,
}: {
  actions?: React.ReactNode;
  footer?: React.ReactNode;
  prepareContent?: (content: string, userPrompt?: string) => string;
  assistantName: string;
  message: LocalMessage;
  userPrompt?: string;
  assistantIds: string[];
  isStreaming?: boolean;
  onRegenerate?: (prompt: string, assistantIds: string[]) => void;
  onCopied?: () => void;
  ndtPresentation?: boolean;
  awaitingApproval?: boolean;
}) {
  const entries = message.execution?.entries;
  const answer = entries?.filter((entry) => entry.kind === "answer" && entry.actor_id === "lead").at(-1);
  const toolsRunning = Boolean(entries?.some((entry) => (entry.kind === "tool" || entry.kind === "task")
    && ["queued", "preparing", "running"].includes(entry.status))) || Boolean(message.actions?.some((action) => action.status === "running"));
  const text = ndtPresentation && !message.content.trim() && message.execution
    ? executionText(message.execution)
    : message.content;
  const visibleContent = useMemo(
    () => prepareContent?.(text, userPrompt) ?? text,
    [text, userPrompt, prepareContent],
  );
  const assistant = useMemo(
    () => prepareAssistantContent(stripEmoji(visibleContent)),
    [visibleContent],
  );
  const markdown = useMemo(() => (
    <MarkdownRenderer
      content={assistant.content}
      isStreaming={isStreaming}
      onCopied={onCopied}
    />
  ), [assistant.content, isStreaming, onCopied]);
  const canRegenerate = Boolean(userPrompt && onRegenerate);
  const useTraceAnswer = hasCompleteExecutionAnswer(message.execution)
    || (!message.content.trim() && Boolean(message.execution?.entries.some((entry) => entry.kind === "answer" && entry.text?.trim())));
  const actionPanel = message.actions?.length ? (
    <StreamActionList actions={message.actions} isStreaming={isStreaming && !awaitingApproval} compact={ndtPresentation} />
  ) : null;

  const hasAnswer = Boolean(assistant.content.trim());
  const renderedDelta = answer?.status === "running" || (!answer && !toolsRunning);
  let phase: "waiting" | "settled" | "streaming" | "working" = "settled";
  if (awaitingApproval) phase = "waiting";
  else if (isStreaming) phase = hasAnswer && renderedDelta ? "streaming" : "working";
  const controls = (
    <div className="answer-actions" role="group" aria-label="回答操作">
      {actions}
      <button
        type="button"
        title="复制回答"
        disabled={ndtPresentation && !hasAnswer}
        onClick={() => copyText(visibleContent, onCopied)}
      >
        <CopyIcon />
      </button>
      <button
        type="button"
        title="重新生成"
        disabled={!canRegenerate}
        onClick={() => {
          if (userPrompt) onRegenerate?.(userPrompt, assistantIds);
        }}
      >
        <RefreshCwIcon />
      </button>
    </div>
  );

  if (ndtPresentation) {
    const status = {
      waiting: "等待授权",
      working: toolsRunning ? "正在调用工具" : "正在处理",
      streaming: "正在流式输出…",
      settled: answer?.status === "completed" ? "已完成" : "",
    }[phase];
    return (
      <div className={`msg ai ${styles.ndtAssistant}`} data-ndt-assistant="" data-response-phase={phase}>
        <div className={styles.ndtAvatar} aria-hidden="true">检</div>
        <div className={`msg-body ${styles.ndtBody}`}>
          <div className={styles.ndtMeta}>
            <strong>{assistantName}</strong>
            {status && <span className={styles.ndtStatus} role={phase === "settled" ? undefined : "status"}>{status}</span>}
          </div>
          {message.execution ? <ExecutionTimeline trace={message.execution} compact streamingAnswer={phase === "streaming"} /> : actionPanel}
          <div className={`msg-content ${styles.ndtAnswer}`} data-ndt-answer="" data-streaming={phase === "streaming"}>
            {hasAnswer ? <MarkdownRenderer content={assistant.content} isStreaming={phase === "streaming"} onCopied={onCopied} /> :
              phase === "settled" && !message.execution && !actionPanel ? <span className="stream-placeholder">未生成完整回答，请继续或重新生成。</span> : null}
          </div>
          <CitationList citations={assistant.citations} />
          {footer}
          {phase === "settled" && (hasAnswer || canRegenerate) && controls}
        </div>
      </div>
    );
  }

  return (
    <div
      className={["msg", "ai", isStreaming && "streaming"]
        .filter(Boolean)
        .join(" ")}
    >
      <div className="msg-avatar">
        {assistantName === "NDT 助手" ? "检" : "策"}
      </div>
      <div className="msg-body">
        <div className="answer-box">
          <div className="answer-head">
            <div className="msg-name">{assistantName}</div>
            {controls}
          </div>
          {message.execution ? <ExecutionTimeline trace={message.execution} renderAnswer={(entry) => {
            if (!useTraceAnswer) return null;
            const content = prepareContent?.(entry.text ?? "", userPrompt) ?? entry.text ?? "";
            const part = prepareAssistantContent(stripEmoji(content));
            return <><div className="msg-content"><MarkdownRenderer content={part.content} isStreaming={entry.status === "running"} onCopied={onCopied} /></div><CitationList citations={part.citations} /></>;
          }} /> : null}
          {(assistant.content || !isStreaming || !message.execution) && !useTraceAnswer ? <>
          {isStreaming && !message.execution ? actionPanel : null}
          <div className="msg-content">
            {assistant.content ? (
              markdown
            ) : (
              <span className="stream-placeholder">
                {isStreaming
                  ? "正在生成回答..."
                  : "未生成完整回答，请继续或重新生成。"}
              </span>
            )}
          </div>
          <CitationList citations={assistant.citations} />
          {!isStreaming && !message.execution ? actionPanel : null}
          </> : null}
          {footer}
        </div>
      </div>
    </div>
  );
}

export function MessageList({
  assistantName = "智策助手",
  messages,
  endRef,
  isRunning = false,
  onRegenerate,
  onDeleteMessages,
  renderAssistantActions,
  renderAssistantFooter,
  prepareAssistantContent: prepareContent,
  ndtPresentation = false,
  awaitingApproval = false,
}: {
  renderAssistantActions?: (message: LocalMessage) => React.ReactNode;
  renderAssistantFooter?: (message: LocalMessage) => React.ReactNode;
  prepareAssistantContent?: (content: string, userPrompt?: string) => string;
  assistantName?: string;
  messages: LocalMessage[];
  endRef?: RefObject<HTMLDivElement | null>;
  isRunning?: boolean;
  ndtPresentation?: boolean;
  awaitingApproval?: boolean;
  onRegenerate?: (prompt: string, assistantIds: string[]) => void;
  onDeleteMessages?: (messageIds: string[]) => void;
}) {
  const turns = buildTurns(messages);
  const [copyToastVisible, setCopyToastVisible] = useState(false);
  const [copyToastTick, setCopyToastTick] = useState(0);

  const showCopiedToast = useCallback(() => {
    if (ndtPresentation) {
      toast.success("已复制");
      return;
    }
    setCopyToastVisible(true);
    setCopyToastTick((tick) => tick + 1);
  }, [ndtPresentation]);

  useEffect(() => {
    if (!copyToastVisible) return undefined;
    const handle = window.setTimeout(() => setCopyToastVisible(false), 1300);
    return () => window.clearTimeout(handle);
  }, [copyToastVisible, copyToastTick]);

  return (
    <div className={`messages${ndtPresentation ? ` ${styles.ndtMessages}` : ""}`}>
      {turns.map((turn, index) => (
        <div key={turn.id} className="message-turn">
          {turn.user ? (
            <UserMessage
              message={turn.user}
              onCopied={showCopiedToast}
              onDelete={
                onDeleteMessages
                  ? () =>
                      onDeleteMessages([turn.user!.id, ...turn.assistantIds])
                  : undefined
              }
              onRegenerate={
                onRegenerate && !isRunning
                  ? () => onRegenerate(turn.user!.content, turn.assistantIds)
                  : undefined
              }
            />
          ) : null}
          {turn.assistant ? (
            <AssistantMessage
              assistantName={assistantName}
              message={turn.assistant}
              userPrompt={turn.user?.content}
              assistantIds={turn.assistantIds}
              isStreaming={isRunning && index === turns.length - 1}
              awaitingApproval={awaitingApproval && index === turns.length - 1}
              ndtPresentation={ndtPresentation}
              onRegenerate={isRunning ? undefined : onRegenerate}
              actions={renderAssistantActions?.(turn.assistant)}
              footer={renderAssistantFooter?.(turn.assistant)}
              prepareContent={prepareContent}
              onCopied={showCopiedToast}
            />
          ) : null}
        </div>
      ))}
      {copyToastVisible ? (
        <div className="copy-toast" role="status" aria-live="polite">
          已复制
        </div>
      ) : null}
      <div ref={endRef} />
    </div>
  );
}
