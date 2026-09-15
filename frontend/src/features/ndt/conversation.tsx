"use client";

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
import { apiJson, jsonBody } from "@/shared/api/client";

import { normalizeNdtMessages } from "./messages";
import type { NdtMode } from "./workbench";
import { modes } from "./workbench";

export function NdtConversation({
  project,
  mode,
}: {
  project: string;
  mode: NdtMode;
}) {
  const [threads, setThreads] = useState<ThreadRecord[]>([]);
  const [thread, setThread] = useState("");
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
    void apiJson<ThreadRecord[]>("/api/threads/search", {
      method: "POST",
      signal: current.signal,
      body: jsonBody({
        limit: 80,
        offset: 0,
        metadata: {
          project_id: project,
          source: "ndt-workbench",
          ndt_mode: mode,
        },
      }),
    })
      .then((data) => {
        if (!current.signal.aborted) setThreads(data);
      })
      .catch((caught: unknown) => {
        if (!current.signal.aborted) setError(String(caught));
      })
      .finally(() => {
        if (!current.signal.aborted) setLoading(false);
      });
    return () => current.abort();
  }, [project, mode]);
  useEffect(() => {
    if (!thread || busy) return;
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
  }, [thread, busy, reload]);
  async function select(value: string) {
    setThread(value);
    setReload((value) => value + 1);
    setMessages([]);
    setError("");
    setNotice("");
    setRemoteRun(null);
    if (!value) return;
    setLoading(true);
    const signal = controller.current!.signal;
    try {
      const data = await apiJson<Parameters<typeof normalizeMessages>[0]>(
        `/api/threads/${encodeURIComponent(value)}/messages`,
        { signal },
      );
      if (!signal.aborted) setMessages(normalizeNdtMessages(data));
    } catch (caught) {
      if (!signal.aborted) setError(String(caught));
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }
  async function send() {
    const signal = controller.current!.signal;
    const content = input.trim();
    if (!content || busy || remoteRun || (thread && !runChecked)) return;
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
        setThreads((items) => [created, ...items]);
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
      if (!signal.aborted) setBusy(false);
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
  return (
    <div>
      <label>
        项目对话
        <select
          aria-label="项目对话"
          value={thread}
          disabled={busy || loading}
          onChange={(e) => void select(e.target.value)}
        >
          <option value="">新对话</option>
          {threads.map((item) => (
            <option key={item.thread_id} value={item.thread_id}>
              {typeof item.metadata?.title === "string"
                ? item.metadata.title
                : item.thread_id}
            </option>
          ))}
        </select>
      </label>
      {loading && <p role="status">正在读取对话…</p>}
      {!messages.length && !loading && (
        <p>围绕当前项目进行{modes[mode]}。缺失参数会由助手请求补充。</p>
      )}
      <MessageList
        messages={messages}
        endRef={endRef}
        isRunning={busy || !!remoteRun}
        assistantName="NDT 助手"
      />
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void send();
        }}
      >
        <label>
          发送给 NDT 助手
          <textarea
            value={input}
            rows={3}
            required
            onChange={(e) => setInput(e.target.value)}
          />
        </label>
        <button
          disabled={
            busy ||
            !!remoteRun ||
            loading ||
            (!!thread && !runChecked) ||
            !input.trim()
          }
        >
          {busy || remoteRun ? "处理中…" : "发送"}
        </button>
        {((busy && runId) || remoteRun) && (
          <button type="button" onClick={() => void cancel()}>
            请求停止
          </button>
        )}
        {!busy && thread && (
          <button type="button" onClick={() => void select(thread)}>
            重新读取对话
          </button>
        )}
      </form>
      <p>回答为解释或草稿；工程结论与报告定稿仍需本人确认和验收。</p>
    </div>
  );
}
