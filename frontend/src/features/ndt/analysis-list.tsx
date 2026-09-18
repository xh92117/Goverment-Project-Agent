"use client";

import { useQuery } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { createId } from "@/shared/lib/ids";

import { AnalysisResultPanel } from "./analysis-result";
import { useNdtScope } from "./hooks";
import {
  cancelAnalysis,
  getCapabilities,
  listAnalyses,
  ndtKey,
  retryAnalysis,
  type Analysis,
} from "./workbench-api";

import styles from "./software-workbench.module.css";

const labels: Record<string, string> = {
  queued: "排队中",
  running: "运行中",
  cancel_requested: "等待停止确认",
  cancelled: "已取消",
  succeeded: "已返回结果",
  failed: "失败",
  needs_attention: "待人工核查",
  waiting_parameters: "等待参数",
};
export function AnalysisList({
  owner,
  project,
}: {
  owner: string;
  project: string;
}) {
  const [offset, setOffset] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [openResult, setOpenResult] = useState("");
  const [retried, setRetried] = useState<Record<string, boolean>>({});
  const requestKeys = useRef(new Map<string, string>());
  const signal = useNdtScope(owner, `${project}:analyses`);
  const capabilities = useQuery({
    queryKey: [...ndtKey(owner, project), "capabilities"],
    queryFn: ({ signal }) => getCapabilities(signal),
    gcTime: 0,
    retry: false,
  });
  const items = useQuery({
    queryKey: [...ndtKey(owner, project), "analyses", offset],
    queryFn: ({ signal }) => listAnalyses(project, offset, signal),
    gcTime: 0,
    retry: false,
    refetchInterval: (query) =>
      query.state.data?.some((item) =>
        ["queued", "running", "cancel_requested"].includes(item.state),
      )
        ? 3000
        : false,
  });
  async function control(item: Analysis, action: "cancel" | "retry") {
    const current = signal();
    setBusy(true);
    setError("");
    try {
      const identity = `${action}:${item.analysis_id}:${item.revision}`;
      const key = requestKeys.current.get(identity) ?? createId();
      requestKeys.current.set(identity, key);
      await (action === "cancel" ? cancelAnalysis : retryAnalysis)(
        project,
        item,
        key,
        current,
      );
      if (!current.aborted) {
        if (action === "retry")
          setRetried((previous) => ({ ...previous, [item.analysis_id]: true }));
        await items.refetch();
      }
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <div>
      {capabilities.isPending && <p role="status">正在核验分析能力…</p>}
      {capabilities.data && !capabilities.data.analysis_available && (
        <p>
          分析服务不可用：
          {capabilities.data.blockers.join("、")}。
        </p>
      )}
      {((error || items.error) ?? capabilities.error) && (
        <p role="alert">{error || String(items.error ?? capabilities.error)}</p>
      )}
      <button
        disabled={items.isFetching}
        onClick={() => {
          void items.refetch();
          void capabilities.refetch();
        }}
      >
        刷新任务状态
      </button>
      {items.isPending && <p role="status">正在读取任务…</p>}
      {items.data?.length === 0 && <p>此页没有分析任务。</p>}
      <ul className={styles.jobs}>
        {items.data?.map((item) => (
          <li key={item.analysis_id}>
            <div className={styles.toolbar}>
              <strong>
                {item.filename ?? `数据集 ${item.dataset_id}`} · v
                {item.dataset_version}
              </strong>
              <span role="status">{labels[item.state] ?? item.state}</span>
            </div>
            <p className={styles.muted}>
              {item.created_at
                ? new Date(item.created_at).toLocaleString()
                : ""}
            </p>
            <details>
              <summary>输入与执行版本</summary>
              <p>
                数据集 {item.dataset_id} · 版本 {item.dataset_version}
              </p>
              <p>SHA256：{item.raw_sha256}</p>
              <p>
                配方 {item.recipe_id} · {item.recipe_version}
              </p>
              <p>执行尝试：{item.attempt?.attempt_id ?? "尚未认领"}</p>
              <p>任务 {item.analysis_id}</p>
            </details>
            {["queued", "running"].includes(item.state) && (
              <button
                disabled={busy}
                onClick={() => void control(item, "cancel")}
              >
                请求取消任务
              </button>
            )}
            {["failed", "cancelled", "needs_attention"].includes(
              item.state,
            ) && (
              <button
                disabled={busy || retried[item.analysis_id]}
                onClick={() => void control(item, "retry")}
              >
                {retried[item.analysis_id] ? "已提交重试任务" : "重新运行"}
              </button>
            )}
            {item.state === "needs_attention" && (
              <p>执行状态需要核查；本任务未被视为成功，也不会自动重新运行。</p>
            )}
            {item.attempt &&
              ["succeeded", "failed", "cancelled"].includes(item.state) && (
                <button
                  aria-expanded={openResult === item.analysis_id}
                  onClick={() =>
                    setOpenResult(
                      openResult === item.analysis_id ? "" : item.analysis_id,
                    )
                  }
                >
                  {openResult === item.analysis_id
                    ? "收起运行结果"
                    : item.state === "succeeded"
                      ? "查看运行结果"
                      : "查看执行说明"}
                </button>
              )}
            {openResult === item.analysis_id && (
              <AnalysisResultPanel
                key={item.analysis_id}
                owner={owner}
                project={project}
                analysis={item.analysis_id}
              />
            )}
          </li>
        ))}
      </ul>
      <button
        disabled={offset === 0 || items.isFetching}
        onClick={() => setOffset((value) => Math.max(0, value - 50))}
      >
        上一页
      </button>
      <button
        disabled={items.data?.length !== 50 || items.isFetching}
        onClick={() => setOffset((value) => value + 50)}
      >
        下一页
      </button>
    </div>
  );
}
