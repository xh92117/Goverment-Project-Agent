"use client";

import { Bot, Brain, Check, ChevronRight, CircleHelp, Clock, LoaderCircle, TriangleAlert, Wrench } from "lucide-react";
import { useEffect, useState, type MouseEvent, type ReactNode } from "react";

import { toolLabel } from "./api";
import { groupExecutionEntries, type ExecutionEntry, type ExecutionTrace } from "./execution-trace";

import styles from "./execution-timeline.module.css";

const statuses: Record<ExecutionEntry["status"], string> = {
  queued: "等待执行", preparing: "准备参数", running: "执行中", waiting: "等待确认或补充",
  completed: "已完成", no_results: "已完成，0 条结果", error: "失败", cancelled: "已取消", unconfirmed: "结果未确认",
};

function Status({ entry, delegated }: { entry: ExecutionEntry; delegated?: boolean }) {
  const Icon = entry.status === "running" ? LoaderCircle : entry.status === "completed" || entry.status === "no_results" ? Check
    : entry.status === "error" ? TriangleAlert : entry.status === "unconfirmed" ? CircleHelp : Clock;
  const status = entry.status === "completed" && (entry.kind === "task" || delegated) ? "执行结束" : statuses[entry.status];
  return <span className={styles.status} data-status={entry.status}><Icon size={14} aria-hidden />{status}</span>;
}

function Step({ entry, now, children }: { entry: ExecutionEntry; now: number; children?: ReactNode }) {
  const Icon = entry.kind === "model" ? Brain : Wrench;
  const duration = Math.max(0, Math.floor(((entry.ended_at ?? now) - entry.started_at) / 1000));
  const label = entry.kind === "model" ? entry.title : toolLabel(entry.title);
  return <div className={styles.step}>
    <div className={styles.line}><Icon size={15} aria-hidden /><span className={styles.label}>{label}</span><Status entry={entry} delegated={Boolean(children)} /><span className={styles.time}>{duration}秒</span></div>
    {entry.actor_id === "lead" && entry.kind === "tool" && entry.detail ? <p className={styles.detail}>{entry.detail}</p> : null}
    {entry.truncated ? <p className={styles.detail}>过程内容较长，已保留前段。</p> : null}
    {children && <div className={styles.children}>{children}</div>}
  </div>;
}

export function ExecutionTimeline({ trace, renderAnswer, compact = false }: {
  trace: ExecutionTrace;
  renderAnswer?: (entry: ExecutionEntry) => ReactNode;
  compact?: boolean;
}) {
  const active = trace.entries.some((entry) => ["queued", "running", "preparing"].includes(entry.status));
  const [now, setNow] = useState(Date.now);
  const [openByEntry, setOpenByEntry] = useState<Record<string, boolean>>({});
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [active]);
  const { roots, children, taskNumbers } = groupExecutionEntries(trace.entries);
  const segments: ExecutionEntry[][] = [];
  if (compact) {
    const steps = roots.filter((entry) => entry.kind !== "answer");
    if (steps.length) segments.push(steps);
  } else {
    for (const entry of roots) {
      const previous = segments.at(-1);
      if (entry.kind !== "answer" && previous && previous[0]?.kind !== "answer") previous.push(entry);
      else segments.push([entry]);
    }
  }
  function segmentEntries(entries: ExecutionEntry[]): ExecutionEntry[] {
    return entries.flatMap((entry) => [entry, ...segmentEntries(children.get(entry.id) ?? [])]);
  }
  function disclosure(key: string, defaultOpen: boolean) {
    const id = `${trace.run_id}:${key}`;
    return {
      open: openByEntry[id] ?? defaultOpen,
      toggle: compact ? (event: MouseEvent<HTMLElement>) => {
        event.preventDefault();
        setOpenByEntry((current) => ({ ...current, [id]: !(current[id] ?? defaultOpen) }));
      } : undefined,
    };
  }
  function renderEntry(entry: ExecutionEntry): ReactNode {
    if (entry.kind === "answer") return entry.actor_id === "lead" && entry.text && renderAnswer ? <div key={entry.id}>{renderAnswer(entry)}</div> : null;
    const steps = children.get(entry.id)?.map(renderEntry);
    if (entry.kind !== "task") return <Step key={entry.id} entry={entry} now={now}>{steps}</Step>;
    const number = taskNumbers.get(entry.id);
    const task = number === undefined ? "" : `第 ${number} 次委派`;
    const { open, toggle } = disclosure(entry.id, ["queued", "running", "waiting"].includes(entry.status));
    return <details key={entry.id} className={styles.task} open={open}>
      <summary onClick={toggle}><ChevronRight className={styles.disclosure} size={14} aria-hidden /><Bot size={16} aria-hidden /><span className={styles.label}>{[toolLabel(entry.title), task].filter(Boolean).join(" · ")}</span><Status entry={entry} /></summary>
      <div className={styles.children}>{steps ?? (entry.status === "queued" ? <p className={styles.detail}>等待专家开始处理</p> : null)}</div>
    </details>;
  }
  if (!segments.length && !trace.truncated) return null;
  return <div className={styles.timeline} aria-label="智能体执行过程">
    {segments.map((segment) => {
      const first = segment[0];
      if (!first || first.kind === "answer") return first ? renderEntry(first) : null;
      const steps = segmentEntries(segment);
      const running = steps.some((entry) => ["queued", "running", "preparing"].includes(entry.status));
      const waiting = steps.some((entry) => entry.status === "waiting");
      const complete = steps.every((entry) => ["completed", "no_results"].includes(entry.status));
      let label = "执行过程";
      let TraceIcon = Wrench;
      if (running) { label = compact ? "正在执行步骤…" : "执行过程进行中"; TraceIcon = LoaderCircle; }
      else if (waiting) { label = "执行过程已暂停"; TraceIcon = Clock; }
      else if (compact && complete) { label = `已完成 ${steps.length} 步执行`; TraceIcon = Check; }
      const { open, toggle } = disclosure(`trace:${compact ? "" : first.id}`, running || waiting);
      return <details key={compact ? trace.run_id : first.id} className={`${styles.trace}${compact ? ` ${styles.compact}` : ""}`}
        data-ndt-trace={compact ? "" : undefined} data-running={compact && running ? "true" : undefined}
        data-waiting={compact && waiting ? "true" : undefined} data-complete={compact && complete ? "true" : undefined} open={open}>
        <summary onClick={toggle}>
          {compact ? <TraceIcon className={styles.traceIcon} size={13} aria-hidden /> : <ChevronRight className={styles.disclosure} size={14} aria-hidden />}
          <span className={compact ? styles.traceLabel : undefined}>{label}</span>
          {(!compact || !complete) && <span className={styles.traceCount}>{steps.length} 步</span>}
          {compact && <ChevronRight className={styles.disclosure} size={14} aria-hidden />}
        </summary>
        <div className={styles.traceSteps}>{segment.map(renderEntry)}</div>
      </details>;
    })}
    {trace.truncated ? <p className={styles.detail}>步骤较多，部分过程未展开记录；请以最终结果为准。</p> : null}
  </div>;
}
