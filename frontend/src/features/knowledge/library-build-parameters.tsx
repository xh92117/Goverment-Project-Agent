"use client";

import { useEffect, useState } from "react";

import type { Catalog, DocType, Parameters, Selection } from "./library-api";

import styles from "./library-workspace.module.css";

export function parseBuildPages(text: string): number[] {
  if (!text.trim()) return [];
  const pages = text.split(/[,，]/).flatMap((part) => {
    const match = /^(\d+)(?:\s*-\s*(\d+))?$/.exec(part.trim());
    if (!match) throw new Error("页码格式：1, 3-5");
    const start = Number(match[1]);
    const end = Number(match[2] ?? match[1]);
    if (start < 1 || end < start || end > 1000)
      throw new Error("页码范围为 1–1000");
    return Array.from({ length: end - start + 1 }, (_, index) => start + index);
  });
  return [...new Set(pages)];
}

export function buildParameterError(value: Parameters) {
  if (
    !Number.isInteger(value.max_wiki_calls ?? 10) ||
    (value.max_wiki_calls ?? 10) < 1 ||
    (value.max_wiki_calls ?? 10) > 100
  )
    return "Wiki 整理调用上限为 1–100";
  if (
    value.chunk_strategy === "delimiter" &&
    !(value.delimiter ?? "\n\n").length
  )
    return "请填写分块符";
  if (
    value.graph_extraction === "model" &&
    (!Number.isInteger(value.max_graph_calls ?? 10) ||
      (value.max_graph_calls ?? 10) < 1 ||
      (value.max_graph_calls ?? 10) > 100)
  )
    return "图谱提取调用上限为 1–100";
  if (value.chunk_strategy === "parent_child") {
    const parent = value.parent_target_tokens ?? 1200;
    if (
      !Number.isInteger(parent) ||
      parent < 400 ||
      parent > 8000 ||
      parent <= value.target_tokens
    )
      return "父块长度需为 400–8000，且大于子块长度";
    if (value.overlap_tokens) return "父子分块的重叠需设为 0";
  }
  if (
    !Number.isInteger(value.target_tokens) ||
    value.target_tokens < 100 ||
    value.target_tokens > 2000
  )
    return "块长范围为 100–2000";
  if (
    !Number.isInteger(value.overlap_tokens) ||
    value.overlap_tokens < 0 ||
    value.overlap_tokens > 300 ||
    value.overlap_tokens >= value.target_tokens
  )
    return "重叠需为 0–300，且小于块长";
  if (
    !Number.isInteger(value.summary_chars) ||
    value.summary_chars < 50 ||
    value.summary_chars > 500
  )
    return "摘要长度范围为 50–500";
  const budget = value.max_embedding_chars ?? 200000;
  if (
    value.semantic_index &&
    (!Number.isInteger(budget) || budget < 1000 || budget > 2000000)
  )
    return "语义索引预算范围为 1000–2000000";
  return "";
}

