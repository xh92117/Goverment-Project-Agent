"use client";

import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";

import { ApiError } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import { AnalysisExportMenu } from "./analysis-export-menu";
import {
  AnalysisImageResult,
  AnalysisResultPanel,
  RecordResultsTable,
  TELEGRAPHPOLE_RECIPE_ID,
  analysisErrorMessage,
  formatVendorValue,
} from "./analysis-result";
import { listNdtProjects } from "./api";
import { IAE_INPUT_FORMAT, TELEGRAPHPOLE_INPUT_FORMAT, listDatasets, validateDataset, type Dataset } from "./datasets-api";
import { useNdtScope } from "./hooks";
import { RawWaveform } from "./raw-waveform";
import {
  analysisMatchesOperation,
  listSoftware,
  matchSoftware,
  preflightSoftware,
  softwareAnalysisRequest,
  submitSoftwareAnalysis,
  type SoftwareOperation,
  type SoftwarePackage,
} from "./software-api";
import { SoftwarePairImport } from "./software-pair-import";
import { SoftwarePicker } from "./software-picker";
import {
  analysisListPollInterval,
  analysisResultUrl,
  cancelAnalysis,
  deleteAnalysis,
  getAnalysisResult,
  getAnalysisStatus,
  listAnalyses,
  ndtKey,
  publishAnalysisResult,
  retryAnalysis,
  type Analysis,
} from "./workbench-api";

import styles from "./software-workbench.module.css";

type ParameterMode = "original" | "custom";
type TaskAction = "cancel" | "retry";
type Submissions = Map<string, { key: string; analysisId?: string }>;
const commonIaeParameters = new Set([
  "analysis_method", "fft_type", "frequency_start", "frequency_end",
  "mem_time_min", "mem_time_max", "mem_time_interval",
  "wave_speed", "image_width", "image_height",
]);
const iaeOriginalDefaults = new Set(["mileage_start", "point_interval", "wave_speed"]);

function formatParameter(value: number | string) {
  return typeof value === "number" ? String(Number(value.toPrecision(7))) : value;
}

function originalParameter(dataset: Dataset | undefined, sourceField: string) {
  const metadata = dataset?.software_metadata;
  const fields: unknown = dataset?.source_format === TELEGRAPHPOLE_INPUT_FORMAT
    ? metadata?.pole_values
    : metadata;
  const value = sourceField.split(".").reduce<unknown>((current, name) => (
    current && typeof current === "object" && Object.hasOwn(current, name)
      ? (current as Record<string, unknown>)[name]
      : undefined
  ), fields);
  return typeof value === "number" || typeof value === "string" ? value : undefined;
}

