"use client";

import Link from "next/link";
import { useCallback, useEffect, useImperativeHandle, useRef, useState, type Ref } from "react";

import type { LocalMessage } from "@/features/chat/message-utils";
import { apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import { getNdtDocumentPreview, ndtDocumentPreviewPath, type DocumentPreview, type DocumentPreviewSaveReceipt, type NdtDeliverable } from "./api";
import { ArtifactPanel } from "./artifact-panel";
import { DocumentBody } from "./document-body";
import { documentTitle, messageAnswerText, splitDocumentMessage } from "./document-message";
import { useNdtScope } from "./hooks";

import shell from "./agentic.module.css";
import styles from "./document-draft-dialog.module.css";

export function DocumentDraftDialog({ message, owner, project, thread, defaultKind, requestKeys, closeRef, onClose, onSaved, onOpenSaved, live = false, receipts }: {
  message: LocalMessage;
  owner: string;
  project: string;
  thread: string;
  defaultKind: "plan" | "report";
  requestKeys: Map<string, string>;
  closeRef?: Ref<() => boolean>;
  onClose: () => void;
  onSaved: (receipt: DocumentPreviewSaveReceipt | NdtDeliverable, document: number, previewId?: string, recovered?: boolean) => void;
  onOpenSaved?: (id: string) => void;
  live?: boolean;
  receipts?: Readonly<Record<string, DocumentPreviewSaveReceipt | NdtDeliverable>>;
}) {
  const source = messageAnswerText(message);
  const documents = splitDocumentMessage(source).documents;
  const [selected, setSelected] = useState(0);
  const first = documents[0];
  const [kind, setKind] = useState(first?.kind ?? defaultKind);
  const [editedContent, setContent] = useState<string | null>(null);
  const [editedTitle, setTitle] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<DocumentPreview | null>(null);
  const [operation, setOperation] = useState<"create" | "update">("create");
  const dirty = useRef(false);
  const saving = useRef(false);
  const [saved, setSaved] = useState<Record<number, DocumentPreviewSaveReceipt | NdtDeliverable>>({});
  const scope = useNdtScope(owner, `${project}:${thread}:document-preview`);
  const content = editedContent ?? documents[selected]?.content ?? "";
  const title = editedTitle ?? documentTitle(documents[selected]?.content ?? "", kind);
  const complete = !documents.length || documents[selected]?.complete === true;
  const previewId = documents[selected]?.previewId;
  const activePreview = preview?.preview_id === previewId ? preview : null;
  const sourceId = message.execution?.run_id ?? message.id;
  const receipt = saved[selected] ?? receipts?.[`${thread}:${sourceId}:${selected}`] ?? activePreview?.saved;
  const canUpdate = !!activePreview?.base_report && activePreview.base_report_current !== false;
  useEffect(() => {
    if (!previewId || !project || !thread) return;
    const controller = new AbortController();
    void getNdtDocumentPreview(project, thread, previewId, controller.signal).then((value) => {
      if (!controller.signal.aborted) setPreview(value);
    }, (caught: unknown) => {
      if (!controller.signal.aborted) setError(String(caught));
    });
    return () => controller.abort();
  }, [project, thread, previewId]);

  const close = useCallback(() => {
    if (saving.current || (dirty.current && !window.confirm("正文修改尚未保存，确定关闭吗？"))) return false;
    onClose();
    return true;
  }, [onClose]);
  useImperativeHandle(closeRef, () => close, [close]);
  async function save() {
    if (saving.current || live || !complete || !project || !title.trim() || !content.trim() || (operation === "update" && !canUpdate)
        || receipt || (previewId && !activePreview)) return;
    const active = scope();
    if (active.aborted) return;
    const payload = previewId ? { thread_id: thread, operation, title: title.trim(), content: content.replace(/\r?\n$/, "") }
      : { kind, title: title.trim(), content };
    const signature = JSON.stringify([owner, project, thread, sourceId, previewId, payload]);
    const key = requestKeys.get(signature) ?? createId();
    requestKeys.set(signature, key);
    saving.current = true;
    setBusy(true);
    setError("");
    function finish(receipt: DocumentPreviewSaveReceipt | NdtDeliverable, recovered = false) {
      requestKeys.delete(signature);
      dirty.current = false;
      setSaved((previous) => ({ ...previous, [selected]: receipt }));
      if (recovered) onSaved(receipt, selected, previewId, true);
      else onSaved(receipt, selected, previewId);
    }
    try {
      const path = previewId ? `${ndtDocumentPreviewPath(project, previewId)}/save` : `/api/ndt/projects/${encodeURIComponent(project)}/deliverables`;
      const receipt = await apiJson<DocumentPreviewSaveReceipt | NdtDeliverable>(path, {
        method: "POST", signal: active,
        headers: { "Idempotency-Key": key },
        body: jsonBody(payload),
      });
      if (!active.aborted) finish(receipt);
    } catch (caught) {
      if (active.aborted) return;
      if (previewId) {
        // A refresh or a transport failure can hide a committed save. Consult its existing receipt before retrying.
        const latest = await getNdtDocumentPreview(project, thread, previewId, active).catch(() => null);
        if (active.aborted) return;
        if (latest?.preview_id === previewId) {
          if (latest.saved) {
            finish(latest.saved, true);
            return;
          }
          setPreview(latest);
          if (operation === "update" && latest.base_report_current === false) {
            requestKeys.delete(signature);
            setOperation("create");
            setError("原报告版本已变化。本次预览可以另存为新稿。");
            return;
          }
        }
      }
      setError(String(caught));
    } finally {
      saving.current = false;
      if (!active.aborted) setBusy(false);
    }
  }
  return (
    <ArtifactPanel title={documents.length ? "成果正文" : "整理成果正文"} onClose={close} closeDisabled={busy} closeLabel="关闭正文预览">
      <form onSubmit={(event) => { event.preventDefault(); void save(); }}>
        {documents.length > 1 && <label className={styles.field}>选择正文
          <select value={selected} disabled={busy} onChange={(event) => {
            if (dirty.current && !window.confirm("正文修改尚未保存，确定切换吗？")) return;
            const index = Number(event.target.value);
            const document = documents[index]!;
            setSelected(index); setKind(document.kind); setContent(null);
            setTitle(null); dirty.current = false;
            setOperation("create"); setError("");
          }}>{documents.map((document, index) => <option key={index} value={index}>{documentTitle(document.content, document.kind)}</option>)}</select>
        </label>}
        <div className={styles.fields}>
          <label className={styles.field}>成果名称<input value={title} maxLength={200} disabled={busy || live || !project || !complete || !!receipt}
            onChange={(event) => { setTitle(event.target.value); dirty.current = true; }} /></label>
          <label className={styles.field}>成果类型<select value={kind} disabled={busy || live || !project || !complete || !!documents.length || !!receipt}
            onChange={(event) => { setKind(event.target.value as "plan" | "report"); dirty.current = true; }}>
            <option value="plan">检测方案</option><option value="report">检测报告</option>
          </select></label>
        </div>
        {activePreview?.base_report && !receipt && <label className={styles.field}>保存方式
          <select value={operation} disabled={busy || live || !canUpdate} onChange={(event) => {
            const next = event.target.value as "create" | "update";
            setOperation(next);
            setTitle(next === "update" ? activePreview.base_report!.title : documentTitle(content, kind));
          }}>
            <option value="create">另存新稿</option>
            <option value="update">更新原报告《{activePreview.base_report.title}》第 {activePreview.base_report.version} 版</option>
          </select>
        </label>}
        {activePreview?.base_report && !receipt && !canUpdate && !error &&
          <p role="status">原报告已离开该草稿版本。可以另存本预览，或从当前版本重新生成。</p>}
        {receipt && <div className={styles.saved}>
          <p role="status">已保存《{receipt.title}》第 {receipt.version} 版</p>
          {onOpenSaved ? <button type="button" onClick={() => onOpenSaved(receipt.deliverable_id)}>查看版本、编辑与导出</button>
            : <Link href={`/workspace/ndt/deliverables?${new URLSearchParams({ project, draft: receipt.deliverable_id })}`}>查看版本、编辑与导出</Link>}
        </div>}
        {live && <p role="status">正文正在更新</p>}
        {!live && !complete && <p role="status">正文尚未生成完整</p>}
        {!documents.length && <details className={styles.original}>
          <summary>查看原回答，复制需要保留的正文</summary>
          <pre>{source}</pre>
        </details>}
        {error && <p role="alert" className={styles.error}>{error}</p>}
        <DocumentBody content={content} label="成果正文" disabled={busy}
          onChange={project && complete && !live && !receipt && !previewId ? (value) => { setContent(value); dirty.current = true; } : undefined} />
        {project && !receipt && <div className={styles.actions}>
          <button type="submit" className={shell.primaryButton}
            disabled={busy || live || !complete || !title.trim() || !content.trim() || (!!previewId && !activePreview)
              || (operation === "update" && !canUpdate)}>
            {busy ? "保存中…" : operation === "update" ? "保存为原报告新版本" : previewId ? "另存为报告草稿" : "保存正文草稿"}
          </button>
        </div>}
      </form>
    </ArtifactPanel>
  );
}
