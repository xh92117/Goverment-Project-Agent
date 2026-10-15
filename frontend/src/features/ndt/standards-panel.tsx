"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { createId } from "@/shared/lib/ids";

import { useNdtScope } from "./hooks";
import {
  activateStandards,
  buildStandards,
  getStandardsCatalog,
} from "./standards-api";
import type {
  StandardImport,
  StandardLicense,
  StandardMetadata,
  StandardsScope,
} from "./standards-api";

import styles from "./standards-panel.module.css";

const permissions = [
  ["store_full_text", "保存全文"],
  ["display", "在应用中查看条款"],
  ["snippets", "检索片段"],
  ["export", "导出条款"],
  ["external_model", "发送至外部模型"],
  ["external_embedding", "发送至外部嵌入服务"],
] as const;
const statusNames = {
  unknown: "状态未知",
  current: "现行",
  superseded: "已替代",
  withdrawn: "已废止",
};
const initialMetadata: StandardMetadata = {
  standard_number: "",
  edition: "",
  title: "",
  method: "impact_echo",
  status: "unknown",
  source: "",
  status_source: null,
  status_checked_on: null,
  effective_on: null,
  replaces: [],
  license: {
    store_full_text: false,
    display: false,
    snippets: false,
    export: false,
    external_model: false,
    external_embedding: false,
    snippet_chars: 240,
    authorization_source: "",
  },
};

export function StandardsPanel({
  owner,
  scope,
  canEdit,
}: {
  owner: string;
  scope: StandardsScope;
  canEdit: boolean;
}) {
  return <ScopedStandardsPanel key={`${owner}:${scope}`} owner={owner} scope={scope} canEdit={canEdit} />;
}