export function SoftwareWorkbench({
  owner, project, projectPicker,
}: {
  owner: string; project: string; projectPicker: ReactNode;
}) {
  const [softwareId, setSoftwareId] = useState("");
  const [operationId, setOperationId] = useState("");
  const [selected, setSelected] = useState<Dataset | null>(null);
  const submissions = useRef<Submissions>(new Map());
  const items = useInfiniteQuery({
    queryKey: [...ndtKey(owner, project), "datasets", "software-pages"],
    queryFn: ({ signal, pageParam }) => listDatasets(project, pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: (lastPage, pages) => lastPage.length === 50 ? pages.length * 50 : undefined,
    gcTime: 0,
    retry: false,
  });
  const datasets = [...new Map((items.data?.pages.flat() ?? []).map((item) => [item.dataset_id, item])).values()];
  const refreshed = datasets.find((item) => item.dataset_id === selected?.dataset_id);
  const current = refreshed && selected && refreshed.version >= selected.version ? refreshed : selected;
  const catalog = useQuery({
    queryKey: [...ndtKey(owner, project), "software"],
    queryFn: ({ signal }) => listSoftware(project, signal),
    gcTime: 0,
    retry: false,
  });
  const match = useQuery({
    queryKey: [...ndtKey(owner, project), "software-match", catalog.dataUpdatedAt, softwareId, operationId, current?.dataset_id, current?.version, current?.raw_sha256, current?.input_manifest_sha256],
    queryFn: ({ signal }) => matchSoftware(project, current!, softwareId || undefined, operationId || undefined, signal),
    enabled: Boolean(current && catalog.data?.length),
    retry: false,
    gcTime: 0,
  });
  const unique = match.data?.candidates.length === 1 && !match.data.candidates[0]?.blockers.length ? match.data.candidates[0] : undefined;
  const software = catalog.data?.find((item) => item.software_id === (softwareId || unique?.software_id))
    ?? (!current && catalog.data?.length === 1 ? catalog.data[0] : undefined);
  const operation = operationId
    ? software?.operations.find((item) => item.id === operationId)
    : software?.operations.find((item) => item.id === unique?.operation_id)
      ?? (software?.operations.length === 1 ? software.operations[0] : undefined);
  const choices = operation ? datasets.filter((item) => operation.input_formats.includes(item.source_format)) : datasets;
  if (current && (!operation || operation.input_formats.includes(current.source_format))
    && !choices.some((item) => item.dataset_id === current.dataset_id)) choices.unshift(current);
  const dataset = operation ? choices.find((item) => item.dataset_id === current?.dataset_id) ?? choices[0] : current;

  const upload = catalog.data?.some((item) => item.operations.some((entry) => entry.requires_companion))
    && (!operation || operation.requires_companion) ? (
      <SoftwarePairImport
        key={softwareId}
        owner={owner}
        project={project}
        softwareId={softwareId || undefined}
        onImported={setSelected}
      />
    ) : null;

  const intake = (
    <div className={styles.intake}>
      {catalog.isPending && <p role="status">正在读取分析软件…</p>}
      {catalog.error && <p role="alert">软件目录读取失败：{String(catalog.error)} <button type="button" onClick={() => void catalog.refetch()}>重试</button></p>}
      {catalog.data?.length === 0 && <p>尚未登记分析软件。</p>}
      {choices.length > 0 && (
        <div className={styles.datasetBar}>
          <label>
            当前数据
            <select aria-label="当前数据" value={dataset?.dataset_id ?? ""} onChange={(event) => setSelected(choices.find((item) => item.dataset_id === event.target.value) ?? null)}>
              {!operation && <option value="">请选择数据</option>}
              {choices.map((item) => <option key={item.dataset_id} value={item.dataset_id}>{item.filename} · v{item.version}</option>)}
            </select>
          </label>
          {dataset?.software_metadata && (
            <div className={styles.datasetMetadata}>
              {operation?.result_kind === "vendor_image_unreviewed" && dataset.companion && <div>{dataset.companion.filename}</div>}
              <span>{dataset.software_metadata.records ?? "—"} 条记录 · {dataset.software_metadata.channels ?? "—"} 通道</span>
            </div>
          )}
        </div>
      )}
      {items.error && <p role="alert">数据读取失败：{String(items.error)}</p>}
      {items.isPending && <p role="status">正在读取项目数据…</p>}
      {items.hasNextPage && (
        <div className={styles.historyPaging}>
          <button type="button" disabled={items.isFetchingNextPage} onClick={() => void items.fetchNextPage()}>
            {items.isFetchingNextPage ? "正在加载数据…" : "加载更多数据"}
          </button>
        </div>
      )}
      {match.error && <p role="alert">软件匹配失败：{String(match.error)}</p>}
      {match.data?.needs_choice && current && <p role="status">请选择适用于当前数据的分析软件或操作。</p>}
      {match.data?.candidates.length === 1 && match.data.candidates[0]?.blockers.map((message) => (
        <p role="alert" key={message}>{message}</p>
      ))}
    </div>
  );

  return (
    <section className={styles.studio} aria-label="数据分析软件">
      <div className={styles.projectSoftwareRow} role="group" aria-label="项目与分析输入">
        {projectPicker}
        {catalog.data && catalog.data.length > 0 && (
          <div className={styles.softwarePicker}>
            <SoftwarePicker catalog={catalog.data} selected={software} onSelect={(id) => { setSoftwareId(id); setOperationId(""); }} />
            {software && software.operations.length > 1 && (
              <select aria-label="分析操作" value={operation?.id ?? ""} onChange={(event) => setOperationId(event.target.value)}>
                {!operation && <option value="" disabled>请选择分析操作</option>}
                {software.operations.map((item) => (
                  <option key={item.id} value={item.id}>{item.name}</option>
                ))}
              </select>
            )}
          </div>
        )}
        {upload}
      </div>
      {software && operation ? (
        <OperationStudio
          key={`${owner}:${project}:${software.software_id}:${software.package_sha256}:${operation.id}`}
          owner={owner}
          project={project}
          software={software}
          operation={operation}
          submissions={submissions}
          dataset={dataset ?? undefined}
          onSelected={setSelected}
          intake={intake}
        />
      ) : intake}
      <AnalysisHistory owner={owner} project={project} catalog={catalog.data ?? []} />
    </section>
  );
}

function OperationStudio({
  owner,
  project,
  software,
  operation,
  submissions,
  dataset,
  onSelected,
  intake,
}: {
  owner: string;
  project: string;
  software: SoftwarePackage;
  operation: SoftwareOperation;
  submissions: RefObject<Submissions>;
  dataset?: Dataset;
  onSelected: (dataset: Dataset) => void;
  intake: ReactNode;
}) {
  const client = useQueryClient();
  const signal = useNdtScope(owner, `${project}:software:${software.software_id}:${operation.id}`);
  const parameterSaves = useRef(new Map<string, string>());
  const dialog = useRef<HTMLDialogElement>(null);
  const [modeOverride, setModeOverride] = useState<{
    datasetId: string;
    version: number;
    mode: ParameterMode;
  } | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [draftMode, setDraftMode] = useState<ParameterMode>("original");
  const [values, setValues] = useState<Record<string, string>>({});
  const [taskParameters, setTaskParameters] = useState<Record<string, Dataset["parameters"]>>({});
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const taskRequest = useRef(false);
  const [taskActionPending, setTaskActionPending] = useState(false);
  const [exportContainer, setExportContainer] = useState<HTMLDivElement | null>(null);
  const datasetVersionKey = dataset ? `${dataset.dataset_id}:${dataset.version}` : "";
  const [problem, setProblem] = useState({ datasetVersionKey, message: "" });
  const error = problem.datasetVersionKey === datasetVersionKey ? problem.message : "";
  const setError = (message: string) => setProblem({ datasetVersionKey, message });
  const [activeSubmissions, setActiveSubmissions] = useState<Record<string, string>>({});
  function followAnalysis(analysisId: string) {
    setActiveSubmissions((previous) => ({ ...previous, [datasetVersionKey]: analysisId }));
  }

  const taskParameterMode = operation.parameter_mode === "task";
  const compactIaeSettings = taskParameterMode && software.software_id === "iae";
  const showsImage = operation.result_kind === "vendor_image_unreviewed";
  const showsWaveform = dataset?.source_format === TELEGRAPHPOLE_INPUT_FORMAT || dataset?.source_format === IAE_INPUT_FORMAT;
  const isPoleOperation = operation.recipe_id === TELEGRAPHPOLE_RECIPE_ID;
  const hasParameters = operation.parameters.length > 0;
  const visibleFields = operation.parameters.filter((field) => (
    Object.entries(field.applies_when ?? {}).every(([selector, selection]) => selection.includes(values[selector] ?? ""))
  ));
  const editableFields = compactIaeSettings && !showAdvanced
    ? visibleFields.filter((field) => commonIaeParameters.has(field.name))
    : visibleFields;
  const fieldGroups = [...new Set(editableFields.map((field) => field.group ?? ""))];
  const defaults: Record<string, string | number> = operation.default_profile?.parameters ?? {};
  const defaultMethod = defaults.analysis_method === "sdk_default" ? undefined
    : operation.parameters.find((field) => field.name === "analysis_method")
      ?.choice_labels?.[String(defaults.analysis_method)];
  const defaultInterval = defaults.mem_time_min !== undefined && defaults.mem_time_max !== undefined
    ? `${defaults.mem_time_min}–${defaults.mem_time_max} ms`
    : undefined;
  function choicePlaceholder(field: SoftwareOperation["parameters"][number]) {
    if (field.name === "analysis_method" && taskParameterMode) {
      return defaultMethod ? `沿用 SDK 默认（${defaultMethod}）` : "沿用 SDK 默认";
    }
    if (field.preset != null) {
      return `预设 · ${field.choice_labels?.[String(field.preset)] ?? field.preset}`;
    }
    return field.source_field ? "沿用原件设置" : "请选择";
  }
  const runtime = operation.runtime ?? software.runtime;
  const datasetParameters = taskParameterMode
    ? taskParameters[datasetVersionKey] ?? dataset?.parameters
    : dataset?.parameters;
  const savedParameters = Object.fromEntries(operation.parameters.flatMap((field) => {
    const saved = datasetParameters?.[field.name];
    return saved?.unit === field.unit ? [[field.name, saved]] : [];
  }));
  const activeAnalysisId = activeSubmissions[datasetVersionKey] ?? "";
  const runMode: ParameterMode = modeOverride?.datasetId === dataset?.dataset_id && modeOverride?.version === dataset?.version
    ? modeOverride?.mode ?? "original"
    : Object.keys(savedParameters).length > 0 ? "custom" : "original";
  const defaultParameterSource = isPoleOperation ? "原文件参数" : "默认参数";
  const defaultParameterLabel = `使用${defaultParameterSource}`;
  const customParameterSource = taskParameterMode ? "下次分析自定义参数" : "已保存自定义参数";
  const customParameterLabel = taskParameterMode ? "应用到下次分析" : "保存自定义参数";
  const parameterDetails = operation.parameters.flatMap((field) => {
    const value = runMode === "custom" ? savedParameters[field.name]?.value
      : !taskParameterMode && field.source_field ? originalParameter(dataset, field.source_field) : undefined;
    if (value === undefined) return [];
    return [`${field.label} ${field.choice_labels?.[String(value)] ?? formatParameter(value)}${field.unit === "选项" ? "" : ` ${field.unit}`}`];
  }).slice(0, 3);
  const parameterSource = runMode === "original" ? defaultParameterSource : customParameterSource;
  const parameterSummary = (runMode === "original" ? [defaultMethod, defaultInterval, ...parameterDetails] : parameterDetails)
    .filter(Boolean).join(" · ");

  const analyses = useQuery({
    queryKey: [...ndtKey(owner, project), "analyses", 0],
    queryFn: ({ signal }) => listAnalyses(project, 0, signal),
    gcTime: 0,
    retry: false,
    refetchInterval: (query) => analysisListPollInterval("", query.state.data),
  });
  const activeStatus = useQuery({
    queryKey: [...ndtKey(owner, project), "analysis-status", activeAnalysisId],
    queryFn: ({ signal }) => getAnalysisStatus(project, activeAnalysisId, signal),
    enabled: Boolean(activeAnalysisId),
    gcTime: 0,
    retry: false,
    refetchInterval: (query) => analysisListPollInterval(activeAnalysisId, query.state.data ? [query.state.data] : undefined),
  });
  const matchingAnalysis = (item: Analysis) => Boolean(dataset && analysisMatchesOperation(item, software, operation, dataset));
  const candidates = (analyses.data ?? []).filter(matchingAnalysis);
  const analysis = activeAnalysisId
    ? (activeStatus.data?.analysis_id === activeAnalysisId && matchingAnalysis(activeStatus.data)
      ? activeStatus.data
      : candidates.find((item) => item.analysis_id === activeAnalysisId))
    : candidates[0];
  const terminal = Boolean(analysis && ["succeeded", "failed", "cancelled", "needs_attention"].includes(analysis.state));
  const result = useQuery({
    queryKey: [...ndtKey(owner, project), "analysis-result", analysis?.analysis_id ?? ""],
    queryFn: ({ signal }) => getAnalysisResult(project, analysis!.analysis_id, signal),
    enabled: terminal,
    gcTime: 0,
    retry: false,
  });
  const taskRunning = analysis
    ? ["queued", "running", "cancel_requested"].includes(analysis.state)
    : Boolean(activeAnalysisId);
  const taskAction = analysis && analysisActions.get(analysis.state);
  const taskActionLabel = taskAction === "cancel" ? "停止分析" : "重试原任务";
  const previousAnalysis = showsImage && (taskRunning || (terminal && result.isPending))
    ? candidates.find((item) => item.state === "succeeded" && item.analysis_id !== analysis?.analysis_id)
    : undefined;
  const previousResult = useQuery({
    queryKey: [...ndtKey(owner, project), "analysis-result", previousAnalysis?.analysis_id ?? ""],
    queryFn: ({ signal }) => getAnalysisResult(project, previousAnalysis!.analysis_id, signal),
    enabled: Boolean(previousAnalysis),
    gcTime: 0,
    retry: false,
  });
  const previousImage = previousResult.data?.analysis_id === previousAnalysis?.analysis_id
    ? previousResult.data
    : undefined;

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (settingsOpen && !element.open) element.showModal();
    if (!settingsOpen && element.open) element.close();
  }, [settingsOpen]);

  function openSettings() {
    if (!dataset) return;
    setDraftMode(runMode);
    setShowAdvanced(runMode === "custom" && Object.keys(savedParameters).some((name) => !commonIaeParameters.has(name)));
    setValues(Object.fromEntries(operation.parameters.map((field) => {
      const saved = savedParameters[field.name]?.value;
      const original = field.source_field ? originalParameter(dataset, field.source_field) : undefined;
      const poleModeDefault = isPoleOperation && field.name === "pole_mode" ? "0" : "";
      return [field.name, String(saved ?? (taskParameterMode ? "" : original ?? poleModeDefault))];
    })));
    setError("");
    setSettingsOpen(true);
  }

  function customParameters(): Dataset["parameters"] {
    return Object.fromEntries(visibleFields.filter((field) => values[field.name]?.trim()).map((field) => [
      field.name,
      {
        value: field.kind === "number" || field.kind === "integer" ? Number(values[field.name]) : (values[field.name] ?? ""),
        unit: field.unit,
        source: "工作台人工输入",
      },
    ]));
  }

  async function saveCustom() {
    if (!dataset || saving) return;
    const current = signal();
    if (current.aborted) return;
    const parameters = customParameters();
    setSaving(true);
    setError("");
    try {
      const checked = await preflightSoftware(project, software, operation, [dataset], parameters, current);
      if (current.aborted) return;
      const input = checked.items[0];
      if (!input?.input_ready) {
        const messages = input?.checks.flatMap((check) => check.messages).join(" ");
        throw new Error(messages?.length ? messages : "输入数据未就绪。");
      }
      if (taskParameterMode) {
        setTaskParameters((previous) => ({ ...previous, [datasetVersionKey]: parameters }));
        setModeOverride({
          datasetId: dataset.dataset_id,
          version: dataset.version,
          mode: Object.keys(parameters).length ? "custom" : "original",
        });
        setSettingsOpen(false);
        return;
      }
      if (JSON.stringify(savedParameters) === JSON.stringify(parameters)) {
        setModeOverride({ datasetId: dataset.dataset_id, version: dataset.version, mode: "custom" });
        setSettingsOpen(false);
        return;
      }
      const fingerprint = JSON.stringify([dataset.dataset_id, dataset.version, parameters]);
      const key = parameterSaves.current.get(fingerprint) ?? createId();
      parameterSaves.current.set(fingerprint, key);
      const retained = Object.fromEntries(Object.entries(dataset.parameters).filter(([name]) => (
        !operation.parameters.some((field) => field.name === name)
      )));
      const updated = await validateDataset(
        project,
        { ...dataset, parameters: { ...retained, ...parameters } },
        dataset.waveform_format,
        key,
        current,
      );
      if (current.aborted) return;
      onSelected(updated);
      setModeOverride({ datasetId: updated.dataset_id, version: updated.version, mode: "custom" });
      followAnalysis("");
      setSettingsOpen(false);
      await client.invalidateQueries({ queryKey: [...ndtKey(owner, project), "datasets"] });
    } catch (caught) {
      if (!current.aborted) setError(`参数保存失败：${String(caught)}`);
    } finally {
      if (!current.aborted) setSaving(false);
    }
  }

  async function runAnalysis() {
    if (!dataset || running || taskRequest.current) return;
    const current = signal();
    if (current.aborted) return;
    const parameters = runMode === "custom" ? savedParameters : {};
    let submissionAttempted = false;
    let accepted = false;
    setRunning(true);
    setError("");
    try {
      const checked = await preflightSoftware(project, software, operation, [dataset], parameters, current);
      if (current.aborted) return;
      const item = checked.items[0];
      if (!item?.can_submit) {
        const messages = item?.checks.flatMap((check) => check.messages).join(" ");
        throw new Error(messages?.length ? messages : "当前数据暂不能分析。");
      }
      const request = softwareAnalysisRequest(software, operation, dataset, parameters);
      const fingerprint = JSON.stringify(request);
      // Only retire a known finished submission; a lost response keeps its key.
      const requests = submissions.current;
      if (terminal && requests.get(fingerprint)?.analysisId === analysis?.analysis_id) requests.delete(fingerprint);
      const submission = requests.get(fingerprint) ?? { key: createId() };
      requests.set(fingerprint, submission);
      if (!submission.analysisId) {
        submissionAttempted = true;
        const job = await submitSoftwareAnalysis(project, request, submission.key, current);
        if (current.aborted) return;
        submission.analysisId = job.analysis_id;
      }
      if (current.aborted) return;
      accepted = true;
      followAnalysis(submission.analysisId);
      const refreshed = await analyses.refetch();
      if (refreshed.error) throw refreshed.error;
    } catch (caught) {
      let message = "分析未提交";
      if (submissionAttempted) message = "分析提交结果尚未确认，重试会核对同一请求";
      if (accepted) message = "分析已提交，暂未读取到最新状态，将继续核对";
      if (!current.aborted) setError(`${message}：${String(caught)}`);
    } finally {
      if (!current.aborted) setRunning(false);
    }
  }

  async function changeTask(action: TaskAction) {
    if (!analysis || running || taskRequest.current || action !== taskAction) return;
    const current = signal();
    if (current.aborted) return;
    const fingerprint = JSON.stringify([action, analysis.analysis_id, analysis.revision]);
    const request = submissions.current.get(fingerprint) ?? { key: createId() };
    submissions.current.set(fingerprint, request);
    const send = action === "cancel" ? cancelAnalysis : retryAnalysis;
    taskRequest.current = true;
    setTaskActionPending(true);
    setError("");
    try {
      const receipt = await send(project, analysis, request.key, current);
      if (current.aborted) return;
      if (receipt.project_id !== project || !matchingAnalysis(receipt) ||
        (action === "cancel" && receipt.analysis_id !== analysis.analysis_id)) {
        throw new Error("任务回执与当前分析不一致。");
      }
      submissions.current.delete(fingerprint);
      const statusKey = [...ndtKey(owner, project), "analysis-status", receipt.analysis_id];
      client.setQueryData<Analysis>(statusKey, (cached) =>
        cached && cached.revision > receipt.revision ? cached : receipt);
      followAnalysis(receipt.analysis_id);
      void client.invalidateQueries({ queryKey: statusKey });
      void client.invalidateQueries({ queryKey: [...ndtKey(owner, project), "analyses"] });
    } catch (caught) {
      if (current.aborted) return;
      const status = caught instanceof ApiError ? caught.status : undefined;
      const rejected = status !== undefined && status >= 400 && status < 500;
      setError(`${taskActionLabel}请求${rejected ? "失败" : "结果尚未确认"}：${String(caught)}`);
      if (status === 404 || status === 409) {
        const queryKey = [...ndtKey(owner, project), "analysis-status", analysis.analysis_id];
        void client.invalidateQueries({ queryKey: [...ndtKey(owner, project), "analyses"] });
        void client.cancelQueries({ queryKey, exact: true }).then(() => {
          if (current.aborted) return;
          return client.fetchQuery({
            queryKey,
            queryFn: () => getAnalysisStatus(project, analysis.analysis_id, current),
            staleTime: 0,
            retry: false,
          });
        }).catch((refreshError: unknown) => {
          if (current.aborted || !(refreshError instanceof ApiError) || refreshError.status !== 404) return;
          setActiveSubmissions((previous) => previous[datasetVersionKey] === analysis.analysis_id
            ? { ...previous, [datasetVersionKey]: "" }
            : previous);
        });
      }
    } finally {
      taskRequest.current = false;
      if (!current.aborted) setTaskActionPending(false);
    }
  }

  return (
    <>
      <div className={styles.commandActions} role="group" aria-label="分析命令">
        {hasParameters && <button type="button" disabled={!dataset} onClick={openSettings} aria-haspopup="dialog">分析参数设定</button>}
        <button
          type="button"
          className={styles.runButton}
          disabled={!dataset || running || taskActionPending || (showsImage && taskRunning && !activeStatus.error) || !runtime.can_execute || !operation.recipe_id || !operation.recipe_version}
          onClick={() => void runAnalysis()}
        >
          {running ? "正在启动分析…" : "分析数据"}
        </button>
        <div className={styles.commandExport} ref={setExportContainer} />
      </div>
      {!dataset && intake}
      {runtime.blockers.length > 0 && <p role="alert">{runtime.blockers.join(" ")}</p>}
      {dataset ? (
          <div className={styles.analysisWorkspace}>
            <div className={styles.wavePane}>
              {intake}
              {hasParameters && (
                <p className={styles.parameterSummary}>
                  <strong data-custom={runMode === "custom"}>{parameterSource}</strong>
                  {parameterSummary && ` · ${parameterSummary}`}
                </p>
              )}
              {showsWaveform && (
                <RawWaveform
                  key={`${dataset.dataset_id}:${dataset.version}`}
                  owner={owner}
                  project={project}
                  dataset={dataset}
                />
              )}
            </div>
            <aside className={styles.resultPane} aria-label="分析操作与结果">
              <div className={styles.resultHeader}>
                <h3>分析结果</h3>
                {taskAction && (
                  <button type="button" disabled={running || taskActionPending || (taskAction === "retry" && !runtime.can_execute)} onClick={() => void changeTask(taskAction)}>
                    {taskActionPending ? "正在提交请求…" : taskActionLabel}
                  </button>
                )}
              </div>
              {!settingsOpen && error && <p role="alert" className={styles.inlineError}>{error}</p>}
              <CurrentResult
                key={`${owner}:${project}:${analysis?.analysis_id ?? ""}:${result.data?.result_id ?? ""}`}
                owner={owner}
                project={project}
                analysis={analysis}
                submitted={Boolean(activeAnalysisId)}
                pending={result.isPending}
                queryError={result.error}
                result={result.data?.analysis_id === analysis?.analysis_id ? result.data : undefined}
                exportContainer={exportContainer}
                onDeleted={() => {
                  followAnalysis("");
                  void analyses.refetch();
                }}
              />
              {previousImage?.images && <AnalysisImageResult key={previousImage.analysis_id} project={project} result={previousImage} previous />}
            </aside>
          </div>
      ) : (
        <div className={styles.emptyState}>
          <h3>暂无符合当前操作的数据</h3>
          {operation.requires_companion && process.env.NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED !== "false" && (
            <p>上传同名 BIN 和 OAC3 文件，或选择项目内的兼容数据。</p>
          )}
        </div>
      )}
      <dialog
        ref={dialog}
        className={styles.parameterDialog}
        aria-labelledby="parameter-dialog-title"
        onClose={() => setSettingsOpen(false)}
        onCancel={() => setSettingsOpen(false)}
      >
        <form onSubmit={(event) => {
          event.preventDefault();
          if (!dataset) return;
          if (draftMode === "original") {
            if (taskParameterMode) setTaskParameters((previous) => ({ ...previous, [datasetVersionKey]: {} }));
            setModeOverride({ datasetId: dataset.dataset_id, version: dataset.version, mode: "original" });
            setSettingsOpen(false);
            setError("");
          } else void saveCustom();
        }}>
          <div className={styles.dialogHeader}>
            <h3 id="parameter-dialog-title">分析参数设定</h3>
            <button type="button" aria-label="关闭参数设定" onClick={() => setSettingsOpen(false)}>关闭</button>
          </div>
          <div className={styles.parameterChoices} role="group" aria-label="参数来源">
            <label>
              <input type="radio" name="parameter-source" checked={draftMode === "original"} onChange={() => setDraftMode("original")} />
              {defaultParameterLabel}
            </label>
            <label>
              <input type="radio" name="parameter-source" checked={draftMode === "custom"} onChange={() => setDraftMode("custom")} />
              自定义参数
            </label>
            {compactIaeSettings && draftMode === "custom" && (
              <button
                type="button"
                className={styles.advancedParameters}
                aria-expanded={showAdvanced}
                onClick={() => setShowAdvanced(!showAdvanced)}
              >
                {showAdvanced ? "收起高级参数" : "高级参数"}
              </button>
            )}
          </div>
          <div className={styles.parameterBody}>
            {draftMode === "original" ? (
              <>
                <dl className={styles.originalParameters}>
                  {operation.parameters.map((field) => {
                    const fromFile = field.source_field ? originalParameter(dataset, field.source_field) : undefined;
                    const sourceDefault = compactIaeSettings && iaeOriginalDefaults.has(field.name) ? fromFile : undefined;
                    const value = taskParameterMode ? defaults[field.name] ?? sourceDefault : fromFile ?? defaults[field.name];
                    if (value === undefined && (taskParameterMode || !field.source_field)) return null;
                    return (
                      <div key={field.name}>
                        <dt>{field.label}{field.unit !== "选项" && `（${field.unit}）`}</dt>
                        <dd>
                          {value === undefined ? "文件未提供" : field.choice_labels?.[String(value)] ?? formatParameter(value)}
                          {sourceDefault !== undefined && defaults[field.name] === undefined && <span className={styles.muted}> · 原件</span>}
                        </dd>
                      </div>
                    );
                  })}
                </dl>
              </>
            ) : (
              <div className={styles.parameterGroups}>
                {fieldGroups.map((group) => (
                  <fieldset key={group} className={styles.parameterFields}>
                    {group && <legend>{group}</legend>}
                    {group === "波形处理" && <p className={styles.muted}>修改任一波形设置时，同组空项采用标注的预设值。</p>}
                    {editableFields.filter((field) => (field.group ?? "") === group).map((field) => (
                      <label key={field.name}>
                        {field.label}{taskParameterMode && field.unit !== "选项" && `（${field.unit}）`}
                        {field.kind === "choice" ? (
                          <select aria-label={field.label} required={isPoleOperation || field.required} value={values[field.name] ?? ""} onChange={(event) => setValues({ ...values, [field.name]: event.target.value })}>
                            <option value="">{choicePlaceholder(field)}</option>
                            {field.choices.map((choice) => <option key={choice} value={choice}>{field.choice_labels?.[choice] ?? choice}</option>)}
                          </select>
                        ) : (
                          <input
                            aria-label={field.label}
                            required={isPoleOperation || field.required}
                            type={field.kind === "text" ? "text" : "number"}
                            step={field.kind === "integer" ? 1 : "any"}
                            min={field.minimum ?? undefined}
                            max={field.maximum ?? undefined}
                            value={values[field.name] ?? ""}
                            placeholder={field.preset != null ? `预设 ${field.preset}` : formatParameter(
                              (field.source_field ? originalParameter(dataset, field.source_field) : undefined)
                              ?? defaults[field.name] ?? (field.source_field ? "沿用原件设置" : ""),
                            )}
                            onChange={(event) => setValues({ ...values, [field.name]: event.target.value })}
                          />
                        )}
                      </label>
                    ))}
                  </fieldset>
                ))}
                {runtime.parameter_blockers?.map((message) => <p role="alert" key={message}>{message}</p>)}
              </div>
            )}
          </div>
          {settingsOpen && error && <p role="alert" className={styles.inlineError}>{error}</p>}
          <div className={styles.dialogActions}>
            <button type="button" onClick={() => setSettingsOpen(false)}>取消</button>
            <button type="submit" disabled={saving}>{saving ? "正在检查…" : draftMode === "custom" ? customParameterLabel : defaultParameterLabel}</button>
          </div>
        </form>
      </dialog>
    </>
  );
}