export function LibraryBuildParameters({
  method,
  value,
  onChange,
  onInvalid,
  onReset,
  disabled,
  capabilities,
  externalEmbedding,
  onExternalEmbedding,
  templateType,
  onTemplateType,
}: {
  method: Selection["method"];
  value: Parameters;
  onChange: (value: Parameters) => void;
  onInvalid: (error: string) => void;
  onReset: () => void;
  disabled: boolean;
  capabilities: Catalog["capabilities"];
  externalEmbedding: boolean;
  onExternalEmbedding: (enabled: boolean) => void;
  templateType: DocType;
  onTemplateType: (type: "plan_template" | "report_template") => void;
}) {
  const [pages, setPages] = useState((value.pages ?? []).join(", "));
  const [pageError, setPageError] = useState("");
  const error = pageError || buildParameterError(value);
  useEffect(() => {
    onInvalid(error);
  }, [error, onInvalid]);
  useEffect(() => {
    setPages((value.pages ?? []).join(", "));
    setPageError("");
  }, [value.pages]);
  const numeric = (
    label: string,
    key:
      | "target_tokens"
      | "parent_target_tokens"
      | "overlap_tokens"
      | "summary_chars"
      | "max_embedding_chars",
    min: number,
    max: number,
  ) => (
    <label className={styles.field}>
      <span>{label}</span>
      <input
        type="number"
        min={min}
        max={max}
        value={value[key] ?? (key === "parent_target_tokens" ? 1200 : 200000)}
        onChange={(event) =>
          onChange({ ...value, [key]: Number(event.target.value) })
        }
      />
    </label>
  );
  return (
    <section className={styles.parameters} aria-label="方法参数">
      <div className={styles.parameterHeading}>
        <h3>方法参数</h3>
        <button
          type="button"
          className={styles.textButton}
          disabled={disabled}
          onClick={onReset}
        >
          恢复默认
        </button>
      </div>
      <fieldset disabled={disabled} className={styles.parameterFields}>
        <div className={styles.parameterGrid}>
          {method === "llm_wiki" && (
            <>
              <label className={styles.field}>
                <span>Wiki 整理模型</span>
                <select
                  value={value.wiki_model ?? ""}
                  onChange={(event) =>
                    onChange({ ...value, wiki_model: event.target.value })
                  }
                >
                  <option value="">系统默认模型</option>
                  {capabilities?.graph_models?.map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
              </label>
              <label className={styles.field}>
                <span>每份资料的模型调用上限（1–100）</span>
                <input
                  type="number"
                  min={1}
                  max={100}
                  value={value.max_wiki_calls ?? 10}
                  onChange={(event) =>
                    onChange({
                      ...value,
                      max_wiki_calls: Number(event.target.value),
                    })
                  }
                />
              </label>
            </>
          )}
          {method === "graph" && (
            <>
              <label className={styles.field}>
                <span>三元组提取方式</span>
                <select
                  value={value.graph_extraction ?? "references"}
                  onChange={(event) =>
                    onChange({
                      ...value,
                      graph_extraction: event.target
                        .value as Parameters["graph_extraction"],
                    })
                  }
                >
                  <option value="model">模型提取实体关系</option>
                  <option value="references">章节与明确引用关系</option>
                </select>
              </label>
              {value.graph_extraction === "model" && (
                <>
                  <label className={styles.field}>
                    <span>文件内容类型</span>
                    <select
                      value={value.graph_profile ?? "auto"}
                      onChange={(event) =>
                        onChange({
                          ...value,
                          graph_profile: event.target
                            .value as Parameters["graph_profile"],
                        })
                      }
                    >
                      <option value="auto">自动识别</option>
                      {Object.entries(
                        capabilities?.graph_prompts?.profiles ?? {},
                      ).map(([id, name]) => (
                        <option key={id} value={id}>
                          {name}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className={styles.field}>
                    <span>提取模型</span>
                    <select
                      value={value.graph_model ?? ""}
                      onChange={(event) =>
                        onChange({ ...value, graph_model: event.target.value })
                      }
                    >
                      <option value="">系统默认模型</option>
                      {capabilities?.graph_models?.map((name) => (
                        <option key={name} value={name}>
                          {name}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className={styles.field}>
                    <span>每份资料的模型调用上限（1–100）</span>
                    <input
                      type="number"
                      min={1}
                      max={100}
                      value={value.max_graph_calls ?? 10}
                      onChange={(event) =>
                        onChange({
                          ...value,
                          max_graph_calls: Number(event.target.value),
                        })
                      }
                    />
                  </label>
                </>
              )}
            </>
          )}
          {method === "chunks" && (
            <label className={styles.field}>
              <span>分块策略</span>
              <select
                value={value.chunk_strategy ?? "structure"}
                onChange={(event) =>
                  onChange({
                    ...value,
                    chunk_strategy: event.target
                      .value as Parameters["chunk_strategy"],
                    parent_target_tokens: value.parent_target_tokens ?? 1200,
                    ...(event.target.value === "parent_child"
                      ? { overlap_tokens: 0 }
                      : {}),
                  })
                }
              >
                <option value="structure">章节／条款分块</option>
                <option value="parent_child">父子分块</option>
                <option value="delimiter">分块符分块</option>
              </select>
            </label>
          )}
          {method === "chunks" && value.chunk_strategy === "delimiter" && (
            <label className={styles.field}>
              <span>分块符（\\n 表示换行）</span>
              <input
                value={(value.delimiter ?? "\n\n").replaceAll("\n", "\\n")}
                maxLength={200}
                onChange={(event) =>
                  onChange({
                    ...value,
                    delimiter: event.target.value.replaceAll("\\n", "\n"),
                  })
                }
              />
            </label>
          )}
          {method === "wiki" && (
            <>
              <label className={styles.field}>
                <span>模板用途</span>
                <select
                  value={templateType}
                  onChange={(event) =>
                    onTemplateType(
                      event.target.value as "plan_template" | "report_template",
                    )
                  }
                >
                  <option value="plan_template">方案模板</option>
                  <option value="report_template">报告模板</option>
                </select>
              </label>
              {numeric("摘要字数", "summary_chars", 50, 500)}
            </>
          )}
          {method !== "graph" &&
            method !== "llm_wiki" &&
            value.chunk_strategy === "parent_child" &&
            numeric(
              "父块长度（估算 token）",
              "parent_target_tokens",
              400,
              8000,
            )}
          {method !== "graph" &&
            method !== "llm_wiki" &&
            value.chunk_strategy !== "delimiter" &&
            numeric(
              value.chunk_strategy === "parent_child"
                ? "子块长度（估算 token）"
                : "块长（估算 token）",
              "target_tokens",
              100,
              2000,
            )}
          {method !== "graph" &&
            method !== "llm_wiki" &&
            value.chunk_strategy !== "parent_child" &&
            numeric("重叠（估算 token）", "overlap_tokens", 0, 300)}
          {method === "visual" && (
            <label className={styles.field}>
              <span>页码</span>
              <input
                value={pages}
                placeholder="全部，如 1, 3-5"
                aria-invalid={Boolean(pageError)}
                onChange={(event) => {
                  const text = event.target.value;
                  setPages(text);
                  try {
                    const selected = parseBuildPages(text);
                    setPageError("");
                    onChange({ ...value, pages: selected });
                  } catch (caught) {
                    setPageError((caught as Error).message);
                  }
                }}
              />
            </label>
          )}
        </div>
        {method === "visual" && (
          <label className={styles.check}>
            <input
              type="checkbox"
              checked={value.ocr ?? false}
              onChange={(event) =>
                onChange({ ...value, ocr: event.target.checked })
              }
            />
            缺字页面启用 OCR
          </label>
        )}
        {method === "chunks" && (
          <details className={styles.advanced}>
            <summary>向量索引</summary>
            <label className={styles.check}>
              <input
                type="checkbox"
                checked={value.semantic_index ?? false}
                onChange={(event) =>
                  onChange({ ...value, semantic_index: event.target.checked })
                }
              />
              构建语义向量索引
            </label>
            {value.semantic_index && (
              <>
                {!capabilities?.embedding && (
                  <p className={styles.notice}>
                    尚未配置向量模型，请管理员配置后构建。
                    <a href="/workspace/settings">打开设置</a>
                  </p>
                )}
                {numeric("输入字符上限", "max_embedding_chars", 1000, 2000000)}
                {capabilities?.embedding_execution === "external" && (
                  <label className={styles.check}>
                    <input
                      type="checkbox"
                      checked={externalEmbedding}
                      onChange={(event) =>
                        onExternalEmbedding(event.target.checked)
                      }
                    />
                    允许外部语义模型处理资料
                  </label>
                )}
              </>
            )}
          </details>
        )}
      </fieldset>
      {error && (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      )}
    </section>
  );
}
