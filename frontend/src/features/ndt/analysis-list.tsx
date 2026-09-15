"use client";

import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { useNdtScope } from "./hooks";
import {
  cancelAnalysis,
  getCapabilities,
  listAnalyses,
  ndtKey,
  type Analysis,
} from "./workbench-api";

const labels: Record<string, string> = {
  queued: "排队中",
  running: "运行中",
  cancel_requested: "等待停止确认",
  cancelled: "已取消",
  succeeded: "已完成",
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
  async function cancel(item: Analysis) {
    const current = signal();
    setBusy(true);
    setError("");
    try {
      await cancelAnalysis(project, item, crypto.randomUUID(), current);
      if (!current.aborted) await items.refetch();
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <div>
      {capabilities.isPending && <p role="status">正在核验分析能力…</p>}
      {capabilities.data && (
        <p>
          检测软件尚未完成联调，分析提交与重试暂不可用。待补充：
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
      <ul>
        {items.data?.map((item) => (
          <li key={item.analysis_id}>
            <strong>{labels[item.state] ?? item.state}</strong>
            <p>任务 {item.analysis_id}</p>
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
            </details>
            {["queued", "running"].includes(item.state) && (
              <button disabled={busy} onClick={() => void cancel(item)}>
                请求取消任务
              </button>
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