const analysisProgressLabels: Partial<Record<string, string>> = {
  queued: "分析排队中",
  running: "正在分析数据…",
  cancel_requested: "正在停止分析…",
};

const analysisActions = new Map<string, TaskAction>([
  ["queued", "cancel"],
  ["running", "cancel"],
  ["failed", "retry"],
  ["cancelled", "retry"],
  ["needs_attention", "retry"],
]);

function CurrentResult({
  owner,
  project,
  analysis,
  submitted,
  pending,
  queryError,
  result,
  exportContainer,
  onDeleted,
}: {
  owner: string;
  project: string;
  analysis: Analysis | undefined;
  submitted: boolean;
  pending: boolean;
  queryError: Error | null;
  result: Awaited<ReturnType<typeof getAnalysisResult>> | undefined;
  exportContainer: HTMLDivElement | null;
  onDeleted: () => void;
}) {
  const client = useQueryClient();
  const signal = useNdtScope(owner, `${project}:publish:${analysis?.analysis_id ?? ""}:${result?.result_id ?? ""}`);
  const [targetProject, setTargetProject] = useState(project);
  const [title, setTitle] = useState("");
  const [publishing, setPublishing] = useState(false);
  const [publishError, setPublishError] = useState("");
  const [notice, setNotice] = useState("");
  const publishKey = useRef<{ signature: string; key: string } | null>(null);
  const iaeFigure = analysis?.recipe_id === "iae.impact-echo-contour" && Boolean(result?.images?.original);
  const canPublish = Boolean(analysis?.state === "succeeded"
    && result?.result_id && (result.images ? iaeFigure : result.vendor_result));
  const projects = useQuery({
    queryKey: ["ndt", owner, "projects"],
    queryFn: ({ signal }) => listNdtProjects(signal),
    enabled: canPublish,
    gcTime: 0,
    retry: false,
  });
  if (!analysis) return <p className={styles.resultPlaceholder}>{submitted ? "正在读取分析任务状态…" : "暂无分析结果"}</p>;
  const progressLabel = analysisProgressLabels[analysis.state];
  if (progressLabel) return <p role="status" className={styles.resultPlaceholder}>{progressLabel} · 任务 <code>{analysis.analysis_id}</code></p>;
  if (pending) return <p role="status" className={styles.resultPlaceholder}>正在读取分析结果…</p>;
  if (queryError) return <><p role="alert">结果读取失败：{String(queryError)}</p><DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} /></>;
  if (result?.error_code) return <><p role="alert">{analysisErrorMessage(result.error_code)}</p><DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} /></>;
  const interpretation = analysis.state === "succeeded" && result?.state === "succeeded" && result.result_id && (
    <Link className={styles.actionLink} href={`/workspace/ndt?${new URLSearchParams({ project, mode: "analysis", inspect_analysis: analysis.analysis_id })}`}>
      智能体解读
    </Link>
  );
  const isPoleResult = analysis.recipe_id === TELEGRAPHPOLE_RECIPE_ID;
  function exportResult() {
    if (!result) return;
    const content = JSON.stringify({
      analysis_id: result.analysis_id,
      result_id: result.result_id,
      vendor_result: result.vendor_result,
      record_results: result.record_results ?? [],
      warnings: result.warnings,
      provenance: result.provenance,
    }, null, 2);
    const url = URL.createObjectURL(new Blob([content], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `analysis-${result.analysis_id}.json`;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  }
  async function publishResult() {
    if (!analysis || !canPublish || !targetProject || publishing) return;
    const current = signal();
    if (current.aborted) return;
    const selected = projects.data?.find((item) => item.project_id === targetProject);
    const publicationScope = iaeFigure ? "报告可导入图件信息及可核验的数据。" : "发布后可被检测报告导入。";
    if (!window.confirm(`确认将当前分析结果发布到项目“${selected?.name ?? targetProject}”吗？${publicationScope}`)) return;
    const signature = JSON.stringify([targetProject, project, analysis.analysis_id, title.trim()]);
    if (publishKey.current?.signature !== signature) publishKey.current = { signature, key: createId() };
    setPublishing(true);
    setPublishError("");
    setNotice("");
    try {
      await publishAnalysisResult(targetProject, project, analysis.analysis_id, title, publishKey.current.key, current);
      if (current.aborted) return;
      publishKey.current = null;
      setNotice("结果已发布，可在目标项目的成果中心“检测结果”中查询。");
      await client.invalidateQueries({ queryKey: [...ndtKey(owner, targetProject), "published-results"] });
    } catch (caught) {
      if (!current.aborted) setPublishError(`结果发布失败：${String(caught)}`);
    } finally {
      if (!current.aborted) setPublishing(false);
    }
  }
  const publication = canPublish && (
    <div className={styles.resultPublish}>
      <h4>确认并推送结果</h4>
      <label>
        目标项目
        <select value={targetProject} disabled={publishing || projects.isPending} onChange={(event) => setTargetProject(event.target.value)}>
          {projects.data?.map((item) => <option key={item.project_id} value={item.project_id}>{item.name}</option>)}
        </select>
      </label>
      <label>
        结果名称
        <input value={title} disabled={publishing} maxLength={255} placeholder={iaeFigure
          ? "冲击回波频谱等值线图"
          : isPoleResult ? `${formatVendorValue(result?.vendor_result?.lineName ?? "SDK")} 检测结果` : "检测结果"}
          onChange={(event) => setTitle(event.target.value)} />
      </label>
      <button type="button" disabled={publishing || !targetProject} onClick={() => void publishResult()}>{publishing ? "正在推送…" : "确认并推送至项目"}</button>
      {projects.error && <p role="alert">项目读取失败：{String(projects.error)}</p>}
      {publishError && <p role="alert">{publishError}</p>}
      {notice && <p role="status">{notice}</p>}
    </div>
  );
  if (result?.images) return (
    <div className={styles.currentResult}>
      {interpretation}
      <AnalysisImageResult project={project} result={result} exportContainer={exportContainer} />
      {publication}
      <DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} />
    </div>
  );
  if (!result?.vendor_result) return <><p className={styles.resultPlaceholder}>本次分析未返回可展示的结果。</p><DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} /></>;

  return (
    <div className={styles.currentResult}>
      <div className={styles.resultTools}>
        <span>任务 <code>{analysis.analysis_id}</code></span>
        {typeof result.elapsed_seconds === "number" && <span>{result.elapsed_seconds} 秒</span>}
        {interpretation}
      </div>
      {result.result_id && <AnalysisExportMenu container={exportContainer}>
        <button type="button" onClick={exportResult}>导出结果 JSON</button>
        {result.vendor_json && <a href={analysisResultUrl(project, analysis.analysis_id)} download>下载厂商原始 JSON</a>}
      </AnalysisExportMenu>}
      {isPoleResult && <TelegraphPoleResultSummary fields={result.vendor_result} />}
      {result.warnings.map((warning, index) => <p key={index} className={styles.inlineWarning}>{warning}</p>)}
      <RecordResultsTable records={result.record_results} total={isPoleResult ? Number(result.vendor_result.roundCount ?? 0) : 0} />
      <details className={styles.rawFields}>
        <summary>查看全部厂商字段</summary>
        <dl>
          {Object.entries(result.vendor_result).map(([key, value]) => (
            <div key={key}><dt>{key}</dt><dd>{formatVendorValue(value)}</dd></div>
          ))}
        </dl>
      </details>
      {publication}
      <div className={styles.resultActions}>
        <DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} />
      </div>
    </div>
  );
}

