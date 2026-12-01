"use client";

import { FileText, PanelRight, X } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useRef, useState, type CSSProperties, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { ProjectRequired, useNdtWorkspace } from "./agentic-shell";
import { ArtifactPanel } from "./artifact-panel";
import { NdtConversation } from "./conversation";
import { DeliverableDraft, Deliverables } from "./deliverables";
import { PanelResizeHandle } from "./panel-resize-handle";

import styles from "./agentic.module.css";
import chrome from "./conversation-layout.module.css";
import controls from "./workbench.module.css";

export const modes = {
  general: "通用对话",
  qa: "标准问答",
  plan: "检测方案",
  analysis: "数据分析",
  report: "检测报告",
} as const;
export type NdtMode = keyof typeof modes;

export function NdtWorkbench() {
  const { user, project, workbenchHeader } = useNdtWorkspace();
  const params = useSearchParams();
  const requestedMode =
    params.get("mode") ?? (params.get("thread") ? "qa" : "general");
  const mode: NdtMode = Object.hasOwn(modes, requestedMode)
    ? (requestedMode as NdtMode)
    : "general";
  const [panelOpen, setPanelOpen] = useState(false);
  const [panelWidth, setPanelWidth] = useState(380);
  const thread = params.get("thread") ?? "";
  const session = params.get("session") ?? "";
  const scope = `${user.id}:${project?.project_id ?? ""}:${mode}:${thread}`;
  const [draft, setDraft] = useState<{ scope: string; id: string; edit: boolean } | null>(null);
  const [draftPending, setDraftPending] = useState(false);
  const activeDraft = scope === draft?.scope ? draft : null;
  const draftDirty = useRef(false);
  function closeDraft() {
    if (activeDraft && (draftPending || (draftDirty.current && !window.confirm("修改尚未保存，确定关闭吗？")))) return false;
    draftDirty.current = false;
    setDraft(null);
    setDraftPending(false);
    return true;
  }
  function openDraft(id: string, edit = false) {
    draftDirty.current = false;
    setDraftPending(false);
    setDraft({ scope, id, edit });
  }
  const deliverables = project ? (
    <div className={`${controls.workbench} ${styles.artifactContent}`}>
      <Deliverables key={`${project.project_id}:${mode}`} owner={user.id}
        project={project.project_id} kind={mode === "plan" ? "plan" : "report"}
        onOpenDraft={openDraft} />
    </div>
  ) : null;
  const panelLabel = "产物画布";
  const canvasToggle = useRef<HTMLButtonElement>(null);
  function closePanel() {
    setPanelOpen(false);
    canvasToggle.current?.focus();
  }
  function renderHeader(details: ReactNode, documentOpen: boolean, onCloseDocument: () => boolean) {
    if (!workbenchHeader) return null;
    const open = documentOpen || Boolean(activeDraft) || panelOpen;
    return createPortal(<>
      {details}
      <button type="button" className={styles.canvasToggle} ref={canvasToggle}
        aria-label={open ? `收起${panelLabel}` : `展开${panelLabel}`}
        aria-expanded={open} aria-controls="ndt-workbench-canvas"
        disabled={Boolean(activeDraft) && draftPending} onClick={() => {
          if (documentOpen) {
            if (onCloseDocument()) closePanel();
          } else if (activeDraft) {
            if (closeDraft()) closePanel();
          } else if (panelOpen) closePanel();
          else setPanelOpen(true);
        }}>
        <PanelRight size={15} aria-hidden="true" />
        <span>{panelLabel}</span>
      </button>
    </>, workbenchHeader);
  }
  function renderSidePanel(contextProgress: ReactNode, documentCanvas: ReactNode) {
    const projectCanvas = project && activeDraft && (
      <ArtifactPanel title="成果内容" onClose={closeDraft} closeDisabled={draftPending}>
        <div className={`${controls.workbench} ${chrome.canvasEditor}`}>
          <DeliverableDraft key={activeDraft.id} owner={user.id} project={project.project_id}
            value={activeDraft.id} editOnOpen={activeDraft.edit} onRequestPending={setDraftPending}
            onDirtyChange={(dirty) => { draftDirty.current = dirty; }} />
        </div>
      </ArtifactPanel>
    );
    const canvas = documentCanvas ?? projectCanvas;
    const railMode = canvas ? "document" : panelOpen ? "expanded" : "collapsed";
    return (
      <>
        <div id="ndt-workbench-canvas" className={chrome.rail} data-mode={railMode} hidden={railMode === "collapsed"}
          style={{ "--artifact-width": `${panelWidth}px` } as CSSProperties}>
          {canvas ?? (panelOpen && <aside className={styles.artifacts} aria-label={panelLabel}>
            {deliverables && <PanelResizeHandle side="right" width={panelWidth} onResize={setPanelWidth} />}
            <header className={styles.artifactHeader}>
              <FileText size={17} aria-hidden="true" />
              <span>产物与上下文</span>
              <button type="button" className={styles.iconButton} onClick={closePanel} aria-label="关闭右侧面板">
                <X size={17} aria-hidden="true" />
              </button>
            </header>
            {deliverables ?? <p className={styles.artifactEmpty}>选择项目后查看项目成果。</p>}
          </aside>)}
        </div>
        <footer className={chrome.context} data-rail={railMode}>{contextProgress}</footer>
      </>
    );
  }
  if (process.env.NEXT_PUBLIC_NDT_ENABLED === "false")
    return <p>NDT 工作台已停用。</p>;
  if (params.get("project") && !project) return <ProjectRequired />;
  return (
    <main className={`${styles.workbench} ${chrome.layout}`}>
      <NdtConversation
        key={`${project?.project_id ?? ""}:${mode}:${session}`}
        project={project?.project_id ?? ""}
        mode={mode}
        initialThread={thread}
        renderHeader={renderHeader}
        renderSidePanel={renderSidePanel}
        canOpenDocument={closeDraft}
        canAutoOpenDocument={!activeDraft}
        openSavedDocument={openDraft}
      />
    </main>
  );
}
