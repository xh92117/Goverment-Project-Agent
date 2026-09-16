"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  ChartNoAxesCombined,
  ChevronLeft,
  ChevronRight,
  FileText,
  Library,
  MessageSquare,
  Moon,
  Plus,
  Settings,
  ShieldCheck,
  Sun,
  UserRound,
  X,
} from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";

import type { User } from "@/features/auth/api";
import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import type { ThreadRecord } from "@/features/chat/api";
import { apiJson, jsonBody } from "@/shared/api/client";
import { WorkspaceShell } from "@/shared/layout/workspace-shell";
import { useThemeMode } from "@/shared/theme/use-theme";

import type { NdtProject } from "./api";
import { useNdtQuery, useNdtScope } from "./hooks";

import styles from "./agentic.module.css";

type Workspace = {
  user: User;
  project?: NdtProject;
  href: (path: string, extra?: Record<string, string>) => string;
  newChat: () => void;
  createProject: () => void;
};
const Context = createContext<Workspace | null>(null);
export function useNdtWorkspace() {
  const value = useContext(Context);
  if (!value) throw new Error("NDT workspace is required");
  return value;
}

export function AgenticWorkspaceShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const auth = useQuery({
    queryKey: AUTH_STATE_QUERY_KEY,
    queryFn: probeAuthState,
    staleTime: 60_000,
  });
  const enabled = process.env.NEXT_PUBLIC_NDT_ENABLED !== "false";
  const isNdt =
    pathname.startsWith("/workspace/ndt") ||
    (enabled &&
      (pathname.startsWith("/workspace/knowledge") ||
        pathname.startsWith("/workspace/settings")));
  if (!isNdt) return <WorkspaceShell>{children}</WorkspaceShell>;
  if (auth.data?.kind !== "authenticated")
    return <p role="status">请使用有效账号登录后打开 NDT 工作台。</p>;
  return (
    <AccountShell key={auth.data.user.id} user={auth.data.user}>
      {children}
    </AccountShell>
  );
}