function ScopedStandardsPanel({ owner, scope, canEdit }: { owner: string; scope: StandardsScope; canEdit: boolean }) {
  const queryClient = useQueryClient();
  const scopeKey = `standards:${scope}`;
  const signal = useNdtScope(owner, scopeKey);
  const [open, setOpen] = useState(false);
  const [metadata, setMetadata] = useState<StandardMetadata>(initialMetadata);
  const [text, setText] = useState("");
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  // Preserve a request key after transport failure; editing creates a new intent.
  const intent = useRef<{ payload: string; key: string } | null>(null);
  const activationIntent = useRef<{ payload: string; key: string } | null>(
    null,
  );
  const catalog = useQuery({
    queryKey: ["ndt", owner, scopeKey],
    queryFn: ({ signal }) => getStandardsCatalog(scope, undefined, signal),
    enabled: open && !!owner,
    gcTime: 0,
    retry: false,
  });
  const preview = useQuery({
    queryKey: ["ndt", owner, scopeKey, selected],
    queryFn: ({ signal }) => getStandardsCatalog(scope, selected, signal),
    enabled: open && !!owner && !!selected,
    gcTime: 0,
    retry: false,
  });

  function field<K extends keyof StandardMetadata>(
    name: K,
    value: StandardMetadata[K],
  ) {
    setMetadata((current) => ({ ...current, [name]: value }));
  }
  function license<K extends keyof StandardLicense>(
    name: K,
    value: StandardLicense[K],
  ) {
    setMetadata((current) => ({
      ...current,
      license: { ...current.license, [name]: value },
    }));
  }
  async function build(event: React.FormEvent) {
    event.preventDefault();
    if (!owner || !canEdit || !catalog.data || busy) return;
    const current = signal();
    if (current.aborted) return;
    const body: StandardImport = {
      metadata,
      pages: text.trim() ? [{ page: null, text }] : [],
      base_generation: catalog.data.active,
    };
    const payload = JSON.stringify(body);
    if (intent.current?.payload !== payload)
      intent.current = { payload, key: createId() };
    setBusy(true);
    setError("");
    setMessage("");
    try {
      const result = await buildStandards(scope, body, intent.current.key, current);
      if (current.aborted) return;
      await queryClient.invalidateQueries({
        queryKey: ["ndt", owner, scopeKey],
      });
      if (current.aborted) return;
      if (result.status !== "ready") {
        intent.current = null;
        throw new Error("此构建未完成或已失败。请检查版本记录后重新构建。");
      }
      setSelected(result.generation);
      setMessage("构建已通过质量检查。请核对下方版本资料后发布。");
    } catch (cause) {
      if (!current.aborted) setError(cause instanceof Error ? cause.message : "构建失败，请重试。");
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  async function activate() {
    if (!owner || !canEdit || !catalog.data || !selected || busy) return;
    const current = signal();
    if (current.aborted) return;
    const payload = JSON.stringify([selected, catalog.data.revision]);
    if (activationIntent.current?.payload !== payload)
      activationIntent.current = { payload, key: createId() };
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await activateStandards(
        scope,
        selected,
        catalog.data.revision,
        activationIntent.current.key,
        current,
      );
      if (current.aborted) return;
      await queryClient.invalidateQueries({
        queryKey: ["ndt", owner, scopeKey],
      });
      if (current.aborted) return;
      setMessage("已切换活动标准版本。历史版本仍可查看。");
      activationIntent.current = null;
    } catch (cause) {
      if (!current.aborted) setError(
        cause instanceof Error ? cause.message : "切换失败，请刷新后重试。",
      );
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  const inputClass = styles.input;

  return (
    <details
      className={styles.panel}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>标准证据库（当前仅冲击回波）</summary>
      <div>
        {catalog.isPending && open && <p role="status">正在读取标准版本…</p>}
        {catalog.error && (
          <p role="alert">
            读取失败：{catalog.error.message}{" "}
            <button type="button" onClick={() => void catalog.refetch()}>
              重试
            </button>
          </p>
        )}
        {catalog.data && (
          <>
            <div>
              <h2>标准版本</h2>
              {!catalog.data.generations.length ? (
                <p>尚未导入标准资料。</p>
              ) : (
                <label>
                  查看版本
                  <select
                    className={inputClass}
                    value={selected}
                    disabled={busy}
                    onChange={(event) => setSelected(event.target.value)}
                  >
                    <option value="">当前活动版本</option>
                    {catalog.data.generations.map((generation) => (
                      <option
                        key={generation.id}
                        value={generation.id}
                        disabled={generation.status !== "ready"}
                      >
                        {new Date(generation.created_at).toLocaleString()} ·{" "}
                        {generation.status === "ready"
                          ? generation.id === catalog.data.active
                            ? "活动"
                            : "可发布 / 回滚"
                          : generation.status === "failed"
                            ? "构建失败"
                            : "构建未完成"}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              {preview.error && (
                <p role="alert">版本读取失败：{preview.error.message}</p>
              )}
              {selected && preview.isPending && (
                <p role="status">正在读取选中版本…</p>
              )}
              <ul>
                {(selected ? preview.data : catalog.data)?.versions.map(
                  (version) => (
                    <li key={version.standard_id}>
                      <strong>
                        {version.standard_number} · {version.edition}
                      </strong>{" "}
                      — {version.title} · {statusNames[version.status]}
                      <p>
                        来源：{version.source}；授权依据：
                        {version.license.authorization_source}
                      </p>
                    </li>
                  ),
                )}
              </ul>
              {canEdit && selected && selected !== catalog.data.active && (
                <button
                  type="button"
                  disabled={busy || !preview.data}
                  onClick={() => void activate()}
                >
                  发布选中版本
                </button>
              )}
            </div>
            {canEdit && (
              <form onSubmit={(event) => void build(event)}>
                <h2>导入标准</h2>
                <fieldset disabled={busy}>
                  {(
                    [
                      ["standard_number", "标准号"],
                      ["edition", "版本 / 年份"],
                      ["title", "标准名称"],
                      ["source", "资料来源"],
                    ] as const
                  ).map(([name, label]) => (
                    <label key={name}>
                      {label}
                      <input
                        required
                        className={inputClass}
                        value={metadata[name]}
                        onChange={(event) => field(name, event.target.value)}
                      />
                    </label>
                  ))}
                  <label>
                    标准状态
                    <select
                      className={inputClass}
                      value={metadata.status}
                      onChange={(event) =>
                        field(
                          "status",
                          event.target.value as StandardMetadata["status"],
                        )
                      }
                    >
                      {Object.entries(statusNames).map(([value, label]) => (
                        <option key={value} value={value}>
                          {label}
                        </option>
                      ))}
                    </select>
                  </label>
                  {metadata.status !== "unknown" && (
                    <>
                      <label>
                        状态核验来源
                        <input
                          required
                          className={inputClass}
                          value={metadata.status_source ?? ""}
                          onChange={(event) =>
                            field("status_source", event.target.value)
                          }
                        />
                      </label>
                      <label>
                        状态核验日期
                        <input
                          required
                          type="date"
                          className={inputClass}
                          value={metadata.status_checked_on ?? ""}
                          onChange={(event) =>
                            field("status_checked_on", event.target.value)
                          }
                        />
                      </label>
                    </>
                  )}
                  {catalog.data.versions.length > 0 && (
                    <label>
                      替代的历史标准（可多选）
                      <select
                        multiple
                        className={inputClass}
                        value={metadata.replaces}
                        onChange={(event) =>
                          field(
                            "replaces",
                            Array.from(
                              event.target.selectedOptions,
                              (option) => option.value,
                            ),
                          )
                        }
                      >
                        {catalog.data.versions.map((version) => (
                          <option
                            key={version.standard_id}
                            value={version.standard_id}
                          >
                            {version.standard_number} · {version.edition}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}
                  <label>
                    授权依据
                    <input
                      required
                      className={inputClass}
                      value={metadata.license.authorization_source}
                      onChange={(event) =>
                        license("authorization_source", event.target.value)
                      }
                    />
                  </label>
                  <fieldset>
                    <legend>资料许可范围</legend>
                    {permissions.map(([name, label]) => (
                      <label key={name}>
                        <input
                          type="checkbox"
                          checked={metadata.license[name]}
                          onChange={(event) =>
                            license(name, event.target.checked)
                          }
                        />
                        {label}
                      </label>
                    ))}
                  </fieldset>
                  {metadata.license.snippets && (
                    <label>
                      片段字数上限
                      <input
                        required
                        type="number"
                        min={1}
                        max={2000}
                        className={inputClass}
                        value={metadata.license.snippet_chars}
                        onChange={(event) =>
                          license("snippet_chars", Number(event.target.value))
                        }
                      />
                    </label>
                  )}
                  <label>
                    标准正文（可留空，仅登记元数据）
                    <textarea
                      className={inputClass}
                      rows={8}
                      maxLength={200000}
                      value={text}
                      onChange={(event) => setText(event.target.value)}
                      aria-describedby="ndt-source-pages"
                    />
                  </label>
                  <p id="ndt-source-pages">
                    粘贴文本的页码记为未知；保存正文须有全文保存许可。
                  </p>
                  <button
                    type="submit"
                    disabled={
                      busy ||
                      (!!text.trim() && !metadata.license.store_full_text)
                    }
                  >
                    {busy ? "处理中…" : "构建待发布版本"}
                  </button>
                </fieldset>
              </form>
            )}
          </>
        )}
        {message && <p role="status">{message}</p>}
        {error && <p role="alert">{error}</p>}
      </div>
    </details>
  );
}
