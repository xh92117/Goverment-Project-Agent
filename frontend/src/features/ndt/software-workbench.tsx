"use client";

import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { createId } from "@/shared/lib/ids";

import { AnalysisResultPanel, RecordResultsTable, analysisErrorMessage } from "./analysis-result";
import { listNdtProjects } from "./api";
import { listDatasets, validateDataset, type Dataset } from "./datasets-api";
import { useNdtScope } from "./hooks";
import { RawWaveform } from "./raw-waveform";
import {
  listSoftware,
  preflightSoftware,
  softwareAnalysisRequest,
  submitSoftwareAnalysis,
  type SoftwareOperation,
  type SoftwarePackage,
} from "./software-api";
import { SoftwarePairImport } from "./software-pair-import";
import {
  analysisListPollInterval,
  deleteAnalysis,
  getAnalysisResult,
  listAnalyses,
  ndtKey,
  publishAnalysisResult,
  type Analysis,
} from "./workbench-api";

import styles from "./software-workbench.module.css";

type ParameterMode = "original" | "custom";

export function SoftwareWorkbench({ owner, project }: { owner: string; project: string }) {
  const [softwareId, setSoftwareId] = useState("");
  const [operationId, setOperationId] = useState("");
  const catalog = useQuery({
    queryKey: [...ndtKey(owner, project), "software"],
    queryFn: ({ signal }) => listSoftware(project, signal),
    gcTime: 0,
    retry: false,
  });
  const software = catalog.data?.find((item) => item.software_id === softwareId) ?? catalog.data?.[0];
  const operation = software?.operations.find((item) => item.id === operationId) ?? software?.operations[0];

  return (
    <section className={styles.studio} aria-label="数据分析软件">
      <header className={styles.studioHeader}>
        <div>
          <h2>数据分析</h2>
          <p>上传原始数据，查看波形并运行分析。</p>
        </div>
        {software && (
          <div className={styles.softwarePicker}>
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
                  <option key={item.software_id} value={item.software_id}>{item.name}</option>
                ))}
              </select>
            </label>
            {software.operations.length > 1 && (
              <label>
                分析操作
                <select value={operation?.id} onChange={(event) => setOperationId(event.target.value)}>
                  {software.operations.map((item) => (
                    <option key={item.id} value={item.id}>{item.name}</option>
                  ))}
                </select>
              </label>
            )}
          </div>
        )}
      </header>
      {catalog.isPending && <p role="status">正在读取分析软件…</p>}
      {catalog.error && <p role="alert">软件目录读取失败：{String(catalog.error)}</p>}
      {catalog.data?.length === 0 && <p>尚未登记分析软件。</p>}
      {software && operation && (
        <OperationStudio
          key={`${owner}:${project}:${software.software_id}:${software.package_sha256}:${operation.id}`}
          owner={owner}
          project={project}
          software={software}
          operation={operation}
        />
      )}
    </section>
  );
}

