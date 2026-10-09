"use client";

import { useEffect, useState } from "react";

import type { ContextBudget } from "@/features/chat/api";
import { apiJson, jsonBody } from "@/shared/api/client";

import type { NdtMode } from "./workbench";

import styles from "./agentic.module.css";

const bytes = (text: string) => new TextEncoder().encode(text).length;
const number = new Intl.NumberFormat("zh-CN");

export function ContextProgress({ thread, project, mode, model, draft, active, enabled, live, outputBytes }: {
  thread: string; project: string; mode: NdtMode; model: string; draft: string;
  active: boolean; enabled: boolean; live: ContextBudget | null; outputBytes: number;
}) {
  const [snapshot, setSnapshot] = useState<{ budget: ContextBudget; draft: string } | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const budget = await apiJson<ContextBudget>("/api/memory/engineering/context", {
          method: "POST", signal: controller.signal,
          body: jsonBody({ thread_id: thread, project_id: project, mode, model_name: model, draft }),
        });
        if (controller.signal.aborted) return;
        setSnapshot({ budget, draft });
        setFailed(false);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
      if (!controller.signal.aborted && active) timer = setTimeout(() => void refresh(), 2000);
    };
    // Typing changes the local estimate immediately; debounce server recounts.
    timer = setTimeout(() => void refresh(), 250);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [thread, project, mode, model, draft, active, enabled]);
  const budget = active && live ? live : snapshot?.budget;
  const delta = active && live ? outputBytes + bytes(draft) : bytes(draft) - bytes(snapshot?.draft ?? "");
  const used = budget ? Math.max(0, budget.used_tokens + delta) : 0;
  const limit = budget?.input_limit ?? 0;
  const percentage = limit > 0 ? Math.round(used / limit * 100) : 0;
  const known = enabled && !!budget && (!failed || (active && !!live)) && limit > 0;
  const method = budget?.count_method === "byte_upper_bound" || delta !== 0 ? "保守估算" : "分词估算";
  let status = method;
  if (!enabled) status = "等待对话核验";
  else if (failed && !(active && live)) status = "暂不可读取";
  else if (!budget) status = "读取中…";
  else if (limit <= 0) status = "无可用输入预算";
  let level = "normal";
  if (!known) level = "unknown";
  else if (percentage >= 95) level = "danger";
  else if (percentage >= 80) level = "warning";
  const label = known ? `上下文 ${number.format(used)} / ${number.format(limit)} tokens，${percentage}%，${method}` : `上下文${status}`;
  return (
    <div className={styles.contextProgress} data-level={level}
      title={budget ? `发送前估算系统规则、工具定义、当前工作历史与本条输入；运行时按实际提醒和附件重新计数。已预留回复及安全余量；历史归档不占用当前上下文。${active ? "生成中的文字按保守估算追加。" : ""}` : undefined}>
      <div className={styles.contextProgressLabel}>
        <span>上下文 <span className={styles.contextProgressMethod}>{status}</span></span>
        <span>{known ? `${number.format(used)} / ${number.format(limit)} tokens · ${percentage}%` : "—"}</span>
      </div>
      <progress aria-label={label} max={100} value={known ? Math.min(100, percentage) : 0} />
    </div>
  );
}
