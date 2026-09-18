"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { logout } from "@/features/auth/api";

import { useNdtWorkspace } from "./agentic-shell";
import { AnalysisList } from "./analysis-list";
import type { NdtProject } from "./api";
import { Datasets } from "./datasets";
import { Deliverables } from "./deliverables";
import { useNdtQuery } from "./hooks";
import { SoftwareWorkbench } from "./software-workbench";

import styles from "./agentic.module.css";
import controls from "./workbench.module.css";

function CenterProjectPicker() {
  const { user, project, createProject } = useNdtWorkspace();
  const pathname = usePathname();
  const projects = useNdtQuery<NdtProject[]>(
    ["ndt", user.id, "projects"],
    "/api/ndt/projects",
  );
  return (
    <div className={styles.centerProjectPicker}>
      <label>
        所属项目
        <select
          aria-label="选择所属项目"
          value={project?.project_id ?? ""}
          disabled={projects.isPending}
          onChange={(event) => {
            const query = new URLSearchParams();
            if (event.target.value) query.set("project", event.target.value);
            window.history.pushState(
              null,
              "",
              `${pathname}${query.size ? `?${query}` : ""}`,
            );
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
      <button onClick={createProject}>创建项目</button>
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
  const { user, project, href } = useNdtWorkspace();
  return (
    <main className={`${styles.page} ${controls.workbench}`}>
      <header className={styles.pageHeader}>
        <h1>数据分析中心</h1>
        {project && (
          <Link href={href("/workspace/ndt", { mode: "analysis" })}>
            进入数据分析对话
          </Link>
        )}
      </header>
      <CenterProjectPicker />
      {project ? (
        <DataCenterPanels
          key={`${user.id}:${project.project_id}`}
          owner={user.id}
          project={project.project_id}
        />
      ) : null}
    </main>
  );
}

function DataCenterPanels({
  owner,
  project,
}: {
  owner: string;
  project: string;
}) {
  const [view, setView] = useState("software");
  useEffect(() => {
    const sync = () =>
      setView(
        window.location.hash === "#analysis-tasks"
          ? "results"
          : window.location.hash === "#datasets"
            ? "datasets"
            : "software",
      );
    sync();
    window.addEventListener("hashchange", sync);
    window.addEventListener("popstate", sync);
    return () => {
      window.removeEventListener("hashchange", sync);
      window.removeEventListener("popstate", sync);
    };
  }, []);
  function switchView(next: string) {
    setView(next);
    window.history.replaceState(
      null,
      "",
      `${window.location.pathname}${window.location.search}#${next === "results" ? "analysis-tasks" : next}`,
    );
  }
  return (
    <>
      <div className={styles.tabs} aria-label="数据分析功能">
        {[
          ["datasets", "检测数据"],
          ["software", "软件操作"],
          ["results", "运行结果"],
        ].map(([id, label]) => (
          <button
            key={id}
            aria-pressed={view === id}
            aria-controls={`data-center-${id}`}
            onClick={() => switchView(id!)}
          >
            {label}
          </button>
        ))}
      </div>
      <section
        id="data-center-software"
        hidden={view !== "software"}
        className={styles.pagePanel}
      >
        <SoftwareWorkbench
          owner={owner}
          project={project}
          onViewResults={() => switchView("results")}
        />
      </section>
      <section
        id="data-center-results"
        hidden={view !== "results"}
        className={styles.pagePanel}
        aria-label="运行结果"
      >
        <h2>运行结果</h2>
        {view === "results" && <AnalysisList owner={owner} project={project} />}
      </section>
      <section
        id="data-center-datasets"
        hidden={view !== "datasets"}
        className={styles.pagePanel}
      >
        {view === "datasets" && <Datasets owner={owner} project={project} />}
      </section>
    </>
  );
}

export function NdtDeliverablesCenter() {
  const { user, project, href } = useNdtWorkspace();
  const [kind, setKind] = useState<"plan" | "report">("report");
  return (
    <main className={`${styles.page} ${controls.workbench}`}>
      <header className={styles.pageHeader}>
        <h1>成果中心</h1>
        {project && (
          <Link href={href("/workspace/ndt", { mode: kind })}>
            与智能体编制{kind === "plan" ? "方案" : "报告"}
          </Link>
        )}
      </header>
      <CenterProjectPicker />
      {project ? (
        <>
          <div className={styles.tabs} aria-label="成果类型">
            <button
              aria-pressed={kind === "plan"}
              onClick={() => setKind("plan")}
            >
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
        </>
      ) : null}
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
