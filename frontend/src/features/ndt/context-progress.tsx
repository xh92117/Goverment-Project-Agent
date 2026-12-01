"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import type { ContextBudget } from "@/features/chat/api";
import { ApiError, apiJson, jsonBody } from "@/shared/api/client";

import type { NdtMode } from "./workbench";

import styles from "./agentic.module.css";

const bytes = (text: string) => new TextEncoder().encode(text).length;
const compressionValue = (value: { enabled: boolean }) => {
  if (typeof value.enabled !== "boolean") throw new Error("自动压缩设置暂不可读取，请刷新重试。");
  return value;
};

export function ContextProgress({ owner, thread, project, mode, model, draft, active, enabled, live, outputBytes, onPressureChange, webSearchEnabled = false }: {
  owner: string;
  thread: string; project: string; mode: NdtMode; model: string; draft: string;
  active: boolean; enabled: boolean; live: ContextBudget | null; outputBytes: number;
  onPressureChange: (threshold: number | null) => void;
  webSearchEnabled?: boolean;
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
  const [previewFailure, setPreviewFailure] = useState("");
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const budget = await apiJson<ContextBudget>("/api/memory/engineering/context", {
          method: "POST", signal: controller.signal,
          body: jsonBody({ thread_id: thread, project_id: project, mode, model_name: model, draft, ndt_web_search_enabled: webSearchEnabled }),
        });
        if (controller.signal.aborted) return;
        setSnapshot({ budget, draft });
        setPreviewFailure("");
      } catch (caught) {
        if (!controller.signal.aborted) {
          const response = caught instanceof ApiError
            ? caught.detail as { detail?: { code?: string } } | undefined
            : undefined;
          setPreviewFailure(response?.detail?.code === "NO_CHAT_MODEL" ? "未配置对话模型" : "暂不可读取");
        }
      }
      if (!controller.signal.aborted && active) timer = setTimeout(() => void refresh(), 2000);
    };
    // Typing changes the local estimate immediately; debounce server recounts.
    timer = setTimeout(() => void refresh(), 250);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [thread, project, mode, model, draft, active, enabled, webSearchEnabled, compression.data?.enabled]);
  const budget = active && live ? live : snapshot?.budget;
  const draftDelta = bytes(draft) - bytes(snapshot?.draft ?? "");
  let delta = draftDelta;
  if (active && live) delta = outputBytes + bytes(draft);
  else if (budget?.count_method === "model_estimate") delta = Math.max(0, draftDelta);
  const used = budget ? Math.max(0, budget.used_tokens + delta) : 0;
  const limit = budget?.input_limit ?? 0;
  const percentage = limit > 0 ? Math.round(used / limit * 100) : 0;
  const known = enabled && !!budget && (!previewFailure || (active && !!live)) && limit > 0;
  const method = budget?.count_method === "byte_upper_bound" || delta !== 0 ? "保守上界" : "分词估算";
  let status = "";
  if (!enabled) status = "等待对话核验";
  else if (previewFailure && !(active && live)) status = previewFailure;
  else if (!budget) status = "读取中…";
  else if (limit <= 0) status = "无可用输入预算";
  const threshold = budget?.compression_threshold_percent ?? 80;
  const atThreshold = known && used * 100 >= limit * threshold;
  let level = "normal";
  if (!known) level = "unknown";
  else if (used * 100 >= limit * 95) level = "danger";
  else if (atThreshold) level = "warning";
  const label = known ? `上下文使用量 ${percentage}%，约 ${used} / ${limit} tokens，${method}` : `上下文${status}`;
  const compressionEnabled = compression.data?.enabled;
  const effectiveCompression = active && live ? live.summarization_enabled : compressionEnabled ?? budget?.summarization_enabled;
  const pressure = atThreshold && effectiveCompression === false ? threshold : null;
  useEffect(() => { onPressureChange(pressure); }, [pressure, onPressureChange]);
  return (
    <div className={styles.contextProgress} data-level={level}
      title={budget ? `${known ? `估算使用 ${used} / ${limit} tokens，${percentage}%（${method}）。` : ""}上下文用量为估算值，已预留回复空间。` : undefined}>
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
        <span>{known ? `${percentage}%` : "—"}</span>
      </div>
      <progress aria-label={label} max={100} value={known ? Math.min(100, percentage) : 0} />
      {(compression.error ?? toggle.error) && <p role="alert">{(compression.error ?? toggle.error)?.message}</p>}
    </div>
  );
}
