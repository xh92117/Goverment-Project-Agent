"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useEffect, useState } from "react";

import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import { apiJson, jsonBody } from "@/shared/api/client";

import { AnalysisList } from "./analysis-list";
import type { NdtProject } from "./api";
import { NdtConversation } from "./conversation";
import { Datasets } from "./datasets";
import { Deliverables } from "./deliverables";
import { useNdtQuery, useNdtScope } from "./hooks";

import styles from "./workbench.module.css";

export const modes = {
  qa: "标准问答",
  plan: "检测方案",
  analysis: "数据分析",
  report: "检测报告",
} as const;
export type NdtMode = keyof typeof modes;

export function NdtWorkbench() {
  const auth = useQuery({
    queryKey: AUTH_STATE_QUERY_KEY,
    queryFn: probeAuthState,
    staleTime: 0,
  });
  if (process.env.NEXT_PUBLIC_NDT_ENABLED === "false")
    return <p>NDT 工作台已停用。</p>;
  if (auth.data?.kind !== "authenticated")
    return <p role="status">请使用有效账号登录后打开 NDT 工作台。</p>;
  return <AccountWorkbench key={auth.data.user.id} owner={auth.data.user.id} />;
}

function AccountWorkbench({ owner }: { owner: string }) {
  const client = useQueryClient();
  const projects = useNdtQuery<NdtProject[]>(
    ["ndt", owner, "projects"],
    "/api/ndt/projects",
  );
  const [projectId, setProjectId] = useState("");
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const signal = useNdtScope(owner, "projects");
  useEffect(
    () => () => {
      void client.cancelQueries({ queryKey: ["ndt", owner] });
      client.removeQueries({ queryKey: ["ndt", owner] });
    },
    [client, owner],
  );
  const project = projects.data?.find((item) => item.project_id === projectId);
  async function create() {
    setBusy(true);
    setError("");
    const current = signal();
    try {
      const result = await apiJson<NdtProject>("/api/ndt/projects", {
        method: "POST",
        signal: current,
        headers: { "Idempotency-Key": crypto.randomUUID() },
        body: jsonBody({
          name: name.trim(),
          metadata: { schema_version: "1.0.0", method: "impact_echo" },
        }),
      });
      if (current.aborted) return;
      await projects.refetch();
      setProjectId(result.project_id);
      setName("");
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  return (
    <main className={styles.workbench}>
      <header className={styles.header}>
        <h1>NDT 工作台</h1>
        <Link href="/workspace/knowledge">标准知识库</Link>
        <Link href="/workspace/settings">设置</Link>
      </header>
      <div className={styles.projectBar}>
        <label>
          当前项目
          <select
            value={project?.project_id ?? ""}
            onChange={(e) => setProjectId(e.target.value)}
          >
            <option value="">选择冲击回波项目</option>
            {projects.data?.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void create();
          }}
        >
          <label>
            新项目名称
            <input
              value={name}
              maxLength={200}
              onChange={(e) => setName(e.target.value)}
              required
            />
          </label>
          <button disabled={busy || !name.trim()}>
            {busy ? "创建中…" : "创建项目"}
          </button>
        </form>
      </div>
      {projects.isPending && <p role="status">正在读取项目…</p>}
      {(error || projects.error) && (
        <p role="alert">
          {error || String(projects.error)}{" "}
          <button onClick={() => void projects.refetch()}>重新读取</button>
        </p>
      )}
      {project ? (
        <ProjectWorkbench
          key={project.project_id}
          owner={owner}
          project={project}
        />
      ) : (
        <div className={styles.empty}>
          <h2>先选择一个检测项目</h2>
          <p>问答、方案、分析任务与报告都将绑定到此项目。</p>
        </div>
      )}
    </main>
  );
}

function ProjectWorkbench({
  owner,
  project,
}: {
  owner: string;
  project: NdtProject;
}) {
  const [mode, setMode] = useState<NdtMode>("qa");
  useNdtScope(owner, project.project_id);
  return (
    <>
      <nav className={styles.modes} aria-label="工作模式">
        {Object.entries(modes).map(([key, label]) => (
          <button
            key={key}
            aria-pressed={mode === key}
            onClick={() => setMode(key as NdtMode)}
          >
            {label}
          </button>
        ))}
      </nav>
      <div className={styles.columns}>
        <section className={styles.primary} aria-label={modes[mode]}>
          <h2>{modes[mode]}</h2>
          {mode === "analysis" ? (
            <>
              <Datasets owner={owner} project={project.project_id} />
              <AnalysisList owner={owner} project={project.project_id} />
            </>
          ) : null}
          <NdtConversation
            key={mode}
            project={project.project_id}
            mode={mode}
          />
        </section>
        <aside className={styles.results} aria-label="成果中心">
          <h2>成果中心</h2>
          <Deliverables
            key={mode}
            owner={owner}
            project={project.project_id}
            kind={mode === "plan" ? "plan" : "report"}
          />
          <details>
            <summary>分析任务、结果与图表</summary>
            {mode !== "analysis" && (
              <AnalysisList owner={owner} project={project.project_id} />
            )}
            <p>结果与图表待检测软件完成联调后提供。</p>
          </details>
        </aside>
      </div>
    </>
  );
}
