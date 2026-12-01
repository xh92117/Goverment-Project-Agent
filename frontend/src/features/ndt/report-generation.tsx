"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";

import { toolLabel, type ExecutionApproval } from "@/features/chat/api";
import { ExecutionTimeline } from "@/features/chat/execution-timeline";
import { MarkdownRenderer } from "@/features/chat/markdown-renderer";

import type { NdtDeliverable } from "./api";
import { ApprovalDialog } from "./approval-dialog";
import { visibleNdtAnswer } from "./messages";
import { initialGenerationState, readGenerationTask, ReportGenerationSession, type ReportGenerationState, type ReportGenerationTask } from "./report-generation-session";

import styles from "./report-generation.module.css";

export function useReportGeneration(owner: string, project: string, deliverable: string, onUpdated: () => void) {
  const session = useRef<ReportGenerationSession | null>(null);
  const [state, setState] = useState<ReportGenerationState>(initialGenerationState);
  const updated = useRef(onUpdated);
  updated.current = onUpdated;
  useEffect(() => {
    const key = `ndt-report-generation:${JSON.stringify([owner, project, deliverable])}`;
    const current = new ReportGenerationSession(project, deliverable, setState, (task) => {
      try { sessionStorage.setItem(key, JSON.stringify(task)); } catch { /* The mounted session still owns the original task. */ }
    }, () => updated.current());
    session.current = current;
    let saved: ReportGenerationTask | null = null;
    try { saved = readGenerationTask(sessionStorage.getItem(key)); } catch { /* Storage may be unavailable. */ }
    current.restore(saved);
    return () => {
      current.dispose();
      if (session.current === current) session.current = null;
    };
  }, [owner, project, deliverable]);
  return {
    state,
    start: async (saved: NdtDeliverable, resultIds: string[]) => {
      if (!session.current) throw new Error("正在读取报告生成状态，请稍后重试");
      await session.current.start(saved, resultIds);
    },
    refresh: () => session.current?.refresh(),
    resumeDelivery: () => session.current?.resumeDelivery(),
    decide: (option: string, instruction: string, key: string, selected?: ExecutionApproval) =>
      session.current?.decide(option, instruction, key, selected) ?? Promise.resolve(),
  };
}

export function ReportGenerationStatus({ project, generation }: {
  project: string;
  generation: ReturnType<typeof useReportGeneration>;
}) {
  const { state } = generation;
  if (!state.task) return null;
  const pending = state.approvals?.approvals.filter((item) => item.state === "pending") ?? [];
  const query = new URLSearchParams({ project, mode: "report", thread: state.task.threadId });
  return <section className={styles.generation} aria-label="报告生成状态" aria-busy={state.active}>
    <div className={styles.header}>
      <strong>报告编制</strong>
      <Link href={`/workspace/ndt?${query}`}>在工作台查看原任务</Link>
      <button type="button" onClick={() => void generation.refresh()}>核对状态</button>
      {state.canResumeDelivery && <button type="button" onClick={() => void generation.resumeDelivery()}>重试生成最终答复</button>}
    </div>
    <p role="status" aria-live="polite">{state.message}</p>
    {state.answer && <MarkdownRenderer content={visibleNdtAnswer(state.answer)} />}
    {state.canStart && state.status !== "not_started" && !state.answer && <p>最终说明暂未读取，可核对状态或查看原任务。</p>}
    {state.action && !state.trace && <p className={styles.detail}>{toolLabel(state.action.title)} · {state.action.status === "completed" ? "执行结束" : state.action.status === "error" ? "失败" : state.action.status === "waiting" ? "等待处理" : state.action.status === "unconfirmed" ? "结果未确认" : "执行中"}</p>}
    {state.trace && <details className={styles.process}>
      <summary>查看编制过程</summary>
      <ExecutionTimeline trace={state.trace} renderAnswer={(entry) => state.answer ? null : <MarkdownRenderer content={visibleNdtAnswer(entry.text ?? "")} />} />
    </details>}
    {pending[0] && <ApprovalDialog approval={pending[0]} pending={pending} count={pending.length} onDecision={generation.decide} />}
  </section>;
}
