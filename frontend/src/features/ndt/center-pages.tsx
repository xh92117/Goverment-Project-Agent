"use client";

import { useQueryClient } from "@tanstack/react-query";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useRef, useState } from "react";

import { logout } from "@/features/auth/api";

import { useNdtWorkspace } from "./agentic-shell";
import type { NdtDeliverable, NdtProject } from "./api";
import { Deliverables, PublishedResults } from "./deliverables";
import { useNdtQuery } from "./hooks";
import { SoftwareWorkbench } from "./software-workbench";
import { ndtKey, projectPath } from "./workbench-api";

import styles from "./agentic.module.css";
import center from "./center-pages.module.css";
import deliverables from "./deliverables.module.css";
import controls from "./workbench.module.css";

function CenterProjectPicker({ canLeave }: { canLeave?: () => boolean } = {}) {
  const { user, project, createProject } = useNdtWorkspace();
  const pathname = usePathname();
  const router = useRouter();
  const projects = useNdtQuery<NdtProject[]>(
    ["ndt", user.id, "projects"],
    "/api/ndt/projects",
  );
  return (
    <div className={center.projectPicker}>
      <div className={controls.controlRow}>
        <label>
          <select
            aria-label="选择所属项目"
            value={project?.project_id ?? ""}
            disabled={projects.isPending}
            onChange={(event) => {
              if (canLeave?.() === false) return;
              const query = new URLSearchParams();
              if (event.target.value) query.set("project", event.target.value);
              router.push(`${pathname}${query.size ? `?${query}` : ""}`);
            }}
          >
            <option value="">
              {projects.isPending ? "正在读取项目…" : "请选择项目"}
            </option>
            {projects.data?.map((item) => (
              <option key={item.project_id} value={item.project_id}>
                {item.name}
              </option>
            ))}
          </select>
        </label>
        <button type="button" onClick={() => { if (canLeave?.() !== false) createProject(); }}>创建项目</button>
      </div>
      {projects.error && (
        <p role="alert">
          项目读取失败。
          <button onClick={() => void projects.refetch()}>重试</button>
        </p>
      )}
    </div>
  );
}

export function NdtDataCenter() {
  const { user, project } = useNdtWorkspace();
  return (
    <main className={`${styles.page} ${controls.workbench} ${center.stage}`}>
      <div className={`${center.inner} ${center.dataInner}`}>
        <h1 className={center.visuallyHidden}>数据分析中心</h1>
        {project ? (
          <SoftwareWorkbench
            key={`${user.id}:${project.project_id}`}
            owner={user.id}
            project={project.project_id}
            projectPicker={<CenterProjectPicker />}
          />
        ) : (
          <section className={center.surface}><CenterProjectPicker /></section>
        )}
      </div>
    </main>
  );
}

export function NdtDeliverablesCenter() {
  const { user, project } = useNdtWorkspace();
  return (
    <main className={`${styles.page} ${controls.workbench} ${center.stage}`}>
      <div className={`${center.inner} ${center.surface}`}>
        {project ? (
          <ProjectDeliverables key={`${user.id}:${project.project_id}`} owner={user.id} project={project.project_id} />
        ) : (
          <header className={center.header}><h1>成果中心</h1><CenterProjectPicker /></header>
        )}
      </div>
    </main>
  );
}

const deliverableKinds = [
  { id: "report", label: "检测报告" },
  { id: "plan", label: "检测方案" },
  { id: "result", label: "检测结果" },
] as const;

function ProjectDeliverables({ owner, project }: { owner: string; project: string }) {
  const canLeave = useRef<(() => boolean) | null>(null);
  const query = useSearchParams();
  const draftId = query.get("draft");
  const drafts = useNdtQuery<NdtDeliverable[]>([...ndtKey(owner, project), "deliverables"], `${projectPath(project)}/deliverables`);
  const requested = draftId ? drafts.data?.find((item) => item.deliverable_id === draftId && item.project_id === project) : undefined;
  const [tab, setTab] = useState<(typeof deliverableKinds)[number]["id"]>("report");
  const [selected, setSelected] = useState<string[]>([]);
  const [importResults, setImportResults] = useState<string[]>([]);
  const kind = requested?.kind ?? tab;
  function clearDraftLink() {
    if (!draftId) return;
    const next = new URLSearchParams(query);
    next.delete("draft");
    window.history.replaceState(null, "", `/workspace/ndt/deliverables${next.size ? `?${next}` : ""}`);
  }
  function selectTab(next: typeof tab) {
    if (next === kind || canLeave.current?.() === false) return;
    clearDraftLink();
    if (next !== "report") setImportResults([]);
    setTab(next);
  }
  return (
    <>
      <header className={center.header}>
        <h1>成果中心</h1>
        <CenterProjectPicker canLeave={() => canLeave.current?.() ?? true} />
      </header>
      <nav className={deliverables.tabs} aria-label="成果类型">
        {deliverableKinds.map((item) => (
          <button key={item.id} type="button" aria-pressed={kind === item.id} onClick={() => selectTab(item.id)}>{item.label}</button>
        ))}
      </nav>
      {draftId && drafts.isPending && <p role="status">正在定位成果正文…</p>}
      {draftId && drafts.data && !requested && <p role="alert">当前项目没有这份成果。</p>}
      <section className={deliverables.list}>
        {kind === "result" ? (
          <PublishedResults owner={owner} project={project} selected={selected} onSelect={setSelected} onCompose={(ids) => {
            setImportResults(ids);
            selectTab("report");
          }} />
        ) : (
          <Deliverables
            key={`${kind}:${requested?.deliverable_id ?? ""}`}
            owner={owner}
            project={project}
            kind={kind}
            openDraftId={requested?.deliverable_id}
            onCloseDraft={() => {
              setTab(kind);
              clearDraftLink();
            }}
            canLeave={canLeave}
            selectedResultIds={kind === "report" ? importResults : undefined}
            filterKind
          />
        )}
      </section>
    </>
  );
}

export function NdtProfile() {
  const { user } = useNdtWorkspace();
  const router = useRouter();
  const client = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function signOut() {
    setBusy(true);
    setError("");
    try {
      await logout();
      client.clear();
      router.replace("/login");
    } catch (caught) {
      setError(String(caught));
      setBusy(false);
    }
  }
  return (
    <main className={styles.page}>
      <section className={styles.profile} aria-labelledby="ndt-profile-title">
        <header className={styles.profileHeader}>
          <h1 id="ndt-profile-title">个人中心</h1>
        </header>
        <div className={styles.profileSummary}>
          <div className={styles.avatar} aria-hidden="true">
            {user.email?.slice(0, 1).toUpperCase() ?? "用"}
          </div>
          <div>
            <h2>{user.email ?? "未绑定邮箱"}</h2>
            <p>{user.system_role === "admin" ? "系统管理员" : "普通用户"}</p>
          </div>
        </div>
        {error && <p role="alert" className={styles.banner}>{error}</p>}
        <footer className={styles.profileActions}>
          <button
            type="button"
            className={styles.primaryButton}
            disabled={busy}
            onClick={() => void signOut()}
          >
            {busy ? "正在退出…" : "退出登录"}
          </button>
        </footer>
      </section>
    </main>
  );
}
