"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import type { ContextBudget } from "@/features/chat/api";
import { apiJson, jsonBody } from "@/shared/api/client";

import type { NdtMode } from "./workbench";

import styles from "./agentic.module.css";

const bytes = (text: string) => new TextEncoder().encode(text).length;
const number = new Intl.NumberFormat("zh-CN");
const compressionValue = (value: { enabled: boolean }) => {
  if (typeof value.enabled !== "boolean") throw new Error("自动压缩设置暂不可读取，请刷新重试。");
  return value;
};

export function ContextProgress({ owner, thread, project, mode, model, draft, active, enabled, live, outputBytes, onPressureChange }: {
  owner: string;
  thread: string; project: string; mode: NdtMode; model: string; draft: string;
  active: boolean; enabled: boolean; live: ContextBudget | null; outputBytes: number;
  onPressureChange: (warning: boolean) => void;
}) {
  const client = useQueryClient();
  const compressionKey = ["ndt", owner, "compression"];
  const compression = useQuery({
    queryKey: compressionKey,
    queryFn: async ({ signal }) => {
      const value = await apiJson<{ enabled: boolean }>("/api/memory/engineering/compression", { signal });
      return compressionValue(value);
    },
    retry: false,
  });
  const toggle = useMutation({
    mutationKey: compressionKey,
    mutationFn: (value: boolean) => apiJson<{ enabled: boolean }>("/api/memory/engineering/compression", {
      method: "PATCH", body: jsonBody({ enabled: value }),
    }).then(compressionValue),
    onMutate: () => client.cancelQueries({ queryKey: compressionKey }),
    onSuccess: (value) => {
      client.setQueryData(compressionKey, value);
      void client.invalidateQueries({ queryKey: ["ndt-configuration"] });
    },
    onError: () => { void client.invalidateQueries({ queryKey: compressionKey }); },
  });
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
  }, [thread, project, mode, model, draft, active, enabled, compression.data?.enabled]);
  const budget = active && live ? live : snapshot?.budget;
  const draftDelta = bytes(draft) - bytes(snapshot?.draft ?? "");
  let delta = draftDelta;
  if (active && live) delta = outputBytes + bytes(draft);
  else if (budget?.count_method === "model_estimate") delta = Math.max(0, draftDelta);
  const used = budget ? Math.max(0, budget.used_tokens + delta) : 0;
  const limit = budget?.input_limit ?? 0;
  const percentage = limit > 0 ? Math.round(used / limit * 100) : 0;
  const known = enabled && !!budget && (!failed || (active && !!live)) && limit > 0;
  const method = budget?.count_method === "byte_upper_bound" || delta !== 0 ? "保守上界" : "分词估算";
  let status = "";
  if (!enabled) status = "等待对话核验";
  else if (failed && !(active && live)) status = "暂不可读取";
  else if (!budget) status = "读取中…";
  else if (limit <= 0) status = "无可用输入预算";
  let level = "normal";
  if (!known) level = "unknown";
  else if (percentage >= 95) level = "danger";
  else if (percentage >= 80) level = "warning";
  const label = known ? `上下文 ${number.format(used)} / ${number.format(limit)} tokens，${percentage}%，${method}` : `上下文${status}`;
  const compressionEnabled = compression.data?.enabled;
  const effectiveCompression = active && live ? live.summarization_enabled : compressionEnabled ?? budget?.summarization_enabled;
  const pressure = known && effectiveCompression === false && used >= limit * 0.8;
  useEffect(() => { onPressureChange(pressure); }, [pressure, onPressureChange]);
  let hint = "";
  if (known && percentage >= 80 && effectiveCompression === true && !active) hint = "下次模型调用前检查压缩";
  return (
    <div className={styles.contextProgress} data-level={level}
      title={budget ? `显示配置的输入预算，不是模型宣传的最大窗口。按供应商请求计算系统规则、工具定义、当前工作历史与本条输入，排除检查点用量和审计数据。保守上界可能明显高于实际 token 数；回复和安全余量已预留。自动压缩在模型调用前检查，空闲时不调用摘要模型。${active ? "生成文字按保守上界追加。" : ""}` : undefined}>
      <div className={styles.contextProgressLabel}>
        <div className={styles.contextControls}>
          <span>上下文{status && <span className={styles.contextProgressMethod}>{status}</span>}</span>
          <label className={styles.compressionToggle} title="按当前账号保存，从下一次运行生效">
            <input type="checkbox" role="switch" aria-label="自动压缩" checked={compressionEnabled ?? true}
              disabled={compressionEnabled === undefined || toggle.isPending || active}
              onChange={(event) => toggle.mutate(event.target.checked)} />
            自动压缩
          </label>
        </div>
        <span>{known ? `${number.format(used)} / ${number.format(limit)} tokens · ${percentage}%` : "—"}</span>
      </div>
      <progress aria-label={label} max={100} value={known ? Math.min(100, percentage) : 0} />
      {hint && <span className={styles.contextProgressMethod}>{hint}</span>}
      {(compression.error ?? toggle.error) && <p role="alert">{(compression.error ?? toggle.error)?.message}</p>}
    </div>
  );
}
