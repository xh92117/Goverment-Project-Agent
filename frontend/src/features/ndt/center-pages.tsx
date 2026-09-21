"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useState } from "react";

import { logout } from "@/features/auth/api";

import { useNdtWorkspace } from "./agentic-shell";
import type { NdtProject } from "./api";
import { Deliverables, PublishedResults } from "./deliverables";
import { useNdtQuery } from "./hooks";
import { SoftwareWorkbench } from "./software-workbench";

import styles from "./agentic.module.css";
import controls from "./workbench.module.css";

function CenterProjectPicker() {
  const { user, project, createProject } = useNdtWorkspace();
  const pathname = usePathname();
  const router = useRouter();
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
        <section className={styles.pagePanel}>
          <SoftwareWorkbench
            key={`${user.id}:${project.project_id}`}
            owner={user.id}
            project={project.project_id}
          />
        </section>
      ) : null}
    </main>
  );
}

export function NdtDeliverablesCenter() {
  const { user, project, href } = useNdtWorkspace();
  const [kind, setKind] = useState<"plan" | "report" | "result">("report");
  return (
    <main className={`${styles.page} ${controls.workbench}`}>
      <header className={styles.pageHeader}>
        <h1>成果中心</h1>
        {project && kind !== "result" && (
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
            <button
              aria-pressed={kind === "result"}
              onClick={() => setKind("result")}
            >
              检测结果
            </button>
          </div>
          <section className={styles.pagePanel}>
            {kind === "result" ? (
              <PublishedResults owner={user.id} project={project.project_id} />
            ) : (
              <Deliverables
                key={`${project.project_id}:${kind}`}
                owner={user.id}
                project={project.project_id}
                kind={kind}
                filterKind
              />
            )}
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
