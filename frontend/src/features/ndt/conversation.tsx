"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowUp,
  BookOpen,
  Bot,
  ChartNoAxesCombined,
  FileText,
  House,
  Paperclip,
  Plus,
  RefreshCw,
  Square,
} from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import {
  cancelRun,
  streamRun,
  type RunRecord,
  type StreamAction,
  type ThreadRecord,
} from "@/features/chat/api";
import {
  type normalizeMessages,
  type LocalMessage,
} from "@/features/chat/message-utils";
import { MessageList } from "@/features/chat/message-view";
import { loadModels } from "@/features/settings/api";
import { apiJson, jsonBody } from "@/shared/api/client";

import { useNdtWorkspace } from "./agentic-shell";
import { normalizeNdtMessages } from "./messages";
import { modes } from "./workbench";
import type { NdtMode } from "./workbench";

import styles from "./agentic.module.css";

export function NdtConversation({
  project,
  mode,
  initialThread = "",
}: {
  project: string;
  mode: NdtMode;
  initialThread?: string;
}) {
  const { user, href, newChat } = useNdtWorkspace();
  const router = useRouter();
  const params = useSearchParams();
  const client = useQueryClient();
  const models = useQuery({ queryKey: ["models"], queryFn: loadModels });
  const [model, setModel] = useState("");
  const modelName = model || (models.data?.models[0]?.name ?? "");
  const [thread, setThread] = useState(initialThread);
  const [threadValid, setThreadValid] = useState(!initialThread);
  const [title, setTitle] = useState(modes[mode] as string);
  const [messages, setMessages] = useState<LocalMessage[]>([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [runId, setRunId] = useState("");
  const [notice, setNotice] = useState("");
  const [runChecked, setRunChecked] = useState(false);
  const [reload, setReload] = useState(0);
  const [remoteRun, setRemoteRun] = useState<RunRecord | null>(null);
  const controller = useRef<AbortController | null>(null);
  const endRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const current = new AbortController();
    controller.current = current;
    if (initialThread) {
      setLoading(true);
      setThreadValid(false);
      setError("");
      setNotice("");
      void Promise.all([
        apiJson<ThreadRecord>(
          `/api/threads/${encodeURIComponent(initialThread)}`,
          { signal: current.signal },
        ),
        apiJson<Parameters<typeof normalizeMessages>[0]>(
          `/api/threads/${encodeURIComponent(initialThread)}/messages`,
          { signal: current.signal },
        ),
      ])
        .then(([record, data]) => {
          if (current.signal.aborted) return;
          if (
            record.metadata?.project_id !== project ||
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
          setThreadValid(true);
          setMessages(normalizeNdtMessages(data));
        })
        .catch((caught: unknown) => {
          if (!current.signal.aborted) setError(String(caught));
        })
        .finally(() => {
          if (!current.signal.aborted) setLoading(false);
        });
    } else setLoading(false);
    return () => current.abort();
    // The parent remounts on explicit navigation; a newly created thread keeps its stream.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [project, mode, reload]);
  useEffect(() => {
    if (!thread || busy || !threadValid) return;
    const current = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let wasActive = false;
    setRunChecked(false);
    async function poll() {
      try {
        const runs = await apiJson<RunRecord[]>(
          `/api/threads/${encodeURIComponent(thread)}/runs`,
          { signal: current.signal },
        );
        if (current.signal.aborted) return;
        const active =
          runs.find((run) => ["pending", "running"].includes(run.status)) ??
          null;
        setRemoteRun(active);
        setRunChecked(true);
        if (active || wasActive) {
          const data = await apiJson<Parameters<typeof normalizeMessages>[0]>(
            `/api/threads/${encodeURIComponent(thread)}/messages`,
            { signal: current.signal },
          );
          if (!current.signal.aborted) setMessages(normalizeNdtMessages(data));
        }
        wasActive = !!active;
        if (!current.signal.aborted && active)
          timer = setTimeout(() => void poll(), 3000);
      } catch (caught) {
        if (!current.signal.aborted) setError(String(caught));
      }
    }
    void poll();
    return () => {
      current.abort();
      clearTimeout(timer);
    };
  }, [thread, busy, reload, threadValid]);
  async function send() {
    const signal = controller.current!.signal;
    const content = input.trim();
    if (
      !content ||
      busy ||
      loading ||
      !threadValid ||
      remoteRun ||
      (thread && !runChecked)
    )
      return;
    setBusy(true);
    setError("");
    setNotice("");
    setRunId("");
    let currentThread = thread;
    try {
      if (!currentThread) {
        currentThread = crypto.randomUUID();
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
            },
          }),
        });
        if (signal.aborted) return;
        setThread(created.thread_id);
        setTitle(content.slice(0, 60));
        const query = new URLSearchParams(params.toString());
        query.set("project", project);
        query.set("mode", mode);
        query.set("thread", created.thread_id);
        router.replace(`/workspace/ndt?${query}`, { scroll: false });
        void client.invalidateQueries({
          queryKey: ["ndt", user.id, project, "recent-threads"],
        });
        currentThread = created.thread_id;
      }
      const answerId = crypto.randomUUID();
      setMessages((items) => [
        ...items,
        { id: crypto.randomUUID(), role: "user", content },
        { id: answerId, role: "assistant", content: "" },
      ]);
      setInput("");
      await streamRun({
        threadId: currentThread,
        agentId: "ndt",
        content,
        context: {
          project_id: project,
          ndt_mode: mode,
          output_language: "zh-CN",
          ...(modelName ? { model_name: modelName } : {}),
        },
        signal,
        onRunId: (id) => {
          if (!signal.aborted) setRunId(id);
        },
        onText: (chunk) => {
          if (!signal.aborted)
            setMessages((items) =>
              items.map((item) =>
                item.id === answerId
                  ? { ...item, content: item.content + chunk }
                  : item,
              ),
            );
        },
        onAction: (action: StreamAction) => {
          if (!signal.aborted)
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
        },
      });
    } catch (caught) {
      if (!signal.aborted) {
        setError(`${String(caught)}。请重新读取对话确认运行状态，再继续提问。`);
        setInput(content);
      }
    } finally {
      if (!signal.aborted) {
        setBusy(false);
        void client.invalidateQueries({
          queryKey: ["ndt", user.id, project, "deliverables"],
        });
      }
    }
  }
  async function cancel() {
    try {
      const result = await cancelRun(thread, remoteRun?.run_id ?? runId);
      if (!controller.current?.signal.aborted)
        setNotice(`运行状态：${result.status}`);
    } catch (caught) {
      if (!controller.current?.signal.aborted) setError(String(caught));
    }
  }
  const composer = (
    <form
      className={styles.composer}
      onSubmit={(e) => {
        e.preventDefault();
        void send();
      }}
    >
      <textarea
        aria-label="发送给 NDT 助手"
        placeholder={
          thread ? "继续提问…" : `请输入您的问题，开始${modes[mode]}…`
        }
        value={input}
        rows={thread ? 2 : 3}
        required
        onChange={(e) => setInput(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            if (!loading) void send();
          }
        }}
      />
      <div className={styles.composerToolbar}>
        <Link
          className={styles.iconButton}
          href={href("/workspace/ndt/data")}
          title="上传检测数据"
          aria-label="上传检测数据"
        >
          <Paperclip size={18} />
        </Link>
        <select
          aria-label="选择模型"
          value={modelName}
          onChange={(e) => setModel(e.target.value)}
          disabled={busy || !!remoteRun || models.isPending}
        >
          {!models.data?.models.length && (
            <option value="">
              {models.isPending ? "读取模型…" : "后端默认模型"}
            </option>
          )}
          {models.data?.models.map((item) => (
            <option key={item.name} value={item.name}>
              {item.display_name ?? item.name}
            </option>
          ))}
        </select>
        {(busy && runId) || remoteRun ? (
          <button
            className={styles.send}
            type="button"
            aria-label="请求停止"
            title="请求停止"
            onClick={() => void cancel()}
          >
            <Square size={15} />
          </button>
        ) : (
          <button
            className={styles.send}
            aria-label={busy ? "处理中…" : "发送"}
            title="发送"
            disabled={
              busy ||
              !!remoteRun ||
              loading ||
              (!!thread && !runChecked) ||
              !input.trim()
            }
          >
            <ArrowUp size={18} />
          </button>
        )}
      </div>
    </form>
  );
  const icons = {
    qa: BookOpen,
    plan: FileText,
    analysis: ChartNoAxesCombined,
    report: FileText,
  };
  return (
    <section className={styles.conversation} aria-label={modes[mode]}>
      {thread && (
        <header className={styles.conversationHeader}>
          <span className={styles.modeTag}>{modes[mode]}</span>
          <h1>{title}</h1>
          <button
            className={styles.iconButton}
            aria-label="返回工作台首页"
            title="返回工作台首页"
            onClick={newChat}
          >
            <House size={17} />
          </button>
          <button
            className={styles.iconButton}
            aria-label="另起对话"
            title="新建对话"
            onClick={newChat}
          >
            <Plus size={17} />
          </button>
          <button
            className={styles.iconButton}
            aria-label="重新读取对话"
            title="重新读取对话"
            disabled={busy || loading}
            onClick={() => setReload((value) => value + 1)}
          >
            <RefreshCw size={16} />
          </button>
        </header>
      )}
      {thread ? (
        <>
          <div className={styles.chatBody}>
            {loading && <p role="status">正在读取对话…</p>}
            <MessageList
              messages={messages}
              endRef={endRef}
              isRunning={busy || !!remoteRun}
              assistantName="NDT 助手"
            />
          </div>
          <div className={styles.composerArea}>{composer}</div>
        </>
      ) : (
        <div className={styles.home}>
          <div className={styles.homeHeading}>
            <Bot size={40} />
            <h1>工程结构无损检测大模型</h1>
          </div>
          {composer}
          <nav className={styles.modeCards} aria-label="工作模式">
            {(Object.keys(modes) as NdtMode[]).map((key) => {
              const Icon = icons[key];
              return (
                <button
                  key={key}
                  title={modes[key]}
                  aria-label={modes[key]}
                  aria-pressed={mode === key}
                  onClick={() =>
                    router.push(
                      href("/workspace/ndt", {
                        mode: key,
                        session: crypto.randomUUID(),
                      }),
                    )
                  }
                >
                  <Icon size={23} />
                </button>
              );
            })}
          </nav>
          <p className={styles.modeLabel}>{modes[mode]}</p>
        </div>
      )}
      {models.error && (
        <p className={styles.messageNotice} role="status">
          模型列表读取失败，将使用后端默认模型。
          <button onClick={() => void models.refetch()}>重试</button>
        </p>
      )}
      {error && (
        <p className={styles.messageNotice} role="alert">
          {error}
        </p>
      )}
      {notice && (
        <p className={styles.messageNotice} role="status">
          {notice}
        </p>
      )}
    </section>
  );
}