function OperationStudio({
  owner,
  project,
  software,
  operation,
}: {
  owner: string;
  project: string;
  software: SoftwarePackage;
  operation: SoftwareOperation;
}) {
  const client = useQueryClient();
  const signal = useNdtScope(owner, `${project}:software:${software.software_id}:${operation.id}`);
  const submissions = useRef(new Map<string, { key: string; analysisId?: string }>());
  const parameterSaves = useRef(new Map<string, string>());
  const dialog = useRef<HTMLDialogElement>(null);
  const [selectedId, setSelectedId] = useState("");
  const [imported, setImported] = useState<Dataset | null>(null);
  const [modeOverride, setModeOverride] = useState<{
    datasetId: string;
    version: number;
    mode: ParameterMode;
  } | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [draftMode, setDraftMode] = useState<ParameterMode>("original");
  const [values, setValues] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [activeSubmission, setActiveSubmission] = useState<{
    analysisId: string;
    datasetId: string;
    datasetVersion: number;
  } | null>(null);

  const items = useInfiniteQuery({
    queryKey: [...ndtKey(owner, project), "datasets", "software-pages"],
    queryFn: ({ signal, pageParam }) => listDatasets(project, pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: (lastPage, pages) => lastPage.length === 50 ? pages.length * 50 : undefined,
    gcTime: 0,
    retry: false,
  });
  const compatible = (item: Dataset) => operation.input_formats.includes(item.source_format);
  const datasets = [...new Map((items.data?.pages.flat() ?? []).filter(compatible).map((item) => [item.dataset_id, item])).values()];
  if (imported && !datasets.some((item) => item.dataset_id === imported.dataset_id)) datasets.unshift(imported);
  const dataset = imported?.dataset_id === selectedId
    ? imported
    : datasets.find((item) => item.dataset_id === selectedId) ?? datasets[0];
  const activeAnalysisId = activeSubmission?.datasetId === dataset?.dataset_id && activeSubmission?.datasetVersion === dataset?.version
    ? activeSubmission?.analysisId ?? ""
    : "";
  const runMode: ParameterMode = modeOverride?.datasetId === dataset?.dataset_id && modeOverride?.version === dataset?.version
    ? modeOverride?.mode ?? "original"
    : dataset && Object.keys(dataset.parameters).length > 0 ? "custom" : "original";

  const analyses = useQuery({
    queryKey: [...ndtKey(owner, project), "analyses", 0],
    queryFn: ({ signal }) => listAnalyses(project, 0, signal),
    gcTime: 0,
    retry: false,
    refetchInterval: (query) => analysisListPollInterval(activeAnalysisId, query.state.data),
  });
  const analysis = activeAnalysisId
    ? analyses.data?.find((item) => item.analysis_id === activeAnalysisId && item.dataset_id === dataset?.dataset_id && item.dataset_version === dataset.version)
    : analyses.data?.find((item) => item.dataset_id === dataset?.dataset_id && item.dataset_version === dataset.version);
  const terminal = Boolean(analysis && ["succeeded", "failed", "cancelled", "needs_attention"].includes(analysis.state));
  const result = useQuery({
    queryKey: [...ndtKey(owner, project), "analysis-result", analysis?.analysis_id ?? ""],
    queryFn: ({ signal }) => getAnalysisResult(project, analysis!.analysis_id, signal),
    enabled: terminal,
    gcTime: 0,
    retry: false,
  });

  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (settingsOpen && !element.open) element.showModal();
    if (!settingsOpen && element.open) element.close();
  }, [settingsOpen]);

  function openSettings() {
    if (!dataset) return;
    setDraftMode(runMode);
    setValues(Object.fromEntries(operation.parameters.map((field) => {
      const saved = dataset.parameters[field.name]?.value;
      const original = field.source_field ? dataset.software_metadata?.pole_values[field.source_field] : undefined;
      return [field.name, String(saved ?? (field.name === "pole_mode" ? "0" : original ?? ""))];
    })));
    setError("");
    setSettingsOpen(true);
  }

  function customParameters(): Dataset["parameters"] {
    return Object.fromEntries(operation.parameters.map((field) => [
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
      if (JSON.stringify(dataset.parameters) === JSON.stringify(parameters)) {
        setModeOverride({ datasetId: dataset.dataset_id, version: dataset.version, mode: "custom" });
        setSettingsOpen(false);
        return;
      }
      const fingerprint = JSON.stringify([dataset.dataset_id, dataset.version, parameters]);
      const key = parameterSaves.current.get(fingerprint) ?? createId();
      parameterSaves.current.set(fingerprint, key);
      const updated = await validateDataset(project, { ...dataset, parameters }, dataset.waveform_format, key, current);
      if (current.aborted) return;
      setImported(updated);
      setSelectedId(updated.dataset_id);
      setModeOverride({ datasetId: updated.dataset_id, version: updated.version, mode: "custom" });
      setActiveSubmission(null);
      setSettingsOpen(false);
      await client.invalidateQueries({ queryKey: [...ndtKey(owner, project), "datasets"] });
    } catch (caught) {
      if (!current.aborted) setError(`参数保存失败：${String(caught)}`);
    } finally {
      if (!current.aborted) setSaving(false);
    }
  }

  async function runAnalysis() {
    if (!dataset || running) return;
    const current = signal();
    if (current.aborted) return;
    const submittedDataset = { datasetId: dataset.dataset_id, datasetVersion: dataset.version };
    const parameters = runMode === "custom" ? dataset.parameters : {};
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
      if (terminal && submissions.current.get(fingerprint)?.analysisId === analysis?.analysis_id) submissions.current.delete(fingerprint);
      const submission = submissions.current.get(fingerprint) ?? { key: createId() };
      submissions.current.set(fingerprint, submission);
      if (!submission.analysisId) {
        const job = await submitSoftwareAnalysis(project, request, submission.key, current);
        if (current.aborted) return;
        submission.analysisId = job.analysis_id;
      }
      if (current.aborted) return;
      setActiveSubmission({ ...submittedDataset, analysisId: submission.analysisId });
      await analyses.refetch();
    } catch (caught) {
      if (!current.aborted) setError(`分析未开始：${String(caught)}`);
    } finally {
      if (!current.aborted) setRunning(false);
    }
  }

  return (
    <>
      {software.runtime.blockers.length > 0 && <p role="alert">{software.runtime.blockers.join(" ")}</p>}
      {operation.input_formats.includes("telegraphpole-oac3-bin-v1") && (
        <SoftwarePairImport
          owner={owner}
          project={project}
          onImported={(item) => {
            setImported(item);
            setSelectedId(item.dataset_id);
            setModeOverride(null);
            setActiveSubmission(null);
            setError("");
          }}
        />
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
      {dataset ? (
        <>
          <div className={styles.datasetBar}>
            <label>
              当前数据
              <select
                value={dataset.dataset_id}
                onChange={(event) => {
                  setSelectedId(event.target.value);
                  setActiveSubmission(null);
                  setError("");
                }}
              >
                {datasets.map((item) => (
                  <option key={item.dataset_id} value={item.dataset_id}>{item.filename} · v{item.version}</option>
                ))}
              </select>
            </label>
            <span>{dataset.software_metadata?.records ?? "—"} 条记录 · {dataset.software_metadata?.channels ?? "—"} 通道</span>
          </div>
          <div className={styles.analysisWorkspace}>
            <div className={styles.wavePane}>
              <RawWaveform
                key={`${dataset.dataset_id}:${dataset.version}`}
                owner={owner}
                project={project}
                dataset={dataset}
              />
            </div>
            <aside className={styles.resultPane} aria-label="分析操作与结果">
              <div className={styles.resultHeader}>
                <div>
                  <h3>分析结果</h3>
                  <span>{runMode === "custom" ? "已保存自定义参数" : "SDK 读取原文件参数"}</span>
                </div>
                <button type="button" onClick={openSettings}>分析参数设定</button>
              </div>
              <button
                type="button"
                className={styles.runButton}
                disabled={running || !software.runtime.can_execute}
                onClick={() => void runAnalysis()}
              >
                {running ? "正在启动分析…" : "分析数据"}
              </button>
              {error && <p role="alert" className={styles.inlineError}>{error}</p>}
              <CurrentResult
                key={`${owner}:${project}:${analysis?.analysis_id ?? ""}:${result.data?.result_id ?? ""}`}
                owner={owner}
                project={project}
                analysis={analysis}
                submitted={Boolean(activeAnalysisId)}
                pending={result.isPending}
                queryError={result.error}
                result={result.data}
                onDeleted={() => {
                  setActiveSubmission(null);
                  void analyses.refetch();
                }}
              />
            </aside>
          </div>
          <AnalysisHistory owner={owner} project={project} currentId={analysis?.analysis_id ?? ""} />
        </>
      ) : !items.isPending && (
        <div className={styles.emptyState}>
          <h3>上传数据后查看波形</h3>
          <p>选择同名的 BIN 与 OAC3 文件，上传完成后自动显示双通道原始波形。</p>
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
              使用原文件参数
            </label>
            <label>
              <input type="radio" name="parameter-source" checked={draftMode === "custom"} onChange={() => setDraftMode("custom")} />
              自定义参数
            </label>
          </div>
          {draftMode === "original" ? (
            <dl className={styles.originalParameters}>
              {operation.parameters.filter((field) => field.source_field).map((field) => (
                <div key={field.name}>
                  <dt>{field.label}</dt>
                  <dd>{dataset?.software_metadata?.pole_values[field.source_field!] ?? "文件未提供"}</dd>
                </div>
              ))}
            </dl>
          ) : (
            <div className={styles.parameterFields}>
              {operation.parameters.map((field) => (
                <label key={field.name}>
                  {field.label}
                  {field.kind === "choice" ? (
                    <select required value={values[field.name] ?? ""} onChange={(event) => setValues({ ...values, [field.name]: event.target.value })}>
                      <option value="">请选择</option>
                      {field.choices.map((choice) => <option key={choice} value={choice}>{field.choice_labels?.[choice] ?? choice}</option>)}
                    </select>
                  ) : (
                    <input
                      required
                      type={field.kind === "text" ? "text" : "number"}
                      step={field.kind === "integer" ? 1 : "any"}
                      min={field.minimum ?? undefined}
                      max={field.maximum ?? undefined}
                      value={values[field.name] ?? ""}
                      onChange={(event) => setValues({ ...values, [field.name]: event.target.value })}
                    />
                  )}
                </label>
              ))}
              {software.runtime.parameter_blockers?.map((message) => <p role="alert" key={message}>{message}</p>)}
            </div>
          )}
          {settingsOpen && error && <p role="alert">{error}</p>}
          <div className={styles.dialogActions}>
            <button type="button" onClick={() => setSettingsOpen(false)}>取消</button>
            <button type="submit" disabled={saving}>{saving ? "正在保存…" : draftMode === "custom" ? "保存自定义参数" : "使用原文件参数"}</button>
          </div>
        </form>
      </dialog>
    </>
  );
}

function CurrentResult({
  owner,
  project,
  analysis,
  submitted,
  pending,
  queryError,
  result,
  onDeleted,
}: {
  owner: string;
  project: string;
  analysis: Analysis | undefined;
  submitted: boolean;
  pending: boolean;
  queryError: Error | null;
  result: Awaited<ReturnType<typeof getAnalysisResult>> | undefined;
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
  const projects = useQuery({
    queryKey: ["ndt", owner, "projects"],
    queryFn: ({ signal }) => listNdtProjects(signal),
    enabled: Boolean(result?.result_id),
    gcTime: 0,
    retry: false,
  });
  if (!analysis) return <p className={styles.resultPlaceholder}>{submitted ? "正在分析数据…" : "选择参数后点击“分析数据”，结果将在这里显示。"}</p>;
  if (["queued", "running", "cancel_requested"].includes(analysis.state)) return <p role="status" className={styles.resultPlaceholder}>正在分析数据…</p>;
  if (pending) return <p role="status" className={styles.resultPlaceholder}>正在读取分析结果…</p>;
  if (queryError) return <><p role="alert">结果读取失败：{String(queryError)}</p><DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} /></>;
  if (result?.error_code) return <><p role="alert">{analysisErrorMessage(result.error_code)}</p><DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} /></>;
  if (!result?.vendor_result) return <><p className={styles.resultPlaceholder}>本次分析未返回可展示的结果。</p><DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} /></>;

  const metrics = ["Fcu", "fB", "fL", "finclination"] as const;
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
    if (!analysis || !result?.result_id || !targetProject || publishing) return;
    const current = signal();
    if (current.aborted) return;
    const selected = projects.data?.find((item) => item.project_id === targetProject);
    if (!window.confirm(`确认将当前分析结果发布到项目“${selected?.name ?? targetProject}”吗？发布后可被检测报告导入。`)) return;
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
  return (
    <div className={styles.currentResult}>
      <div className={styles.resultIdentity}>
        <strong>{String(result.vendor_result.lineName ?? "电杆检测")}</strong>
        <span>{String(result.vendor_result.poleNumber ?? "")}</span>
        <span>{String(result.vendor_result.detectedDate ?? "")}</span>
      </div>
      <div className={styles.resultMetrics}>
        {metrics.filter((key) => result.vendor_result?.[key] !== undefined).map((key) => (
          <div key={key}>
            <span>{key}</span>
            <strong>{String(result.vendor_result![key])}</strong>
          </div>
        ))}
      </div>
      <p className={styles.resultScope}>
        SDK 返回 {String(result.vendor_result.roundCount ?? "—")} 条记录的总体结果。
      </p>
      <RecordResultsTable records={result.record_results} total={Number(result.vendor_result.roundCount ?? 0)} />
      <details className={styles.rawFields}>
        <summary>查看全部厂商字段</summary>
        <dl>
          {Object.entries(result.vendor_result).map(([key, value]) => (
            <div key={key}><dt>{key}</dt><dd>{String(value)}</dd></div>
          ))}
        </dl>
      </details>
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
          <input value={title} disabled={publishing} maxLength={255} placeholder={`${String(result.vendor_result.lineName ?? "SDK")} 检测结果`} onChange={(event) => setTitle(event.target.value)} />
        </label>
        <button type="button" disabled={publishing || !targetProject} onClick={() => void publishResult()}>{publishing ? "正在推送…" : "确认并推送至项目"}</button>
        {projects.error && <p role="alert">项目读取失败：{String(projects.error)}</p>}
        {publishError && <p role="alert">{publishError}</p>}
        {notice && <p role="status">{notice}</p>}
      </div>
      <div className={styles.resultActions}>
        <button type="button" className={styles.exportButton} onClick={exportResult}>导出结果 JSON</button>
        <DeleteAnalysisButton owner={owner} project={project} analysis={analysis} onDeleted={onDeleted} />
      </div>
    </div>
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

function AnalysisHistory({ owner, project, currentId }: { owner: string; project: string; currentId: string }) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const items = useQuery({
    queryKey: [...ndtKey(owner, project), "analyses", offset],
    queryFn: ({ signal }) => listAnalyses(project, offset, signal),
    enabled: open,
    gcTime: 0,
    retry: false,
  });
  return (
    <details id="analysis-tasks" className={styles.history} onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>历史运行结果</summary>
      {open && (
        <div>
          {items.isPending && <p role="status">正在读取历史结果…</p>}
          {items.error && <p role="alert">历史结果读取失败：{String(items.error)}</p>}
          {items.data?.filter((item) => item.analysis_id !== currentId).map((item) => (
            <details key={item.analysis_id} className={styles.historyItem}>
              <summary>
                <span>{item.filename ?? item.dataset_id} · v{item.dataset_version}</span>
                <span>{item.created_at ? new Date(item.created_at).toLocaleString() : ""}</span>
              </summary>
              {item.attempt && ["succeeded", "failed", "cancelled", "needs_attention"].includes(item.state) ? (
                <>
                  <AnalysisResultPanel owner={owner} project={project} analysis={item.analysis_id} />
                  <DeleteAnalysisButton owner={owner} project={project} analysis={item} onDeleted={() => void items.refetch()} />
                </>
              ) : <p>{item.state === "running" ? "分析中" : "暂无执行结果"}</p>}
            </details>
          ))}
          {items.data?.length === 0 && <p>暂无历史结果。</p>}
          <div className={styles.historyPaging}>
            <button type="button" disabled={offset === 0 || items.isFetching} onClick={() => setOffset(Math.max(0, offset - 50))}>上一页</button>
            <button type="button" disabled={items.data?.length !== 50 || items.isFetching} onClick={() => setOffset(offset + 50)}>下一页</button>
          </div>
        </div>
      )}
    </details>
  );
}