function TelegraphPoleResultSummary({ fields }: { fields: Record<string, unknown> }) {
  return (
    <>
      <div className={styles.resultIdentity}>
        <strong>{formatVendorValue(fields.lineName ?? "电杆检测")}</strong>
        <span>{formatVendorValue(fields.poleNumber ?? "")}</span>
        <span>{formatVendorValue(fields.detectedDate ?? "")}</span>
      </div>
      <div className={styles.resultMetrics}>
        {["Fcu", "fB", "fL", "finclination"].filter((key) => fields[key] !== undefined).map((key) => (
          <div key={key}>
            <span>{key}</span>
            <strong>{formatVendorValue(fields[key])}</strong>
          </div>
        ))}
      </div>
      <p className={styles.resultScope}>总体结果 · {formatVendorValue(fields.roundCount ?? "—")} 条记录</p>
    </>
  );
}

function DeleteAnalysisButton({ owner, project, analysis, onDeleted }: { owner: string; project: string; analysis: Analysis; onDeleted: () => void }) {
  return <ScopedDeleteAnalysisButton key={`${owner}:${project}:${analysis.analysis_id}:${analysis.revision}`} owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} />;
}

function ScopedDeleteAnalysisButton({ owner, project, analysis, onDeleted }: { owner: string; project: string; analysis: Analysis; onDeleted: () => void }) {
  const client = useQueryClient();
  const signal = useNdtScope(owner, `${project}:delete-analysis:${analysis.analysis_id}:${analysis.revision}`);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function remove() {
    if (busy || !window.confirm("确认删除这条分析结果吗？已推送到成果中心的结果快照不会被删除。")) return;
    const current = signal();
    if (current.aborted) return;
    setBusy(true);
    setError("");
    try {
      await deleteAnalysis(project, analysis, current);
      if (current.aborted) return;
      await client.invalidateQueries({ queryKey: [...ndtKey(owner, project), "analyses"] });
      if (current.aborted) return;
      onDeleted();
    } catch (caught) {
      if (!current.aborted) setError(`删除失败：${String(caught)}`);
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <>
      <button type="button" disabled={busy} onClick={() => void remove()}>{busy ? "正在删除…" : "删除分析结果"}</button>
      {error && <p role="alert">{error}</p>}
    </>
  );
}

function AnalysisHistory({ owner, project, catalog }: {
  owner: string;
  project: string;
  catalog: SoftwarePackage[];
}) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const [softwareFilter, setSoftwareFilter] = useState("");
  const [filenameFilter, setFilenameFilter] = useState("");
  const [expandedAnalysis, setExpandedAnalysis] = useState("");
  const items = useQuery({
    queryKey: [...ndtKey(owner, project), "analyses", offset],
    queryFn: ({ signal }) => listAnalyses(project, offset, signal),
    enabled: open,
    gcTime: 0,
    retry: false,
  });
  const [query, setQuery] = useState("");
  const [analysisId, setAnalysisId] = useState("");
  const lookup = useQuery({
    queryKey: [...ndtKey(owner, project), "analysis-status", analysisId],
    queryFn: ({ signal }) => getAnalysisStatus(project, analysisId, signal),
    enabled: open && Boolean(analysisId),
    gcTime: 0,
    retry: false,
    refetchInterval: (result) => analysisListPollInterval(analysisId, result.state.data ? [result.state.data] : undefined),
  });
  const filename = filenameFilter.trim().toLowerCase();
  const visible = items.data?.filter((item) => item.analysis_id !== analysisId
    && (!softwareFilter || item.software_id === softwareFilter || (!item.software_id && catalog.some((software) => (
      software.software_id === softwareFilter && software.operations.some((operation) => operation.recipe_id === item.recipe_id)
    ))))
    && (!filename || `${item.filename ?? item.dataset_id} ${item.analysis_id}`.toLowerCase().includes(filename)));
  return (
    <details id="analysis-tasks" className={styles.history} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>分析任务与历史结果</summary>
      {open && (
        <div>
          <form onSubmit={(event) => {
            event.preventDefault();
            setAnalysisId(query.trim());
          }}>
            <label>任务 ID <input value={query} maxLength={64} onChange={(event) => setQuery(event.target.value)} /></label>
            <button type="submit">查找</button>
          </form>
          {lookup.error && <p role="alert">任务读取失败：{String(lookup.error)}</p>}
          {lookup.data && (
            <div key={lookup.data.analysis_id}>
              <p>{lookup.data.filename ?? lookup.data.dataset_id} · <code>{lookup.data.analysis_id}</code></p>
              {lookup.data.attempt && ["succeeded", "failed", "cancelled", "needs_attention"].includes(lookup.data.state)
                ? <AnalysisResultPanel owner={owner} project={project} analysis={lookup.data.analysis_id} recipe={lookup.data.recipe_id} />
                : <p role="status">{analysisProgressLabels[lookup.data.state] ?? "暂无执行结果"}</p>}
            </div>
          )}
          {items.isPending && <p role="status">正在读取历史结果…</p>}
          {items.error && <p role="alert">历史结果读取失败：{String(items.error)}</p>}
          {!!items.data?.length && (
            <div className={styles.historyFilters}>
              <input type="search" aria-label="筛选本页文件或任务" placeholder="筛选本页文件或任务" value={filenameFilter} onChange={(event) => setFilenameFilter(event.target.value)} />
              {catalog.length > 1 && <select aria-label="按分析软件筛选本页" value={softwareFilter} onChange={(event) => setSoftwareFilter(event.target.value)}>
                <option value="">全部分析软件</option>
                {catalog.map((item) => <option value={item.software_id} key={item.software_id}>{item.name}</option>)}
              </select>}
            </div>
          )}
          {visible?.map((item) => {
            const software = catalog.find((entry) => item.software_id ? entry.software_id === item.software_id
              : entry.operations.some((operation) => operation.recipe_id === item.recipe_id));
            const operation = software?.operations.find((entry) => item.operation_id ? entry.id === item.operation_id : entry.recipe_id === item.recipe_id);
            return (
            <details key={item.analysis_id} className={styles.historyItem}
              open={expandedAnalysis === item.analysis_id}
              onToggle={(event) => {
                const isOpen = event.currentTarget.open;
                setExpandedAnalysis((previous) => isOpen ? item.analysis_id : previous === item.analysis_id ? "" : previous);
              }}>
              <summary>
                <span>
                  <strong>{item.filename ?? item.dataset_id} · v{item.dataset_version}</strong>
                  <small>{[software?.name ?? item.software_id, operation?.name ?? item.operation_id].filter(Boolean).join(" · ")} <code>{item.analysis_id}</code></small>
                </span>
                <span>{item.created_at ? new Date(item.created_at).toLocaleString() : ""}</span>
              </summary>
              {expandedAnalysis === item.analysis_id && (item.attempt && ["succeeded", "failed", "cancelled", "needs_attention"].includes(item.state) ? (
                <>
                  <AnalysisResultPanel owner={owner} project={project} analysis={item.analysis_id} recipe={item.recipe_id} />
                  <DeleteAnalysisButton owner={owner} project={project} analysis={item} onDeleted={() => void items.refetch()} />
                </>
              ) : <p>{analysisProgressLabels[item.state] ?? "暂无执行结果"}</p>)}
            </details>
            );
          })}
          {visible?.length === 0 && <p>{filename || softwareFilter ? "本页没有匹配的分析任务。" : "本页暂无历史分析任务。"}</p>}
          <div className={styles.historyPaging}>
            <button type="button" disabled={offset === 0 || items.isFetching} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button>
            <button type="button" disabled={items.data?.length !== 50 || items.isFetching} onClick={() => setOffset(offset + 50)}>下一页</button>
          </div>
        </div>
      )}
    </details>
  );
}
