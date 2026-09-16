"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { logout } from "@/features/auth/api";

import { ProjectRequired, useNdtWorkspace } from "./agentic-shell";
import { AnalysisList } from "./analysis-list";
import { Datasets } from "./datasets";
import { Deliverables } from "./deliverables";

import styles from "./agentic.module.css";
import controls from "./workbench.module.css";

export function NdtDataCenter() {
  const { user, project, href } = useNdtWorkspace();
  if (!project) return <ProjectRequired />;
  return (
    <main className={`${styles.page} ${controls.workbench}`}>
      <header className={styles.pageHeader}>
        <h1>数据报表中心</h1>
        <Link href={href("/workspace/ndt", { mode: "analysis" })}>
          进入数据分析对话
        </Link>
      </header>
      <section className={styles.pagePanel}>
        <Datasets
          key={project.project_id}
          owner={user.id}
          project={project.project_id}
        />
      </section>
      <section className={styles.pagePanel} aria-label="分析任务">
        <h2>分析任务</h2>
        <AnalysisList
          key={project.project_id}
          owner={user.id}
          project={project.project_id}
        />
      </section>
    </main>
  );
}

export function NdtDeliverablesCenter() {
  const { user, project, href } = useNdtWorkspace();
  const [kind, setKind] = useState<"plan" | "report">("report");
  if (!project) return <ProjectRequired />;
  return (
    <main className={`${styles.page} ${controls.workbench}`}>
      <header className={styles.pageHeader}>
        <h1>成果中心</h1>
        <Link href={href("/workspace/ndt", { mode: kind })}>
          与智能体编制{kind === "plan" ? "方案" : "报告"}
        </Link>
      </header>
      <div className={styles.tabs} aria-label="成果类型">
        <button aria-pressed={kind === "plan"} onClick={() => setKind("plan")}>
          检测方案
        </button>
        <button
          aria-pressed={kind === "report"}
          onClick={() => setKind("report")}
        >
          检测报告
        </button>
      </div>
      <section className={styles.pagePanel}>
        <Deliverables
          key={`${project.project_id}:${kind}`}
          owner={user.id}
          project={project.project_id}
          kind={kind}
          filterKind
        />
      </section>
    </main>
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
      <header className={styles.pageHeader}>
        <h1>个人中心</h1>
      </header>
      <section className={`${styles.pagePanel} ${styles.profile}`}>
        <div className={styles.avatar}>
          {user.email?.slice(0, 1).toUpperCase() ?? "用"}
        </div>
        <div>
          <h2>{user.email ?? "未绑定邮箱"}</h2>
          <p>{user.system_role === "admin" ? "系统管理员" : "普通用户"}</p>
        </div>
        <button
          className={styles.primaryButton}
          disabled={busy}
          onClick={() => void signOut()}
        >
          {busy ? "正在退出…" : "退出登录"}
        </button>
      </section>
      {error && (
        <p role="alert" className={styles.banner}>
          {error}
        </p>
      )}
    </main>
  );
}
