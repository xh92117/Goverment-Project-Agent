"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";

import { apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import {
  draftVersionNeedsReadback,
  matchesDeliverableVersion,
  type NdtDeliverable,
  type NdtDeliverableKind,
  type NdtDeliverableVersion,
} from "./api";
import { ArtifactPanel } from "./artifact-panel";
import { DocumentBody } from "./document-body";
import { useNdtQuery, useNdtScope } from "./hooks";
import { ReportGenerationStatus, useReportGeneration } from "./report-generation";
import { ResourceActions } from "./resource-actions";
import {
  createCandidate,
  deliverablePath,
  exportDraft,
  ndtKey,
  projectPath,
  type PublishedAnalysisResult,
  type DeliverableTemplate,
} from "./workbench-api";

import shell from "./agentic.module.css";
import center from "./deliverables.module.css";
import flow from "./report-generation.module.css";
import styles from "./workbench.module.css";

export function Deliverables({
  owner,
  project,
  kind,
  filterKind = false,
  openDraftId,
  onCloseDraft,
  onOpenDraft,
  canLeave,
  selectedResultIds,
}: {
  owner: string;
  project: string;
  kind: NdtDeliverableKind;
  filterKind?: boolean;
  openDraftId?: string;
  onCloseDraft?: () => void;
  onOpenDraft?: (id: string, edit: boolean) => void;
  canLeave?: RefObject<(() => boolean) | null>;
  selectedResultIds?: string[];
}) {
  const prefix = [...ndtKey(owner, project), "deliverables"];
  const items = useNdtQuery<NdtDeliverable[]>(
    prefix,
    `${projectPath(project)}/deliverables`,
  );
  const templates = useNdtQuery<{ items: DeliverableTemplate[] }>(
    [...ndtKey(owner, project), "deliverable-templates", kind],
    `${projectPath(project)}/deliverable-templates?kind=${kind}`,
  );
  const [templateId, setTemplateId] = useState("");
  const [editing, setEditing] = useState(openDraftId ?? "");
  const [editOnOpen, setEditOnOpen] = useState(false);
  const editor = useRef<HTMLDialogElement>(null);
  const unsaved = useRef(false);
  const [draftRequestBusy, setDraftRequestBusy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [keyword, setKeyword] = useState("");
  const createRequest = useRef<{ scope: string; key: string } | null>(null);
  const filtered = items.data?.filter(
    (item) =>
      (!filterKind || item.kind === kind) &&
      item.title.includes(keyword.trim()),
  );
  const signal = useNdtScope(owner, `${project}:deliverables`);
  const canClose = useCallback(() => !draftRequestBusy && (!unsaved.current || window.confirm("修改尚未保存，确定放弃吗？")), [draftRequestBusy]);
  useEffect(() => {
    if (!canLeave) return;
    canLeave.current = canClose;
    return () => {
      if (canLeave.current === canClose) canLeave.current = null;
    };
  }, [canClose, canLeave]);

  function open(item: string, edit = false, confirmed = false) {
    if (onOpenDraft) {
      onOpenDraft(item, edit);
      return;
    }
    const nextEdit = edit || !!selectedResultIds?.length;
    if (item === editing && (!nextEdit || editOnOpen)) return;
    if (!confirmed && !canClose()) return;
    unsaved.current = false;
    setEditOnOpen(nextEdit);
    setEditing(item);
    if (!filterKind) editor.current?.showModal();
  }
  function closeEditor() {
    if (!canClose()) return;
    if (filterKind) {
      unsaved.current = false;
      setEditing("");
      onCloseDraft?.();
    } else editor.current?.close();
  }
  async function create() {
    if (busy || !canClose()) return;
    const current = signal();
    if (current.aborted) return;
    const template = templates.data?.items.find((item) => JSON.stringify(item.reference) === templateId);
    if (templateId && !template) { setError("所选模板已不可用，请重新选择模板。"); return; }
    const scope = JSON.stringify([owner, project, kind, template?.reference ?? null]);
    if (createRequest.current?.scope !== scope)
      createRequest.current = { scope, key: createId() };
    setBusy(true);
    setError("");
    try {
      const item = await createCandidate(
        project,
        kind,
        createRequest.current.key,
        current,
        template?.reference,
      );
      if (!current.aborted) {
        createRequest.current = null;
        await items.refetch();
        if (current.aborted) return;
        open(item.deliverable_id, true, true);
      }
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  function management(item: NdtDeliverable) {
    return (
      <ResourceActions
        title={item.title}
        owner={owner}
        version={item.version}
        kind="deliverable"
        path={deliverablePath(item.deliverable_id)}
        onEdited={() => open(item.deliverable_id, true)}
        onDeleted={() => {
          if (editing === item.deliverable_id) {
            unsaved.current = false;
            setDraftRequestBusy(false);
            setEditing("");
            editor.current?.close();
            onCloseDraft?.();
          }
        }}
      />
    );
  }
  const draft = editing && (
    <DeliverableDraft
      key={`editor:${editing}:${editOnOpen}`}
      owner={owner}
      project={project}
      value={editing}
      editOnOpen={editOnOpen}
      selectedResultIds={selectedResultIds}
      onClose={filterKind ? undefined : closeEditor}
      onRequestPending={setDraftRequestBusy}
      onDirtyChange={(dirty) => {
        unsaved.current = dirty;
      }}
    />
  );
  return (
    <div className={filterKind ? center.workspace : undefined}>
      <div className={filterKind ? center.collection : undefined}>
      <div className={`${styles.controlRow} ${styles.draftCreate}`}>
        <label>业务模板
          <select value={templateId} disabled={busy || templates.isPending} onChange={(event) => setTemplateId(event.target.value)}>
            <option value="">默认章节模板</option>
            {templates.data?.items.map((item) => <option key={JSON.stringify(item.reference)} value={JSON.stringify(item.reference)}>{item.title} · {item.scope === "private" ? "个人" : "公共"}</option>)}
          </select>
        </label>
        <button className={filterKind ? center.primaryAction : undefined} type="button" onClick={() => void create()} disabled={busy}>
          {busy ? "创建中…" : selectedResultIds?.length ? "新建报告并导入" : `新建${kind === "plan" ? "方案" : "报告"}草稿`}
        </button>
      </div>
      {!!selectedResultIds?.length && <p className={styles.muted}>已选择 {selectedResultIds.length} 项检测结果。打开现有报告或新建报告以确认导入。</p>}
      {templates.isPending && <p role="status">正在读取业务模板…</p>}
      {templates.error && <p role="alert">业务模板读取失败，仍可使用默认章节模板。<button onClick={() => void templates.refetch()}>重新读取模板</button></p>}
      {items.isPending && <p role="status">正在读取成果…</p>}
      {(error || items.error) && (
        <p role="alert">
          {error || String(items.error)}{" "}
          <button onClick={() => void items.refetch()}>重新读取</button>
        </p>
      )}
      {filterKind && (
        <div className={styles.datasetControls}>
          <input
            aria-label="搜索成果"
            placeholder="搜索成果名称"
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
          />
          {filtered && <span>{filtered.length} 项成果</span>}
        </div>
      )}
      {filtered?.length === 0 && (
        <p className={center.emptyState}>
          {keyword.trim() ? "没有匹配的成果。" : filterKind
            ? `此项目还没有检测${kind === "plan" ? "方案" : "报告"}。`
            : "此项目还没有方案或报告。"}
        </p>
      )}
      {onOpenDraft ? (
        <section className={center.cardCollection} aria-labelledby="ndt-project-artifacts-title">
          <h2 id="ndt-project-artifacts-title">当前项目成果</h2>
          <ul>
            {filtered?.map((item) => (
              <li key={item.deliverable_id}>
                <button type="button" className={center.cardOpen} onClick={() => open(item.deliverable_id)}>
                  <strong>{item.title}</strong>
                  <small>{item.kind === "plan" ? "方案" : "报告"} · 草稿 · 修订 {item.version}</small>
                </button>
                {management(item)}
              </li>
            ))}
          </ul>
        </section>
      ) : !!filtered?.length && <div className={styles.tableWrap}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th scope="col">成果名称</th>
              <th scope="col">{filterKind ? "状态 / 版本" : "类型 / 版本"}</th>
              {filterKind && <th scope="col">最近更新</th>}
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            {filtered?.map((item) => (
              <tr key={item.deliverable_id}>
                <td>
                  <button className={center.titleButton} aria-current={editing === item.deliverable_id || undefined} onClick={() => open(item.deliverable_id)}>
                    {item.title}
                  </button>
                </td>
                <td>
                  {!filterKind && `${item.kind === "plan" ? "方案" : "报告"} · `}
                  <span className={center.draftStatus}>草稿</span> · 修订 {item.version}
                </td>
                {filterKind && (
                  <td>{item.updated_at ? <time dateTime={item.updated_at}>{new Date(item.updated_at).toLocaleString()}</time> : "—"}</td>
                )}
                <td>
                  <div className={shell.threadRow}>
                    <button
                      aria-label={`编辑${item.title}`}
                      onClick={() => open(item.deliverable_id, true)}
                    >
                      编辑
                    </button>
                    {management(item)}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>}
      </div>
      {filterKind ? draft && (
        <ArtifactPanel title={items.data?.find((item) => item.deliverable_id === editing)?.title ?? "成果内容"} onClose={closeEditor} closeDisabled={draftRequestBusy}>
          {draft}
        </ArtifactPanel>
      ) : !onOpenDraft && <dialog
        ref={editor}
        className={shell.fullEditor}
        onCancel={(event) => {
          if (!canClose()) event.preventDefault();
        }}
        onClose={() => {
          unsaved.current = false;
          setEditing("");
        }}
      >
        {draft}
      </dialog>}
    </div>
  );
}

export function PublishedResults({ owner, project, selected, onSelect, onCompose }: {
  owner: string;
  project: string;
  selected: string[];
  onSelect: (ids: string[]) => void;
  onCompose: (ids: string[]) => void;
}) {
  const items = useNdtQuery<PublishedAnalysisResult[]>(
    [...ndtKey(owner, project), "published-results"],
    `${projectPath(project)}/published-results`,
  );
  const available = items.data?.filter((item) => selected.includes(item.published_result_id)).map((item) => item.published_result_id) ?? [];
  return (
    <div>
      {items.isPending && <p role="status">正在读取检测结果…</p>}
      {items.error && <p role="alert">检测结果读取失败：{String(items.error)} <button onClick={() => void items.refetch()}>重新读取</button></p>}
      {items.data?.length === 0 && <p className={center.emptyState}>当前项目还没有已推送的检测结果。</p>}
      {!!items.data?.length && (
        <>
        <div className={center.selectionActions}>
          <span className={styles.muted}>已选择 {available.length} 项</span>
          <button className={center.primaryAction} type="button" disabled={!available.length} onClick={() => onCompose(available)}>用于编制检测报告</button>
        </div>
        <div className={styles.tableWrap}>
          <table className={styles.table}>
            <thead><tr><th scope="col">结果名称</th><th scope="col">主要指标</th><th scope="col">推送时间</th></tr></thead>
            <tbody>
              {items.data.map((item) => (
                <tr key={item.published_result_id}>
                  <td>
                    <label className={center.resultChoice}>
                      <input
                        type="checkbox"
                        checked={selected.includes(item.published_result_id)}
                        onChange={(event) => onSelect(event.target.checked
                          ? [...selected, item.published_result_id]
                          : selected.filter((id) => id !== item.published_result_id))}
                      />
                      {item.title}
                    </label>
                  </td>
                  <td>{["Fcu", "fB", "fL", "finclination"].filter((key) => item.metrics[key] !== undefined).map((key) => `${key}: ${String(item.metrics[key])}`).join(" · ") || `${Object.keys(item.metrics).length} 个字段`}</td>
                  <td><time dateTime={item.published_at}>{new Date(item.published_at).toLocaleString()}</time></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        </>
      )}
    </div>
  );
}

export function DeliverableDraft({
  owner,
  project,
  value,
  editOnOpen,
  selectedResultIds,
  onClose,
  onDirtyChange,
  onRequestPending,
}: {
  editOnOpen: boolean;
  selectedResultIds?: string[];
  onClose?: () => void;
  onDirtyChange: (dirty: boolean) => void;
  onRequestPending?: (pending: boolean) => void;
  owner: string;
  project: string;
  value: string;
}) {
  const client = useQueryClient();
  const prefix = [...ndtKey(owner, project), "deliverables"];
  const head = useNdtQuery<NdtDeliverable>(
    [...prefix, value],
    deliverablePath(value),
  );
  const versions = useNdtQuery<NdtDeliverableVersion[]>(
    [...prefix, value, "versions"],
    `${deliverablePath(value)}/versions`,
  );
  const publishedResults = useNdtQuery<PublishedAnalysisResult[]>(
    [...ndtKey(owner, project), "published-results"],
    `${projectPath(project)}/published-results`,
  );
  const [versionId, setVersionId] = useState("");
  const [savedDraft, setSavedDraft] = useState<NdtDeliverable | null>(null);
  const [edit, setEdit] = useState<{
    title: string;
    content: string;
    revision: number;
    analysisResultIds: string;
    publishedResultIds: string[];
  } | null>(null);
  const [showResultImport, setShowResultImport] = useState(false);
  const initialEditStarted = useRef(false);
  const [requestBusy, setBusy] = useState(false);
  useEffect(() => onRequestPending?.(requestBusy), [onRequestPending, requestBusy]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const generation = useReportGeneration(owner, project, value, () => {
    if (!edit) setVersionId("");
    void client.invalidateQueries({ queryKey: prefix });
  });
  const busy = requestBusy || (!!generation.state.task && !generation.state.canStart);
  const pendingRequest = useRef<{ signature: string; key: string } | null>(
    null,
  );
  function mutationKey(operation: string, payload: unknown) {
    const signature = JSON.stringify([
      owner,
      project,
      value,
      operation,
      payload,
    ]);
    if (pendingRequest.current?.signature !== signature)
      pendingRequest.current = { signature, key: createId() };
    return pendingRequest.current.key;
  }
  const signal = useNdtScope(owner, `${project}:draft:${value}`);
  const latest = versions.data?.[0];
  const awaitingSavedVersion = savedDraft && draftVersionNeedsReadback(savedDraft, latest) ? savedDraft : null;
  const version = awaitingSavedVersion && !edit ? undefined : versions.data?.find(
    (item) => item.version_id === (versionId || versions.data?.[0]?.version_id),
  );
  const current = !!version && version.version_id === latest?.version_id && !!head.data && matchesDeliverableVersion(head.data, version);
  const dirty =
    !!edit &&
    (edit.title !== head.data?.title ||
      edit.content !== version?.content ||
      edit.analysisResultIds !== version?.analysis_result_ids.join("\n") ||
      edit.publishedResultIds.join("\n") !== version?.published_result_ids.join("\n"));
  useEffect(() => onDirtyChange(dirty), [dirty, onDirtyChange]);
  useEffect(() => {
    if (!editOnOpen || initialEditStarted.current || !current || !head.data || !version)
      return;
    initialEditStarted.current = true;
    setEdit({
      title: head.data.title,
      content: version.content,
      revision: head.data.version,
      analysisResultIds: version.analysis_result_ids.join("\n"),
      publishedResultIds: [...new Set([...version.published_result_ids, ...(selectedResultIds ?? [])])],
    });
    if (selectedResultIds?.length) setShowResultImport(true);
  }, [current, editOnOpen, head.data, selectedResultIds, version]);
  async function act(operation: "save" | "generate" | "md" | "docx") {
    if (requestBusy || (["save", "generate"].includes(operation) && busy) || !head.data || !version) return;
    const active = signal();
    if (active.aborted) return;
    const importingResults =
      operation === "generate" && head.data.kind === "report";
    let savedRevision: number | null = null;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if ((operation === "save" || operation === "generate") && edit) {
        const payload = {
          title: edit.title,
          content: edit.content,
          expected_version: edit.revision,
          analysis_result_ids: edit.analysisResultIds
            .split(/\s+/)
            .filter(Boolean),
          published_result_ids: edit.publishedResultIds,
        };
        const saved = await apiJson<NdtDeliverable>(deliverablePath(value), {
          method: "PATCH",
          signal: active,
          headers: { "Idempotency-Key": mutationKey(operation, payload) },
          body: jsonBody(payload),
        });
        if (active.aborted) return;
        savedRevision = saved.version;
        setSavedDraft(saved);
        client.setQueryData<NdtDeliverable>([...prefix, value], (previous) =>
          previous && previous.version > saved.version ? previous : saved);
        if (importingResults) {
          await generation.start(saved, edit.publishedResultIds);
          if (active.aborted) return;
        }
        if (!active.aborted) {
          pendingRequest.current = null;
          setShowResultImport(false);
          setEdit(null);
          setVersionId("");
          setNotice(
            importingResults
              ? "已保存检测结果关联。正文编制状态显示在下方。"
              : "已保存新正文版本。",
          );
        }
      } else if (operation === "md" || operation === "docx") {
        const blob = await exportDraft(
          value,
          version.version_id,
          operation,
          active,
        );
        if (!active.aborted) {
          const url = URL.createObjectURL(blob);
          const link = document.createElement("a");
          link.href = url;
          link.download = `${head.data.title.replace(/[\\/:*?"<>|]/g, "-")} - 版本${version.version}.${operation}`;
          link.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
          setNotice(`已下载正文版本 ${version.version} 的草稿。`);
        }
      }
      if (!active.aborted) await client.invalidateQueries({ queryKey: prefix });
    } catch (caught) {
      if (!active.aborted) {
        if (savedRevision !== null) {
          pendingRequest.current = null;
          setShowResultImport(false);
          setEdit(null);
          setVersionId("");
          setError(
            `检测结果关联已保存，正文更新尚未确认：${String(caught)}。请核对下方原任务状态。`,
          );
          await client.invalidateQueries({ queryKey: prefix });
        } else {
          setError(`${String(caught)}。版本冲突时请先取消编辑并重新读取。`);
        }
      }
    } finally {
      if (!active.aborted) setBusy(false);
    }
  }
  const loadError = head.error ?? versions.error;
  return (
    <section className={center.draft} aria-label="成果版本详情">
      <header className={shell.editorHeader}>
        {onClose && <h2>成果内容</h2>}
        <div>
          {edit ? (
            <>
              <button
                disabled={busy || !edit.title.trim()}
                onClick={() => void act("save")}
              >
                保存修改
              </button>
              <button
                disabled={busy}
                onClick={() => {
                  if (dirty && !window.confirm("修改尚未保存，确定放弃吗？"))
                    return;
                  setShowResultImport(false);
                  setEdit(null);
                }}
              >
                取消编辑
              </button>
            </>
          ) : current && head.data && version ? (
            <button
              disabled={busy}
              onClick={() =>
                setEdit({
                  title: head.data.title,
                  content: version.content,
                  revision: head.data.version,
                  analysisResultIds: version.analysis_result_ids.join("\n"),
                  publishedResultIds: version.published_result_ids,
                })
              }
            >
              编辑
            </button>
          ) : null}
          {onClose && <button disabled={requestBusy} onClick={onClose}>
            关闭
          </button>}
        </div>
      </header>
      {(head.isPending || versions.isPending) && (
        <p role="status">正在读取版本…</p>
      )}
      {(loadError ?? error) && (
        <p role="alert">
          {String(loadError ?? error)}{" "}
          <button
            disabled={busy}
            onClick={() => {
              setEdit(null);
              void client.invalidateQueries({ queryKey: prefix });
            }}
          >
            重新读取
          </button>
        </p>
      )}
      {notice && <p role="status">{notice}</p>}
      <ReportGenerationStatus project={project} generation={generation} />
      {head.data && (
        <>
          <label>
            正文版本
            <select
              value={version?.version_id ?? ""}
              disabled={busy || !!edit || !!awaitingSavedVersion}
              onChange={(e) => setVersionId(e.target.value)}
            >
              {awaitingSavedVersion && <option value="">版本 {awaitingSavedVersion.version} · 正在核对</option>}
              {versions.data?.map((item) => (
                <option key={item.version_id} value={item.version_id}>
                  版本 {item.version} ·{" "}
                  {new Date(item.created_at).toLocaleString()}
                </option>
              ))}
            </select>
          </label>
          {awaitingSavedVersion && !edit && (
            <>
              <p role="status">
                已保存第 {awaitingSavedVersion.version} 版，{versions.isFetching ? "正在核对版本记录。" : "尚待读回版本记录。"}
              </p>
              {!versions.isFetching && !loadError && (
                <button type="button" onClick={() => void versions.refetch()}>重新读取版本记录</button>
              )}
              <DocumentBody content={awaitingSavedVersion.content} />
            </>
          )}
          {version && (
            <>
              {version.revalidation_reasons.length > 0 && (
                <p role="alert" className={styles.muted}>上游项目资料或引用已变化，请复核后保存新版本。</p>
              )}
              {edit ? (
                <>
                  <label>
                    标题
                    <input
                      value={edit.title}
                      disabled={busy}
                      maxLength={200}
                      onChange={(e) =>
                        setEdit({ ...edit, title: e.target.value })
                      }
                    />
                  </label>
                  <DocumentBody content={edit.content} disabled={busy} initialView="edit" onChange={(content) => setEdit({ ...edit, content })} />
                  {head.data.kind === "report" && (
                    <section className={styles.resultImport} aria-label="检测结果导入">
                      <div>
                        <button type="button" disabled={busy} onClick={() => setShowResultImport((value) => !value)}>
                          检测结果导入
                        </button>
                        <span>已选择 {edit.publishedResultIds.length} 项</span>
                      </div>
                      {showResultImport && (
                        <>
                          <div className={styles.resultImportList}>
                            {publishedResults.isPending && <p role="status">正在读取已发布结果…</p>}
                            {publishedResults.error && <p role="alert">检测结果读取失败：{String(publishedResults.error)}</p>}
                            {publishedResults.data?.length === 0 && <p>当前项目还没有已确认并推送的检测结果。</p>}
                            {publishedResults.data?.map((item) => (
                              <label key={item.published_result_id}>
                                <input
                                  type="checkbox"
                                  checked={edit.publishedResultIds.includes(item.published_result_id)}
                                  onChange={(event) => setEdit({
                                    ...edit,
                                    publishedResultIds: event.target.checked
                                      ? [...edit.publishedResultIds, item.published_result_id]
                                      : edit.publishedResultIds.filter((resultId) => resultId !== item.published_result_id),
                                  })}
                                />
                                <span>{item.title} · {new Date(item.published_at).toLocaleString()}</span>
                              </label>
                            ))}
                          </div>
                          <div className={styles.resultImportActions}>
                            <button type="button" disabled={busy || !edit.title.trim() || !generation.state.canStart || edit.publishedResultIds.length === 0} onClick={() => void act("generate")}>
                              {busy ? "报告生成中…" : "确认导入并由智能体生成报告"}
                            </button>
                            <button type="button" disabled={busy} onClick={() => setShowResultImport(false)}>
                              收起选择
                            </button>
                          </div>
                        </>
                      )}
                    </section>
                  )}
                  {edit.analysisResultIds && <p className={styles.muted}>本报告保留 {edit.analysisResultIds.split(/\s+/).filter(Boolean).length} 项旧版直接关联结果。</p>}
                </>
              ) : (
                <>
                  <DocumentBody content={version.content} />
                  {version.published_result_ids.length > 0 && (
                    <section className={styles.importedResults}>
                      <h3>本版本关联的检测结果</h3>
                      {version.published_result_ids.map((resultId) => {
                        const item = publishedResults.data?.find((candidate) => candidate.published_result_id === resultId);
                        return (
                          <div key={resultId}>
                            <strong>{item?.title ?? "已关联检测结果"}</strong>
                          </div>
                        );
                      })}
                    </section>
                  )}
                </>
              )}
              {!edit && <details className={center.download}>
                <summary>导出草稿</summary>
                <div className={flow.downloads}>
                  <button type="button" disabled={requestBusy} onClick={() => void act("md")}>下载 Markdown 草稿</button>
                  <button type="button" disabled={requestBusy} onClick={() => void act("docx")}>下载 Word 草稿</button>
                </div>
              </details>}
            </>
          )}
        </>
      )}
    </section>
  );
}
