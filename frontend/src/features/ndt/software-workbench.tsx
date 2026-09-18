"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { createId } from "@/shared/lib/ids";

import { listDatasets, validateDataset, type Dataset } from "./datasets-api";
import { useNdtScope } from "./hooks";
import { RawWaveform } from "./raw-waveform";
import {
  listSoftware,
  preflightSoftware,
  softwareAnalysisRequest,
  submitSoftwareAnalysis,
  type PreflightResult,
  type SoftwareOperation,
  type SoftwarePackage,
} from "./software-api";
import { SoftwarePairImport } from "./software-pair-import";
import { ndtKey } from "./workbench-api";

import styles from "./software-workbench.module.css";

export function SoftwareWorkbench({
  owner,
  project,
  onViewResults,
}: {
  owner: string;
  project: string;
  onViewResults?: () => void;
}) {
  const [softwareId, setSoftwareId] = useState("");
  const [operationId, setOperationId] = useState("");
  const catalog = useQuery({
    queryKey: [...ndtKey(owner, project), "software"],
    queryFn: ({ signal }) => listSoftware(project, signal),
    gcTime: 0,
    retry: false,
  });
  const software =
    catalog.data?.find((item) => item.software_id === softwareId) ??
    catalog.data?.[0];
  const operation =
    software?.operations.find((item) => item.id === operationId) ??
    software?.operations[0];
  return (
    <section aria-label="软件操作">
      <div className={styles.toolbar}>
        <h2>软件操作</h2>
        <button
          disabled={catalog.isFetching}
          onClick={() => void catalog.refetch()}
        >
          刷新软件状态
        </button>
      </div>
      {catalog.isPending && <p role="status">正在读取已接入软件…</p>}
      {catalog.error && (
        <p role="alert">软件目录读取失败：{String(catalog.error)}</p>
      )}
      {catalog.data?.length === 0 && <p>尚未登记分析软件。</p>}
      {software && operation && (
        <>
          <div className={styles.layout}>
            <label>
              分析软件
              <select
                value={software.software_id}
                onChange={(event) => {
                  setSoftwareId(event.target.value);
                  setOperationId("");
                }}
              >
                {catalog.data?.map((item) => (
                  <option key={item.software_id} value={item.software_id}>
                    {item.name} · {item.version}
                  </option>
                ))}
              </select>
            </label>
            {software.operations.length > 1 && (
              <label>
                分析操作
                <select
                  value={operation.id}
                  onChange={(event) => setOperationId(event.target.value)}
                >
                  {software.operations.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>
          <OperationPanel
            key={`${software.package_sha256}:${operation.id}`}
            owner={owner}
            project={project}
            software={software}
            operation={operation}
            onViewResults={onViewResults}
          />
        </>
      )}
    </section>
  );
}

function OperationPanel({
  owner,
  project,
  software,
  operation,
  onViewResults,
}: {
  owner: string;
  project: string;
  software: SoftwarePackage;
  operation: SoftwareOperation;
  onViewResults?: () => void;
}) {
  const client = useQueryClient();
  const submissions = useRef(
    new Map<string, { key: string; analysisId?: string }>(),
  );
  const parameterSaves = useRef(new Map<string, string>());
  const [batch, setBatch] = useState<
    Array<{ filename: string; state: string; error?: string }>
  >([]);
  const [submitting, setSubmitting] = useState(false);
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<Record<string, Dataset>>({});
  const [previewId, setPreviewId] = useState("");
  const [parameterMode, setParameterMode] = useState<
    "saved" | "original" | "override"
  >("saved");
  const override = parameterMode === "override";
  const [values, setValues] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState("");
  const [saveErrors, setSaveErrors] = useState<string[]>([]);
  const [result, setResult] = useState<PreflightResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const signal = useNdtScope(
    owner,
    `${project}:software:${software.software_id}:${operation.id}`,
  );
  const items = useQuery({
    queryKey: [...ndtKey(owner, project), "datasets", offset],
    queryFn: ({ signal }) => listDatasets(project, offset, signal),
    gcTime: 0,
    retry: false,
  });
  const chosen = Object.values(selected);
  const compatible = (item: Dataset) =>
    operation.input_formats.includes(item.source_format);

  const previewDataset =
    selected[previewId] ??
    items.data?.find((item) => item.dataset_id === previewId) ??
    chosen[0];

  function selectedParameters(): Dataset["parameters"] | null {
    if (!override) return parameterMode === "saved" ? null : {};
    const parameters: Dataset["parameters"] = {};
    for (const field of operation.parameters) {
      const value = values[field.name];
      if (value?.trim())
        parameters[field.name] = {
          value:
            field.kind === "number" || field.kind === "integer"
              ? Number(value)
              : value,
          unit: field.unit,
          source: "工作台人工输入",
        };
    }
    return parameters;
  }

  async function saveParameters() {
    if (busy || !chosen.length || !override) return;
    const current = signal();
    const parameters = selectedParameters()!;
    setBusy(true);
    setSaving(true);
    setSaveMessage("");
    setSaveErrors([]);
    setResult(null);
    setError("");
    try {
      // Input validation is independent of whether the native runner is available.
      const checked = await preflightSoftware(
        project,
        software,
        operation,
        chosen,
        parameters,
        current,
      );
      if (current.aborted) return;
      if (checked.items.some((item) => !item.input_ready)) {
        setSaveErrors(
          checked.items.flatMap((item) =>
            item.checks
              .filter((check) => check.id === "input")
              .flatMap((check) =>
                check.messages.map(
                  (message) =>
                    `${selected[item.dataset_id]?.filename ?? item.dataset_id}：${message}`,
                ),
              ),
          ),
        );
        return;
      }
      let saved = 0;
      const failures: string[] = [];
      for (const item of chosen) {
        if (current.aborted) return;
        // Already confirmed items are skipped when retrying a partial batch.
        if (JSON.stringify(item.parameters) === JSON.stringify(parameters)) {
          saved++;
          continue;
        }
        const fingerprint = JSON.stringify([
          item.dataset_id,
          item.version,
          parameters,
        ]);
        const key =
          parameterSaves.current.get(fingerprint) ?? createId();
        parameterSaves.current.set(fingerprint, key);
        try {
          const updated = await validateDataset(
            project,
            { ...item, parameters },
            item.waveform_format,
            key,
            current,
          );
          if (current.aborted) return;
          setSelected((previous) => ({
            ...previous,
            [updated.dataset_id]: updated,
          }));
          saved++;
        } catch (caught) {
          if (current.aborted) return;
          failures.push(
            `${item.filename}：保存未确认，${String(caught)}。网络中断可重试保存；版本冲突请刷新数据后核对。`,
          );
        }
      }
      setSaveErrors(failures);
      setSaveMessage(`参数已保存至 ${saved} / ${chosen.length} 组数据。`);
      if (failures.length === 0) setParameterMode("saved");
      await client.invalidateQueries({
        queryKey: [...ndtKey(owner, project), "datasets"],
      });
      await client.invalidateQueries({
        queryKey: [...ndtKey(owner, project), "dataset"],
      });
    } catch (caught) {
      if (!current.aborted)
        setSaveErrors([`参数未保存：${String(caught)}。请重试保存。`]);
    } finally {
      if (!current.aborted) {
        setBusy(false);
        setSaving(false);
      }
    }
  }

  async function preflight() {
    if (busy || !chosen.length) return;
    const current = signal();
    setBusy(true);
    setError("");
    setResult(null);
    setBatch([]);
    try {
      const checked = await preflightSoftware(
        project,
        software,
        operation,
        chosen,
        selectedParameters(),
        current,
      );
      if (!current.aborted) setResult(checked);
    } catch (caught) {
      if (!current.aborted) setError(`检查未完成：${String(caught)}`);
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }

  async function submitBatch() {
    if (busy || !result?.summary.executable) return;
    const current = signal();
    const eligible = chosen.filter((item) =>
      result.items.some(
        (check) =>
          check.dataset_id === item.dataset_id &&
          check.dataset_version === item.version &&
          check.can_submit,
      ),
    );
    setBusy(true);
    setSubmitting(true);
    setError("");
    const rows = eligible.map((item) => ({
      filename: item.filename,
      state: "待提交",
      error: undefined as string | undefined,
    }));
    setBatch([...rows]);
    try {
      for (const [index, item] of eligible.entries()) {
        if (current.aborted) break;
        const request = softwareAnalysisRequest(
          software,
          operation,
          item,
          selectedParameters() ?? item.parameters,
        );
        const fingerprint = JSON.stringify(request);
        const submission = submissions.current.get(fingerprint) ?? {
          key: createId(),
        };
        submissions.current.set(fingerprint, submission);
        try {
          if (!submission.analysisId) {
            const job = await submitSoftwareAnalysis(
              project,
              request,
              submission.key,
              current,
            );
            submission.analysisId = job.analysis_id;
          }
          rows[index] = {
            filename: item.filename,
            state: "已提交",
            error: undefined,
          };
        } catch (caught) {
          if (current.aborted) break;
          rows[index] = {
            filename: item.filename,
            state: "提交未确认",
            error: String(caught),
          };
        }
        if (!current.aborted) setBatch([...rows]);
      }
      if (!current.aborted)
        await client.invalidateQueries({
          queryKey: [...ndtKey(owner, project), "analyses"],
        });
    } finally {
      if (!current.aborted) {
        setBusy(false);
        setSubmitting(false);
      }
    }
  }

  return (
    <>
      {software.runtime.blockers.length > 0 && (
        <p role="alert">{software.runtime.blockers.join(" ")}</p>
      )}
      {operation.input_formats.includes("telegraphpole-oac3-bin-v1") && (
        <SoftwarePairImport owner={owner} project={project} />
      )}
      <form
        className={styles.submit}
        onSubmit={(event) => {
          event.preventDefault();
          void preflight();
        }}
      >
        <div className={styles.layout}>
          <div>
            <div className={styles.toolbar}>
              <h3 className={styles.anchor}>选择数据 · 已选 {chosen.length}</h3>
              <button
                type="button"
                disabled={busy || items.isFetching}
                onClick={() => {
                  setSelected({});
                  setPreviewId("");
                  setResult(null);
                  void items.refetch();
                }}
              >
                刷新数据
              </button>
            </div>
            {items.isPending && <p role="status">正在读取数据…</p>}
            {items.error && <p role="alert">{String(items.error)}</p>}
            {items.data?.length === 0 && (
              <p>此页没有数据，可先导入成对原件。</p>
            )}
            <div className={styles.selection}>
              {items.data?.map((item) => (
                <div
                  key={item.dataset_id}
                  className={styles.dataRow}
                  data-preview={previewDataset?.dataset_id === item.dataset_id}
                >
                  <label>
                    <input
                      type="checkbox"
                      disabled={
                        busy ||
                        !compatible(item) ||
                        (!selected[item.dataset_id] && chosen.length >= 100)
                      }
                      checked={Boolean(selected[item.dataset_id])}
                      onChange={(event) => {
                        setResult(null);
                        if (event.target.checked) setPreviewId(item.dataset_id);
                        setSelected((previous) => {
                          const next = { ...previous };
                          if (event.target.checked)
                            next[item.dataset_id] = item;
                          else delete next[item.dataset_id];
                          return next;
                        });
                      }}
                    />
                    <span>
                      {item.filename} · v
                      {selected[item.dataset_id]?.version ?? item.version}
                      <small>
                        {!compatible(item)
                          ? "不适用此操作"
                          : item.validation_status === "valid"
                            ? "文件结构已校验"
                            : "待校验"}
                      </small>
                    </span>
                  </label>
                  {compatible(item) && (
                    <button
                      type="button"
                      aria-pressed={
                        previewDataset?.dataset_id === item.dataset_id
                      }
                      aria-label={`预览 ${item.filename} v${item.version}`}
                      onClick={() => setPreviewId(item.dataset_id)}
                    >
                      波形
                    </button>
                  )}
                </div>
              ))}
            </div>
            <button
              type="button"
              disabled={busy || offset === 0 || items.isFetching}
              onClick={() => setOffset(Math.max(0, offset - 50))}
            >
              上一页
            </button>
            <button
              type="button"
              disabled={busy || items.data?.length !== 50 || items.isFetching}
              onClick={() => setOffset(offset + 50)}
            >
              下一页
            </button>
            {chosen.length > 0 && (
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  setSelected({});
                  setPreviewId("");
                  setResult(null);
                }}
              >
                清除选择
              </button>
            )}
          </div>
          <div>
            <h3>分析参数</h3>
            {operation.parameters.length > 0 && (
              <label className={styles.parameterMode}>
                参数来源
                <select
                  value={parameterMode}
                  disabled={busy}
                  onChange={(event) => {
                    const enabled = event.target.value === "override";
                    setParameterMode(
                      event.target.value as "saved" | "original" | "override",
                    );
                    setResult(null);
                    setSaveMessage("");
                    setSaveErrors([]);
                    if (enabled) {
                      const source =
                        previewDataset?.software_metadata?.pole_values ?? {};
                      setValues(
                        Object.fromEntries(
                          operation.parameters.map((field) => [
                            field.name,
                            parameterMode === "saved" &&
                            previewDataset?.parameters[field.name] !== undefined
                              ? String(
                                  previewDataset.parameters[field.name]!.value,
                                )
                              : field.name === "pole_mode"
                                ? "0"
                                : field.source_field &&
                                    source[field.source_field] !== undefined
                                  ? String(source[field.source_field])
                                  : "",
                          ]),
                        ),
                      );
                    }
                  }}
                >
                  <option value="saved">各组使用已保存参数</option>
                  <option value="original">各组使用原文件参数</option>
                  <option value="override">统一修改本次所选数据</option>
                </select>
              </label>
            )}
            {parameterMode === "saved" && (
              <p className={styles.muted}>未保存过参数的数据沿用原文件。</p>
            )}
            {override && (
              <>
                <p className={styles.muted}>
                  以下参数应用到本次选中的全部 {chosen.length}{" "}
                  组数据，长度沿用原文件单位。
                </p>
                {software.runtime.parameter_blockers?.map((message) => (
                  <p role="alert" key={message}>
                    {message}
                  </p>
                ))}
                {operation.parameters.map((field) => (
                  <label key={field.name}>
                    {field.label}
                    {field.kind === "choice" ? (
                      <select
                        required
                        disabled={busy}
                        value={values[field.name] ?? ""}
                        onChange={(event) => {
                          setResult(null);
                          setSaveMessage("");
                          setSaveErrors([]);
                          setValues({
                            ...values,
                            [field.name]: event.target.value,
                          });
                        }}
                      >
                        <option value="">请选择</option>
                        {field.choices.map((choice) => (
                          <option key={choice} value={choice}>
                            {field.choice_labels?.[choice] ?? choice}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        required
                        disabled={busy}
                        type={field.kind === "text" ? "text" : "number"}
                        step={field.kind === "integer" ? 1 : "any"}
                        min={field.minimum ?? undefined}
                        max={field.maximum ?? undefined}
                        maxLength={500}
                        value={values[field.name] ?? ""}
                        onChange={(event) => {
                          setResult(null);
                          setSaveMessage("");
                          setSaveErrors([]);
                          setValues({
                            ...values,
                            [field.name]: event.target.value,
                          });
                        }}
                      />
                    )}
                  </label>
                ))}
                <div className={styles.parameterActions}>
                  <button
                    type="button"
                    disabled={busy || chosen.length === 0}
                    onClick={(event) => {
                      if (event.currentTarget.form?.reportValidity())
                        void saveParameters();
                    }}
                  >
                    {saving
                      ? "正在保存…"
                      : `保存参数${chosen.length ? `（${chosen.length} 组）` : ""}`}
                  </button>
                  {!saving && !saveMessage && (
                    <span className={styles.muted}>修改尚未保存</span>
                  )}
                </div>
              </>
            )}
            {saveMessage && <p role="status">{saveMessage}</p>}
            {saveErrors.length > 0 && (
              <ul role="alert">
                {saveErrors.map((message, index) => (
                  <li key={index}>{message}</li>
                ))}
              </ul>
            )}
            {!override && previewDataset?.software_metadata && (
              <dl className={styles.originalParameters}>
                {operation.parameters
                  .filter(
                    (field) =>
                      field.source_field !== null ||
                      (parameterMode === "saved" &&
                        previewDataset.parameters[field.name]),
                  )
                  .map((field) => {
                    const value =
                      parameterMode === "saved" &&
                      previewDataset.parameters[field.name]
                        ? previewDataset.parameters[field.name]!.value
                        : previewDataset.software_metadata?.pole_values[
                            field.source_field!
                          ];
                    return (
                      <div key={field.name}>
                        <dt>{field.label}</dt>
                        <dd>
                          {value === undefined
                            ? "文件未提供"
                            : (field.choice_labels?.[String(value)] ?? value)}
                        </dd>
                      </div>
                    );
                  })}
              </dl>
            )}
          </div>
        </div>
        {previewDataset?.source_format === "telegraphpole-oac3-bin-v1" ? (
          <RawWaveform
            key={`${previewDataset.dataset_id}:${previewDataset.version}`}
            owner={owner}
            project={project}
            dataset={previewDataset}
          />
        ) : (
          <p className={styles.muted}>选择数据或点击波形以预览原始记录。</p>
        )}
        <button type="submit" disabled={busy || chosen.length === 0}>
          {busy && !submitting && !saving
            ? "正在检查…"
            : `检查运行条件${chosen.length ? `（${chosen.length} 组）` : ""}`}
        </button>
        <button
          type="button"
          className={styles.runButton}
          disabled={
            busy || !result?.summary.executable || !software.runtime.can_execute
          }
          onClick={() => void submitBatch()}
          title={result ? undefined : "先选择数据并检查运行条件"}
        >
          {submitting
            ? "正在提交…"
            : `提交运行${result?.summary.executable ? `（${result.summary.executable} 组）` : ""}`}
        </button>
        <p className={styles.muted}>
          厂商原始输出仅供复核，指标单位与工程结论需确认。
        </p>
      </form>
      {batch.length > 0 && (
        <div className={styles.result} role="region" aria-label="批量提交状态">
          <p role="status">
            已提交 {batch.filter((item) => item.state === "已提交").length} /{" "}
            {batch.length} 组。
          </p>
          <a
            className={styles.actionLink}
            href="#analysis-tasks"
            onClick={
              onViewResults
                ? (event) => {
                    event.preventDefault();
                    onViewResults();
                  }
                : undefined
            }
          >
            查看运行任务与结果
          </a>
          {batch.some((item) => item.error) && (
            <p>未确认项可再次点击提交，沿用原请求继续确认。</p>
          )}
          <details open={batch.some((item) => item.error)}>
            <summary>逐项提交状态</summary>
            <ul>
              {batch.map((item, index) => (
                <li key={index}>
                  {item.filename} · {item.state}
                  {item.error && <p role="alert">{item.error}</p>}
                </li>
              ))}
            </ul>
          </details>
        </div>
      )}
      {error && <p role="alert">{error}</p>}
      {result && (
        <div
          className={styles.result}
          role="region"
          aria-label="运行条件检查结果"
        >
          <h3>检查结果</h3>
          <p role="status">
            共 {result.summary.total} 组，输入就绪 {result.summary.input_ready}{" "}
            组，可执行 {result.summary.executable} 组。
          </p>
          {result.items.map((item) => (
            <details key={item.dataset_id} open={!item.input_ready}>
              <summary>
                {selected[item.dataset_id]?.filename ?? item.dataset_id} · v
                {item.dataset_version} ·{" "}
                {item.can_submit
                  ? "可提交运行"
                  : item.input_ready
                    ? "输入就绪，执行受阻"
                    : "输入需处理"}
              </summary>
              <ul>
                {item.checks.flatMap((check) =>
                  check.messages.map((message, index) => (
                    <li key={`${check.id}:${index}`}>{message}</li>
                  )),
                )}
              </ul>
            </details>
          ))}
        </div>
      )}
    </>
  );
}