function AccountShell({ user, children }: { user: User; children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const client = useQueryClient();
  const { theme, toggleTheme } = useThemeMode();
  const [collapsed, setCollapsed] = useState(false);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const signal = useNdtScope(user.id, "projects");
  const projects = useNdtQuery<NdtProject[]>(
    ["ndt", user.id, "projects"],
    "/api/ndt/projects",
  );
  const projectId =
    params.get("project") ?? projects.data?.[0]?.project_id ?? "";
  const project = projects.data?.find((item) => item.project_id === projectId);
  const threads = useQuery({
    queryKey: ["ndt", user.id, projectId, "recent-threads"],
    queryFn: ({ signal }) =>
      apiJson<ThreadRecord[]>("/api/threads/search", {
        method: "POST",
        signal,
        body: jsonBody({
          limit: 10,
          offset: 0,
          metadata: { project_id: projectId, source: "ndt-workbench" },
        }),
      }),
    enabled: !!project,
    retry: false,
  });
  useEffect(
    () => () => {
      void client.cancelQueries({ queryKey: ["ndt", user.id] });
      client.removeQueries({ queryKey: ["ndt", user.id] });
    },
    [client, user.id],
  );

  function href(path: string, extra: Record<string, string> = {}) {
    const query = new URLSearchParams({
      ...(project ? { project: project.project_id } : {}),
      ...extra,
    });
    return `${path}${query.size ? `?${query}` : ""}`;
  }
  function newChat() {
    router.push(href("/workspace/ndt", { session: crypto.randomUUID() }));
  }
  async function createProject() {
    const current = signal();
    setBusy(true);
    setError("");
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
      dialog.current?.close();
      setName("");
      router.push(
        `/workspace/ndt?project=${encodeURIComponent(result.project_id)}`,
      );
    } catch (caught) {
      if (!current.aborted) setError(String(caught));
    } finally {
      if (!current.aborted) setBusy(false);
    }
  }
  const entries = [
    { path: "/workspace/ndt", label: "智能体工作台", icon: Bot },
    {
      path: "/workspace/ndt/data",
      label: "数据报表中心",
      icon: ChartNoAxesCombined,
    },
    { path: "/workspace/ndt/deliverables", label: "成果中心", icon: FileText },
    { path: "/workspace/knowledge", label: "知识库系统", icon: Library },
  ];
  return (
    <Context.Provider
      value={{
        user,
        project,
        href,
        newChat,
        createProject: () => dialog.current?.showModal(),
      }}
    >
      <div className={styles.shell}>
        <header className={styles.topbar}>
          <Link href={href("/workspace/ndt")} className={styles.brand}>
            <ShieldCheck size={25} />
            <strong>工程结构无损检测大模型</strong>
          </Link>
          <div className={styles.projectPicker}>
            <select
              aria-label="当前项目"
              value={project?.project_id ?? ""}
              disabled={projects.isPending}
              onChange={(e) =>
                router.push(
                  `${pathname}?project=${encodeURIComponent(e.target.value)}`,
                )
              }
            >
              <option value="" disabled>
                {projects.isPending ? "正在读取项目…" : "选择检测项目"}
              </option>
              {projects.data?.map((p) => (
                <option key={p.project_id} value={p.project_id}>
                  {p.name}
                </option>
              ))}
            </select>
            <button
              aria-label="创建项目"
              title="创建项目"
              onClick={() => dialog.current?.showModal()}
            >
              <Plus size={17} />
            </button>
          </div>
          <button
            className={styles.iconButton}
            aria-label="切换明暗主题"
            title="切换明暗主题"
            onClick={toggleTheme}
          >
            {theme === "dark" ? <Sun size={18} /> : <Moon size={18} />}
          </button>
          <Link
            className={styles.avatar}
            href={href("/workspace/ndt/profile")}
            aria-label="个人中心"
          >
            {user.email?.slice(0, 1).toUpperCase() ?? <UserRound size={18} />}
          </Link>
        </header>
        <div className={styles.body}>
          <aside
            className={`${styles.sidebar} ${collapsed ? styles.collapsed : ""}`}
          >
            <div className={styles.collapseRow}>
              <button
                className={styles.iconButton}
                onClick={() => setCollapsed(!collapsed)}
                aria-label={collapsed ? "展开导航" : "收起导航"}
                aria-expanded={!collapsed}
              >
                {collapsed ? (
                  <ChevronRight size={17} />
                ) : (
                  <ChevronLeft size={17} />
                )}
              </button>
            </div>
            <nav aria-label="主导航">
              {entries.map(({ path, label, icon: Icon }) => (
                <Link
                  key={path}
                  href={href(path)}
                  title={collapsed ? label : undefined}
                  aria-label={label}
                  aria-current={pathname === path ? "page" : undefined}
                  className={styles.navItem}
                >
                  <Icon size={19} />
                  <span>{label}</span>
                </Link>
              ))}
            </nav>
            <div className={styles.recent}>
              <button
                className={styles.navItem}
                onClick={newChat}
                title={collapsed ? "新建对话" : undefined}
                aria-label="新建对话"
              >
                <Plus size={19} />
                <span>新建对话</span>
              </button>
              {!collapsed && (
                <small className={styles.sectionLabel}>最近对话</small>
              )}
              {threads.data?.map((item) => {
                const title =
                  typeof item.metadata?.title === "string"
                    ? item.metadata.title
                    : "未命名对话";
                return (
                  <Link
                    key={item.thread_id}
                    className={styles.navItem}
                    href={href("/workspace/ndt", {
                      thread: item.thread_id,
                      session: item.thread_id,
                      mode:
                        typeof item.metadata?.ndt_mode === "string"
                          ? item.metadata.ndt_mode
                          : "qa",
                    })}
                    title={title}
                    aria-label={title}
                    aria-current={
                      params.get("thread") === item.thread_id
                        ? "page"
                        : undefined
                    }
                  >
                    <MessageSquare size={16} />
                    <span>{title}</span>
                  </Link>
                );
              })}
              {!collapsed && threads.isPending && project && (
                <p className={styles.sidebarNote}>正在读取…</p>
              )}
              {!collapsed && threads.data?.length === 0 && (
                <p className={styles.sidebarNote}>暂无对话</p>
              )}
              {threads.error && (
                <button
                  className={styles.navItem}
                  aria-label="重新读取最近对话"
                  onClick={() => void threads.refetch()}
                >
                  <MessageSquare size={16} />
                  <span>读取失败，重试</span>
                </button>
              )}
            </div>
            <nav className={styles.sidebarFooter} aria-label="账号与设置">
              <Link
                href={href("/workspace/settings")}
                className={styles.navItem}
                aria-label="设置"
                aria-current={
                  pathname === "/workspace/settings" ? "page" : undefined
                }
              >
                <Settings size={19} />
                <span>设置</span>
              </Link>
              <Link
                href={href("/workspace/ndt/profile")}
                className={styles.navItem}
                aria-label="个人中心"
                aria-current={
                  pathname === "/workspace/ndt/profile" ? "page" : undefined
                }
              >
                <UserRound size={19} />
                <span>个人中心</span>
              </Link>
            </nav>
          </aside>
          <div className={styles.content}>
            {projects.error ? (
              <div role="alert" className={styles.banner}>
                项目读取失败：{String(projects.error)}{" "}
                <button onClick={() => void projects.refetch()}>重试</button>
              </div>
            ) : null}
            {children}
          </div>
        </div>
        <dialog
          ref={dialog}
          className={styles.dialog}
          onCancel={(e) => {
            if (busy) e.preventDefault();
          }}
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void createProject();
            }}
          >
            <header>
              <h2>创建检测项目</h2>
              <button
                type="button"
                aria-label="关闭"
                disabled={busy}
                onClick={() => dialog.current?.close()}
              >
                <X size={18} />
              </button>
            </header>
            <label>
              新项目名称
              <input
                autoComplete="off"
                value={name}
                maxLength={200}
                onChange={(e) => setName(e.target.value)}
                required
              />
            </label>
            <p>对话、检测数据和成果将归入此项目。</p>
            {error && <p role="alert">{error}</p>}
            <button
              className={styles.primaryButton}
              disabled={busy || !name.trim()}
            >
              {busy ? "创建中…" : "创建项目"}
            </button>
          </form>
        </dialog>
      </div>
    </Context.Provider>
  );
}

export function ProjectRequired() {
  const { createProject } = useNdtWorkspace();
  return (
    <div className={styles.empty}>
      <ShieldCheck size={40} />
      <h1>选择一个检测项目</h1>
      <p>请在顶部选择项目，或创建项目开始工作。</p>
      <button className={styles.primaryButton} onClick={createProject}>
        创建项目
      </button>
    </div>
  );
}
