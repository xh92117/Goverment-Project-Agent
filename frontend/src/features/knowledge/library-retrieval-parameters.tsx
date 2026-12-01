"use client";

import type { Catalog, RetrievalSettings } from "./library-api";

import styles from "./library-workspace.module.css";

export function retrievalParameterError(value: RetrievalSettings) {
  for (const [key, min, max] of [
    ["limit", 1, 20],
    ["candidate_limit", 5, 100],
    ["graph_depth", 0, 3],
    ["max_model_calls", 0, 2],
  ] as const) {
    if (!Number.isInteger(value[key]) || value[key] < min || value[key] > max)
      return "请在标注范围内填写检索参数";
  }
  if (value.candidate_limit < value.limit) return "候选数不能小于 Top-K";
  if (
    !Number.isFinite(value.similarity_threshold) ||
    value.similarity_threshold < 0 ||
    value.similarity_threshold > 1
  )
    return "相似度阈值范围为 0–1";
  return "";
}

export function LibraryRetrievalParameters({
  value,
  onChange,
  capabilities,
  disabled = false,
}: {
  value: RetrievalSettings;
  onChange: (value: RetrievalSettings) => void;
  capabilities: Catalog["capabilities"];
  disabled?: boolean;
}) {
  const semantic = ["semantic", "hybrid", "auto"].includes(value.strategy);
  const error = retrievalParameterError(value);
  const numeric = (
    label: string,
    key:
      | "limit"
      | "candidate_limit"
      | "similarity_threshold"
      | "graph_depth"
      | "max_model_calls",
    min: number,
    max: number,
    step = 1,
  ) => (
    <label className={styles.field}>
      <span>{label}</span>
      <input
        type="number"
        min={min}
        max={max}
        step={step}
        value={value[key]}
        onChange={(event) =>
          onChange({ ...value, [key]: Number(event.target.value) })
        }
      />
    </label>
  );
  return (
    <fieldset disabled={disabled} className={styles.parameterFields}>
      <div className={styles.parameterGrid}>
        <label className={styles.field}>
          <span>检索方式</span>
          <select
            value={value.strategy}
            onChange={(event) =>
              onChange({
                ...value,
                strategy: event.target.value as RetrievalSettings["strategy"],
              })
            }
          >
            <option value="auto">自动选择</option>
            <option value="keyword">关键词检索</option>
            <option value="semantic">语义检索（向量相似度）</option>
            <option value="hybrid">混合检索（关键词＋向量）</option>
            <option value="graph">知识图谱检索</option>
            <option value="wiki">LLM Wiki 页面检索</option>
          </select>
        </label>
        {numeric("返回条数 Top-K（1–20）", "limit", 1, 20)}
        {numeric("候选数（5–100）", "candidate_limit", 5, 100)}
        {semantic &&
          numeric("向量相似度阈值（0–1）", "similarity_threshold", 0, 1, 0.01)}
        {["auto", "graph", "hybrid"].includes(value.strategy) &&
          numeric("图谱扩展深度（0–3）", "graph_depth", 0, 3)}
        {numeric("每次检索模型调用上限（0–2）", "max_model_calls", 0, 2)}
      </div>
      <label className={styles.check}>
        <input
          type="checkbox"
          checked={value.rerank}
          onChange={(event) =>
            onChange({ ...value, rerank: event.target.checked })
          }
        />
        检索结果重排
      </label>
      {((semantic && !capabilities?.embedding && value.strategy !== "auto") ||
        (value.rerank && !capabilities?.rerank)) && (
        <p className={styles.notice}>
          当前未配置{value.rerank && !capabilities?.rerank ? "重排" : "向量"}
          模型。请管理员完成模型配置后使用。
          <a href="/workspace/settings">打开设置</a>
        </p>
      )}
      {error && (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      )}
    </fieldset>
  );
}
