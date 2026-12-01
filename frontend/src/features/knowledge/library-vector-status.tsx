"use client";

import { useQuery } from "@tanstack/react-query";

import { apiJson } from "@/shared/api/client";

import type { Scope } from "./library-api";

import styles from "./library-workspace.module.css";

export const vectorStateLabels: Record<string, string> = {
  complete: "已完成",
  not_enabled: "未启用",
  permission_required: "缺少外部向量化许可",
  model_mismatch: "模型不匹配",
  incomplete: "未完成",
};
interface VectorDocument {
  document_id: string;
  state: string;
  indexed: number;
  total: number;
  model: string | null;
  dimensions: number[];
  latest_job: { state: string; error: string | null } | null;
}

export function LibraryVectorStatus({
  owner,
  scope,
  generation,
  documentId,
}: {
  owner: string;
  scope: Scope;
  generation: string;
  documentId: string;
}) {
  const query = useQuery({
    queryKey: ["library-vector-status", owner, scope, generation, documentId],
    queryFn: () =>
      apiJson<{ documents: VectorDocument[] }>(
        `/api/ndt/library/${scope}/vector-status?generation=${encodeURIComponent(generation)}`,
      ),
    retry: false,
  });
  const doc = query.data?.documents.find(
    (item) => item.document_id === documentId,
  );
  return (
    <section className={styles.parameters} aria-label="向量化状态">
      <h3>向量化状态</h3>
      {query.isPending && <p role="status">正在读取…</p>}
      {query.error && <p role="alert">{query.error.message}</p>}
      {doc && (
        <>
          <p>
            {vectorStateLabels[doc.state] ?? doc.state} · {doc.indexed} /{" "}
            {doc.total} 段
          </p>
          {doc.model && (
            <p>
              {doc.model} · {doc.dimensions.join("、") || "待生成"} 维
            </p>
          )}
          {doc.latest_job?.error && <p role="alert">{doc.latest_job.error}</p>}
          {doc.latest_job &&
            ["queued", "parsing", "extracting", "storing", "indexing"].includes(
              doc.latest_job.state,
            ) && <p role="status">候选版本正在构建，当前版本仍可使用。</p>}
        </>
      )}
    </section>
  );
}

export function EmbeddingProfileSelect({
  owner,
  scope,
  value,
  disabled,
  onChange,
}: {
  owner: string;
  scope: Scope;
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const query = useQuery({
    queryKey: ["embedding-options", owner, scope],
    queryFn: () =>
      apiJson<{
        pending: { id: string; model: string; dimensions: number } | null;
      }>(`/api/ndt/library/${scope}/embedding-options`),
    retry: false,
  });
  return (
    <label>
      向量模型
      <select
        value={value}
        disabled={disabled || query.isPending || !!query.error}
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="">沿用基础版本模型</option>
        {query.data?.pending && (
          <option value={query.data.pending.id}>
            待验证：{query.data.pending.model} · {query.data.pending.dimensions}{" "}
            维
          </option>
        )}
      </select>
      {query.error && <span role="alert">{query.error.message}</span>}
    </label>
  );
}
