"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  ChartNoAxesCombined,
  ChevronLeft,
  ChevronRight,
  FileText,
  Folder,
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
import dynamic from "next/dynamic";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";

import type { User } from "@/features/auth/api";
import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import type { ThreadRecord } from "@/features/chat/api";
import { apiJson, jsonBody } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";
import { useThemeMode } from "@/shared/theme/use-theme";

import type { NdtProject } from "./api";
import { NotificationPermissionButton } from "./approval-notifications";
import { useNdtQuery, useNdtScope } from "./hooks";
import { PanelResizeHandle } from "./panel-resize-handle";
import { ResourceActions } from "./resource-actions";

import styles from "./agentic.module.css";

const WorkspaceShell = dynamic(() =>
  import("@/legacy/declaration/workspace-shell").then(
    (module) => module.WorkspaceShell,
  ),
);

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
  const router = useRouter();
  const legacyBlocked =
    process.env.NEXT_PUBLIC_NDT_LEGACY_ENABLED !== "true" &&
    /^\/workspace\/(chat|drafts|projects)(\/|$)/.test(pathname);
  useEffect(() => {
    if (legacyBlocked) router.replace("/workspace/ndt");
  }, [legacyBlocked, router]);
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
  if (legacyBlocked) return <p role="status">正在打开 NDT 工作台…</p>;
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
  const [sidebarWidth, setSidebarWidth] = useState(256);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const chatDialog = useRef<HTMLDialogElement>(null);
  const [chatProject, setChatProject] = useState("");
  function chooseChat(scope: string) {
    setChatProject(scope);
    chatDialog.current?.showModal();
  }
  const projectRequest = useRef<{ name: string; key: string } | null>(null);
  const signal = useNdtScope(user.id, "projects");
  const projects = useNdtQuery<NdtProject[]>(
    ["ndt", user.id, "projects"],
    "/api/ndt/projects",
  );
  const projectId = params.get("project") ?? "";
  const project = projects.data?.find((item) => item.project_id === projectId);
  const [expandedProjects, setExpandedProjects] = useState<Set<string>>(
    new Set(),
  );
  useEffect(() => {
    if (projectId)
      setExpandedProjects((items) => new Set([...items, projectId]));
  }, [projectId]);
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
  function startChat(scope: string) {
    const query = new URLSearchParams({
      session: createId(),
      mode: "general",
    });
    if (scope) query.set("project", scope);
    const destination = `/workspace/ndt?${query}`;
    if (pathname === "/workspace/ndt")
      window.history.pushState(null, "", destination);
    else router.push(destination);
  }
  function newChat() {
    chooseChat(projectId);
  }
  async function createProject() {
    if (busy) return;
    const current = signal();
    if (current.aborted) return;
    const projectName = name.trim();
    if (projectRequest.current?.name !== projectName)
      projectRequest.current = { name: projectName, key: createId() };
    setBusy(true);
    setError("");
    try {
      const result = await apiJson<NdtProject>("/api/ndt/projects", {
        method: "POST",
        signal: current,
        headers: { "Idempotency-Key": projectRequest.current.key },
        body: jsonBody({
          name: projectName,
          metadata: { schema_version: "1.0.0", method: "impact_echo" },
        }),
      });
      if (current.aborted) return;
      projectRequest.current = null;
      await projects.refetch();
      if (current.aborted) return;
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
      label: "数据分析中心",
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
            style={collapsed ? undefined : { "--sidebar-width": `${sidebarWidth}px` } as CSSProperties}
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
                aria-label="新建对话"
                title="新建独立对话"
                onClick={() => chooseChat("")}
              >
                <Plus size={19} />
                <span>新建对话</span>
              </button>
              <div className={styles.sectionHeading}>
                {!collapsed && <span>项目</span>}
                <button
                  className={styles.iconButton}
                  aria-label="创建项目"
                  title="创建项目"
                  onClick={() => dialog.current?.showModal()}
                >
                  <Plus size={16} />
                </button>
              </div>
              {projects.isPending && !collapsed && (
                <p className={styles.sidebarNote}>正在读取项目…</p>
              )}
              {projects.data?.map((item) => {
                const open = expandedProjects.has(item.project_id);
                return (
                  <section
                    key={item.project_id}
                    aria-label={`项目：${item.name}`}
                  >
                    <div className={styles.projectRow}>
                      {!collapsed && (
                        <button
                          className={styles.iconButton}
                          aria-label={`${open ? "收起" : "展开"}项目：${item.name}`}
                          aria-expanded={open}
                          onClick={() =>
                            setExpandedProjects((items) => {
                              const next = new Set(items);
                              if (open) next.delete(item.project_id);
                              else next.add(item.project_id);
                              return next;
                            })
                          }
                        >
                          <ChevronRight
                            size={14}
                            className={
                              open ? styles.expandedChevron : undefined
                            }
                          />
                        </button>
                      )}
                      <Link
                        className={styles.navItem}
                        title={item.name}
                        aria-label={item.name}
                        aria-current={
                          projectId === item.project_id ? "page" : undefined
                        }
                        href={`${pathname}?project=${encodeURIComponent(item.project_id)}`}
                      >
                        <Folder size={17} />
                        <span>{item.name}</span>
                      </Link>
                      {!collapsed && (
                        <ResourceActions
                          title={item.name}
                          path={`/api/ndt/projects/${encodeURIComponent(item.project_id)}`}
                          version={item.version}
                          kind="project"
                          owner={user.id}
                          onDeleted={() => {
                            const current = new URL(window.location.href);
                            if (current.searchParams.get("project") === item.project_id) {
                              if (current.pathname === "/workspace/ndt")
                                window.history.replaceState(null, "", "/workspace/ndt");
                              else router.replace("/workspace/ndt");
                            }
                          }}
                        />
                      )}
                    </div>
                    {open && !collapsed && (
                      <div className={styles.projectThreads}>
                        <SidebarThreads
                          owner={user.id}
                          projectId={item.project_id}
                        />
                      </div>
                    )}
                  </section>
                );
              })}
              {!collapsed && (
                <>
                  <div className={styles.sectionHeading}>
                    <span>独立对话</span>
                  </div>
                  <SidebarThreads owner={user.id} projectId="" />
                </>
              )}
            </div>
            <nav className={styles.sidebarFooter} aria-label="账号与设置">
              <NotificationPermissionButton className={styles.navItem} />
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
              <button
                className={styles.navItem}
                aria-label="切换明暗主题"
                title="切换明暗主题"
                onClick={toggleTheme}
              >
                {theme === "dark" ? <Sun size={19} /> : <Moon size={19} />}
                <span>
                  {theme === "dark" ? "切换浅色模式" : "切换深色模式"}
                </span>
              </button>
            </nav>
            {!collapsed && <PanelResizeHandle side="left" width={sidebarWidth} onResize={setSidebarWidth} />}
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
        <dialog ref={chatDialog} className={styles.dialog}>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              chatDialog.current?.close();
              startChat(chatProject);
            }}
          >
            <header>
              <h2>新建对话</h2>
              <button
                type="button"
                aria-label="关闭新建对话"
                onClick={() => chatDialog.current?.close()}
              >
                <X size={18} />
              </button>
            </header>
            <label>
              所属项目
              <select
                aria-label="对话所属项目"
                value={chatProject}
                onChange={(e) => setChatProject(e.target.value)}
              >
                <option value="">不选择项目（独立对话）</option>
                {projects.data?.map((item) => (
                  <option key={item.project_id} value={item.project_id}>
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
            <button className={styles.primaryButton} type="submit">
              开始对话
            </button>
          </form>
        </dialog>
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
      <p>请在左侧选择项目，或创建项目开始工作。</p>
      <button className={styles.primaryButton} onClick={createProject}>
        创建项目
      </button>
    </div>
  );
}

function SidebarThreads({
  owner,
  projectId,
}: {
  owner: string;
  projectId: string;
}) {
  const params = useSearchParams();
  const router = useRouter();
  const [page, setPage] = useState(0);
  const threads = useQuery({
    queryKey: ["ndt", owner, projectId, "recent-threads", page],
    queryFn: ({ signal }) =>
      apiJson<ThreadRecord[]>("/api/threads/search", {
        method: "POST",
        signal,
        body: jsonBody({
          limit: 10,
          offset: page * 10,
          metadata: { project_id: projectId, source: "ndt-workbench" },
        }),
      }),
    retry: false,
  });
  return (
    <>
      {threads.data?.map((item) => {
        const title =
          typeof item.metadata?.title === "string"
            ? item.metadata.title
            : "未命名对话";
        const query = new URLSearchParams({
          thread: item.thread_id,
          session: item.thread_id,
          mode:
            typeof item.metadata?.ndt_mode === "string"
              ? item.metadata.ndt_mode
              : "qa",
        });
        if (projectId) query.set("project", projectId);
        return (
          <div key={item.thread_id} className={styles.threadRow}>
            <Link
              key={item.thread_id}
              className={styles.navItem}
              title={title}
              aria-label={title}
              aria-current={
                params.get("thread") === item.thread_id ? "page" : undefined
              }
              href={`/workspace/ndt?${query}`}
            >
              <MessageSquare size={16} />
              <span>{title}</span>
            </Link>
            <ResourceActions
              title={title}
              path={`/api/threads/${encodeURIComponent(item.thread_id)}`}
              kind="thread"
              owner={owner}
              onDeleted={() => {
                const current = new URL(window.location.href);
                if (current.searchParams.get("thread") !== item.thread_id) return;
                const destination = `/workspace/ndt${projectId ? `?project=${encodeURIComponent(projectId)}` : ""}`;
                if (current.pathname === "/workspace/ndt")
                  window.history.replaceState(null, "", destination);
                else router.replace(destination);
              }}
            />
          </div>
        );
      })}
      {threads.isPending && <p className={styles.sidebarNote}>正在读取…</p>}
      {threads.data?.length === 0 && (
        <p className={styles.sidebarNote}>暂无对话</p>
      )}
      {(page > 0 || threads.data?.length === 10) && (
        <div className={styles.historyPager}>
          <button
            disabled={!page || threads.isFetching}
            onClick={() => setPage(page - 1)}
          >
            较新对话
          </button>
          <button
            disabled={threads.data?.length !== 10 || threads.isFetching}
            onClick={() => setPage(page + 1)}
          >
            更早对话
          </button>
        </div>
      )}
      {threads.error && (
        <button
          className={styles.navItem}
          onClick={() => void threads.refetch()}
        >
          读取失败，重试
        </button>
      )}
    </>
  );
}
