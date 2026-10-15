"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { streamRun, type ThreadRecord } from "@/features/chat/api";
import { MarkdownRenderer } from "@/features/chat/markdown-renderer";
import { apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import type {
  NdtDeliverable,
  NdtDeliverableKind,
  NdtDeliverableVersion,
} from "./api";
import { useNdtQuery, useNdtScope } from "./hooks";
import { ResourceActions } from "./resource-actions";
import {
  createCandidate,
  deliverablePath,
  exportDraft,
  ndtKey,
  projectPath,
  type PublishedAnalysisResult,
} from "./workbench-api";

import shell from "./agentic.module.css";
import styles from "./workbench.module.css";

async function updateReportWithImportedResults(
  project: string,
  deliverable: string,
  signal: AbortSignal,
) {
  const threadId = createId();
  await apiJson<ThreadRecord>("/api/threads", {
    method: "POST",
    signal,
    body: jsonBody({
      thread_id: threadId,
      assistant_id: "ndt",
      metadata: {
        project_id: project,
        source: "ndt-workbench",
        ndt_mode: "report",
        title: "导入检测结果并更新报告",
      },
    }),
  });
  signal.throwIfAborted();
  await streamRun({
    threadId,
    agentId: "ndt",
    signal,
    context: {
      project_id: project,
      ndt_mode: "report",
      output_language: "zh-CN",
    },
    content: `请调用报告专家更新成果中心里的当前检测报告（成果引用：${deliverable}）。先读取报告最新版本及其已关联的检测结果，再读取成果中心对应结果，把已确认的业务数据写入报告的检测对象、方法、结果、分析等适当章节，并保存新版本。同时清理现有正文中已经出现的系统 ID、哈希、schema、recipe、operation、adapter、platform、工具名、错误码、检索状态和原始 JSON；缺少业务信息时留空或提示使用者编辑。本次只完成已关联结果的数据插入和正文清理，不要为此发起网络检索。`,
    onText: () => undefined,
  });
}

export function Deliverables({
  owner,
  project,
  kind,
  filterKind = false,
}: {
  owner: string;
  project: string;
  kind: NdtDeliverableKind;
  filterKind?: boolean;
}) {
  const prefix = [...ndtKey(owner, project), "deliverables"];
  const items = useNdtQuery<NdtDeliverable[]>(
    prefix,
    `${projectPath(project)}/deliverables`,
  );
  const [editing, setEditing] = useState("");
  const [editOnOpen, setEditOnOpen] = useState(false);
  const editor = useRef<HTMLDialogElement>(null);
  const unsaved = useRef(false);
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
  function open(item: string, edit = false) {
    unsaved.current = false;
    setEditOnOpen(edit);
    setEditing(item);
    editor.current?.showModal();
  }
  function closeEditor() {
    if (unsaved.current && !window.confirm("修改尚未保存，确定放弃吗？"))
      return;
    editor.current?.close();
  }
  async function create() {
    if (busy) return;
    const current = signal();
    if (current.aborted) return;
    const scope = `${owner}:${project}:${kind}`;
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
      );
      if (!current.aborted) {
        createRequest.current = null;
        await items.refetch();
        if (current.aborted) return;
        open(item.deliverable_id, true);
      }
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <div>
      <button onClick={() => void create()} disabled={busy}>
        {busy ? "创建中…" : `新建${kind === "plan" ? "方案" : "报告"}模板草稿`}
      </button>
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
          <span>{filtered?.length ?? 0} 项成果</span>
        </div>
      )}
      {items.data?.length === 0 && <p>此项目还没有方案或报告。</p>}
      {!!items.data?.length && filtered?.length === 0 && (
        <p>没有匹配的成果。</p>
      )}
      <div className={styles.tableWrap}>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>成果名称</th>
              <th>类型 / 版本</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {filtered?.map((item) => (
              <tr key={item.deliverable_id}>
                <td>
                  <button onClick={() => open(item.deliverable_id)}>
                    {item.title}
                  </button>
                </td>
                <td>
                  {" "}
                  {item.kind === "plan" ? "方案" : "报告"} · 草稿 · 修订{" "}
                  {item.version}
                </td>
                <td>
                  <div className={shell.threadRow}>
                    <button
                      aria-label={`编辑${item.title}`}
                      onClick={() => open(item.deliverable_id, true)}
                    >
                      编辑
                    </button>
                    <ResourceActions
                      title={item.title}
                      owner={owner}
                      version={item.version}
                      kind="deliverable"
                      path={deliverablePath(item.deliverable_id)}
                      onEdited={() => open(item.deliverable_id, true)}
                      onDeleted={() => {
                        if (editing === item.deliverable_id) {
                          setEditing("");
                          editor.current?.close();
                        }
                      }}
                    />
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <dialog
        ref={editor}
        className={shell.fullEditor}
        onCancel={(event) => {
          if (unsaved.current && !window.confirm("修改尚未保存，确定放弃吗？"))
            event.preventDefault();
        }}
        onClose={() => {
          unsaved.current = false;
          setEditing("");
        }}
      >
        {editing && (
          <Draft
            key={`editor:${editing}`}
            owner={owner}
            project={project}
            value={editing}
            editOnOpen={editOnOpen}
            onClose={closeEditor}
            onDirtyChange={(dirty) => {
              unsaved.current = dirty;
            }}
          />
        )}
      </dialog>
    </div>
  );
}

export function PublishedResults({ owner, project }: { owner: string; project: string }) {
  const items = useNdtQuery<PublishedAnalysisResult[]>(
    [...ndtKey(owner, project), "published-results"],
    `${projectPath(project)}/published-results`,
  );
  return (
    <div>
      <p className={styles.muted}>这里显示从数据分析中心确认并推送到当前项目的结果，可在检测报告编辑时导入。</p>
      {items.isPending && <p role="status">正在读取检测结果…</p>}
      {items.error && <p role="alert">检测结果读取失败：{String(items.error)} <button onClick={() => void items.refetch()}>重新读取</button></p>}
      {items.data?.length === 0 && <p>当前项目还没有已推送的检测结果。</p>}
      {!!items.data?.length && (
        <div className={styles.tableWrap}>
          <table className={styles.table}>
            <thead><tr><th>结果名称</th><th>主要指标</th><th>推送时间</th></tr></thead>
            <tbody>
              {items.data.map((item) => (
                <tr key={item.published_result_id}>
                  <td>{item.title}</td>
                  <td>{["Fcu", "fB", "fL", "finclination"].filter((key) => item.metrics[key] !== undefined).map((key) => `${key}: ${String(item.metrics[key])}`).join(" · ") || `${Object.keys(item.metrics).length} 个字段`}</td>
                  <td>{new Date(item.published_at).toLocaleString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function Draft({
  owner,
  project,
  value,
  editOnOpen,
  onClose,
  onDirtyChange,
}: {
  editOnOpen: boolean;
  onClose: () => void;
  onDirtyChange: (dirty: boolean) => void;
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
  const [edit, setEdit] = useState<{
    title: string;
    content: string;
    revision: number;
    analysisResultIds: string;
    publishedResultIds: string[];
  } | null>(null);
  const [showResultImport, setShowResultImport] = useState(false);
  const initialEditStarted = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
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
  const version = versions.data?.find(
    (item) => item.version_id === (versionId || versions.data?.[0]?.version_id),
  );
  const current = version?.version_id === versions.data?.[0]?.version_id;
  const dirty =
    !!edit &&
    (edit.title !== head.data?.title ||
      edit.content !== version?.content ||
      edit.analysisResultIds !== version?.analysis_result_ids.join("\n") ||
      edit.publishedResultIds.join("\n") !== version?.published_result_ids.join("\n"));
  useEffect(() => onDirtyChange(dirty), [dirty, onDirtyChange]);
  useEffect(() => {
    if (!editOnOpen || initialEditStarted.current || !head.data || !version)
      return;
    initialEditStarted.current = true;
    setEdit({
      title: head.data.title,
      content: version.content,
      revision: head.data.version,
      analysisResultIds: version.analysis_result_ids.join("\n"),
      publishedResultIds: version.published_result_ids,
    });
  }, [editOnOpen, head.data, version]);
  async function act(operation: "save" | "md" | "docx") {
    if (busy || !head.data || !version) return;
    const active = signal();
    if (active.aborted) return;
    const importingResults =
      operation === "save" && head.data.kind === "report" && showResultImport;
    let savedRevision: number | null = null;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (operation === "save" && edit) {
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
        if (importingResults) {
          await updateReportWithImportedResults(project, value, active);
          if (active.aborted) return;
          const refreshed = await apiJson<NdtDeliverableVersion[]>(
            `${deliverablePath(value)}/versions`,
            { signal: active },
          );
          const generated = refreshed[0];
          if (
            !generated ||
            generated.version <= saved.version ||
            !edit.publishedResultIds.every((resultId) =>
              generated.published_result_ids.includes(resultId),
            )
          ) {
            throw new Error("报告子智能体未保存包含所选检测结果的新版本");
          }
        }
        if (!active.aborted) {
          pendingRequest.current = null;
          setShowResultImport(false);
          setEdit(null);
          setVersionId("");
          setNotice(
            importingResults
              ? "报告子智能体已插入检测结果并保存新版本。"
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
          link.download = `NDT-${version.version_id}.${operation}`;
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
            `检测结果关联已保存，但报告子智能体未完成正文更新：${String(caught)}。请重新打开报告后重试。`,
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
    <section aria-label="成果版本详情">
      <header className={shell.editorHeader}>
        <h2>成果内容</h2>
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
          <button disabled={busy} onClick={onClose}>
            关闭
          </button>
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
      {head.data && (
        <>
          <label>
            正文版本
            <select
              value={version?.version_id ?? ""}
              disabled={busy || !!edit}
              onChange={(e) => setVersionId(e.target.value)}
            >
              {versions.data?.map((item) => (
                <option key={item.version_id} value={item.version_id}>
                  版本 {item.version} ·{" "}
                  {new Date(item.created_at).toLocaleString()}
                </option>
              ))}
            </select>
          </label>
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
                  <label>
                    草稿正文
                    <textarea
                      rows={15}
                      value={edit.content}
                      disabled={busy}
                      onChange={(e) =>
                        setEdit({ ...edit, content: e.target.value })
                      }
                    />
                  </label>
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
                            <button type="button" disabled={busy || !edit.title.trim()} onClick={() => void act("save")}>
                              {busy ? "报告生成中…" : "确认导入并由智能体生成报告"}
                            </button>
                            <button type="button" disabled={busy} onClick={() => setShowResultImport(false)}>
                              收起选择
                            </button>
                          </div>
                          <p className={styles.muted}>确认后将先保存选择，再由报告子智能体把业务数据写入正文并生成新版本。</p>
                        </>
                      )}
                    </section>
                  )}
                  {edit.analysisResultIds && <p className={styles.muted}>本报告保留 {edit.analysisResultIds.split(/\s+/).filter(Boolean).length} 项旧版直接关联结果。</p>}
                </>
              ) : (
                <>
                  <div className={shell.markdownPreview}>
                    <MarkdownRenderer content={version.content} />
                  </div>
                  {version.published_result_ids.length > 0 && (
                    <section className={styles.importedResults}>
                      <h3>已导入检测结果</h3>
                      {version.published_result_ids.map((resultId) => {
                        const item = publishedResults.data?.find((candidate) => candidate.published_result_id === resultId);
                        return (
                          <div key={resultId}>
                            <strong>{item?.title ?? "已关联检测结果"}</strong>
                            <p>检测数据已由报告智能体写入正文。</p>
                          </div>
                        );
                      })}
                    </section>
                  )}
                </>
              )}
              <button disabled={busy || !!edit} onClick={() => void act("md")}>
                下载 Markdown 草稿
              </button>
              <button
                disabled={busy || !!edit}
                onClick={() => void act("docx")}
              >
                下载 Word 草稿
              </button>
            </>
          )}
        </>
      )}
    </section>
  );
}
