"use client";

import { ChevronLeft, ChevronRight, FileText } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useState, type CSSProperties } from "react";

import { ProjectRequired, useNdtWorkspace } from "./agentic-shell";
import { NdtConversation } from "./conversation";
import { Deliverables } from "./deliverables";
import { PanelResizeHandle } from "./panel-resize-handle";

import styles from "./agentic.module.css";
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
  const { user, project } = useNdtWorkspace();
  const params = useSearchParams();
  const requestedMode =
    params.get("mode") ?? (params.get("thread") ? "qa" : "general");
  const mode: NdtMode = Object.hasOwn(modes, requestedMode)
    ? (requestedMode as NdtMode)
    : "general";
  const [panelOpen, setPanelOpen] = useState(true);
  const [panelWidth, setPanelWidth] = useState(380);
  if (process.env.NEXT_PUBLIC_NDT_ENABLED === "false")
    return <p>NDT 工作台已停用。</p>;
  if (params.get("project") && !project) return <ProjectRequired />;
  return (
    <main className={styles.workbench}>
      <NdtConversation
        key={`${project?.project_id ?? ""}:${mode}:${params.get("session") ?? ""}`}
        project={project?.project_id ?? ""}
        mode={mode}
        initialThread={params.get("thread") ?? ""}
      />
      {project &&
        params.get("thread") &&
        (panelOpen ? (
          <aside className={styles.artifacts} aria-label="产物面板" style={{ "--artifact-width": `${panelWidth}px` } as CSSProperties}>
            <PanelResizeHandle side="right" width={panelWidth} onResize={setPanelWidth} />
            <header className={styles.artifactHeader}>
              <FileText size={17} />
              <span>产物面板</span>
              <button
                className={styles.iconButton}
                onClick={() => setPanelOpen(false)}
                aria-label="收起产物面板"
              >
                <ChevronRight size={17} />
              </button>
            </header>
            <div className={`${controls.workbench} ${styles.artifactContent}`}>
              <Deliverables
                key={`${project?.project_id ?? ""}:${mode}`}
                owner={user.id}
                project={project?.project_id ?? ""}
                kind={mode === "plan" ? "plan" : "report"}
              />
            </div>
          </aside>
        ) : (
          <aside className={styles.artifactCollapsed}>
            <button
              onClick={() => setPanelOpen(true)}
              aria-label="展开产物面板"
            >
              <ChevronLeft size={17} />
              <span>产物面板</span>
            </button>
          </aside>
        ))}
    </main>
  );
}
