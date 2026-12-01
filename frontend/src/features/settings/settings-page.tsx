"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BotIcon,
  CheckCircle2Icon,
  FileTextIcon,
  HardDriveIcon,
  Loader2Icon,
  PlugIcon,
  PlusIcon,
  RefreshCwIcon,
  SaveIcon,
  Settings2Icon,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import {
  createManagedModel,
  createMemoryFact,
  listAgents,
  loadPdfParserConfig,
  loadRuntimePathConfig,
  loadNdtConfiguration,
  loadManagedModels,
  loadMcpConfig,
  loadMemory,
  loadMemoryConfig,
  loadSkills,
  restartChannel,
  saveMcpConfig,
  setSkillEnabled,
  testModel,
  updatePdfParserConfig,
  updateRuntimePathConfig,
  updateMemoryConfig,
  uploadSkill,
  listChannels,
} from "@/features/settings/api";
import type {
  ManagedModelCreateRequest,
  MCPConfig,
  PdfParserConfig,
  PdfParserConfigUpdate,
  RuntimePathConfigUpdate,
} from "@/features/settings/api";
import { EmbeddingSettings } from "@/features/settings/embedding-settings";
import { MemoryEngineering } from "@/features/settings/memory-engineering";
import { modelProviderOptions } from "@/features/settings/model-providers";
import { apiJson } from "@/shared/api/client";

import styles from "./settings-page.module.css";

type SettingsTab =
  | "providers"
  | "storage"
  | "skills"
  | "pdf"
  | "mcp"
  | "memory";

const tabs: Array<{
  id: SettingsTab;
  label: string;
  icon: typeof Settings2Icon;
  adminOnly?: boolean;
}> = [
  { id: "providers", label: "模型供应商", icon: BotIcon, adminOnly: true },
  { id: "skills", label: "智能体技能", icon: Settings2Icon },
  { id: "storage", label: "存储目录", icon: HardDriveIcon },
  { id: "pdf", label: "PDF 解析", icon: FileTextIcon, adminOnly: true },
  { id: "mcp", label: "MCP 接入", icon: PlugIcon, adminOnly: true },
  { id: "memory", label: "记忆与通道", icon: CheckCircle2Icon },
];

const emptyModel: ManagedModelCreateRequest = {
  model_name: "",
  provider: "",
  url: "",
  api_key: "",
};

const defaultPdfParserForm: PdfParserConfigUpdate = {
  api_token: "",
  clear_token: false,
  api_base_url: "https://mineru.net",
  model_version: "vlm",
  language: "ch",
  timeout_seconds: 60,
  poll_interval_seconds: 5,
  max_wait_seconds: 900,
  pdf_converter: "auto",
};

function optionalTrim(value: string | undefined) {
  const trimmed = value?.trim();
  if (!trimmed) return undefined;
  return trimmed;
}

function pdfParserFormFromConfig(
  config: PdfParserConfig,
): PdfParserConfigUpdate {
  return {
    api_token: "",
    clear_token: false,
    api_base_url: config.api_base_url,
    model_version: config.model_version,
    language: config.language,
    timeout_seconds: config.timeout_seconds,
    poll_interval_seconds: config.poll_interval_seconds,
    max_wait_seconds: config.max_wait_seconds,
    pdf_converter: config.pdf_converter,
  };
}

export function SettingsPage() {
  const auth = useQuery({ queryKey: AUTH_STATE_QUERY_KEY, queryFn: probeAuthState, retry: false });
  if (auth.isPending) return <p role="status">正在读取账号…</p>;
  if (auth.error) return <p role="alert">账号信息读取失败，请刷新重试。</p>;
  if (auth.data?.kind !== "authenticated" && auth.data?.kind !== "disabled") return null;
  const owner = auth.data.kind === "authenticated" ? auth.data.user.id : "auth-disabled";
  const canManage = auth.data.kind === "disabled" || auth.data.user.system_role === "admin";
  return <AccountSettings key={`${owner}:${canManage}`} owner={owner} canManage={canManage} />;
}

function AccountSettings({ owner, canManage }: { owner: string; canManage: boolean }) {
  const [tab, setTab] = useState<SettingsTab>(canManage ? "providers" : "skills");
  const [providerKind, setProviderKind] = useState<"chat" | "embedding">(
    "chat",
  );
  const personalStorage = useQuery({
    queryKey: ["personal-storage", owner],
    enabled: tab === "storage",
    queryFn: () =>
      apiJson<{ workspace: string; knowledge: string }>(
        "/api/settings/personal-storage",
      ),
  });
  const queryClient = useQueryClient();
  const skillUploadRef = useRef<HTMLInputElement | null>(null);
  const [newModel, setNewModel] =
    useState<ManagedModelCreateRequest>(emptyModel);
  const [addModelOpen, setAddModelOpen] = useState(false);
  const [mcpText, setMcpText] = useState("{}");
  const [pdfParserForm, setPdfParserForm] =
    useState<PdfParserConfigUpdate>(defaultPdfParserForm);
  const [pdfParserMessage, setPdfParserMessage] = useState("");
  const [memoryFact, setMemoryFact] = useState("");
  const [runtimePathForm, setRuntimePathForm] =
    useState<RuntimePathConfigUpdate | null>(null);
  const [runtimePathMessage, setRuntimePathMessage] = useState("");
  const [skillMessage, setSkillMessage] = useState("");
  const [testResult, setTestResult] = useState<Record<string, string>>({});

  const managedModels = useQuery({
    queryKey: ["managed-models"],
    queryFn: loadManagedModels,
    enabled: canManage && tab === "providers" && providerKind === "chat",
  });
  const skills = useQuery({ queryKey: ["skills", owner], queryFn: loadSkills, enabled: tab === "skills" });
  const mcp = useQuery({ queryKey: ["mcp-config"], queryFn: loadMcpConfig, enabled: canManage && tab === "mcp", retry: false });
  const pdfParser = useQuery({
    queryKey: ["pdf-parser-config"],
    queryFn: loadPdfParserConfig,
    enabled: canManage && tab === "pdf",
  });
  const memory = useQuery({ queryKey: ["memory", owner], queryFn: loadMemory, enabled: tab === "memory" });
  const memoryConfig = useQuery({
    queryKey: ["memory-config", owner],
    queryFn: loadMemoryConfig,
    enabled: tab === "memory",
  });
  const agents = useQuery({ queryKey: ["agents"], queryFn: listAgents, enabled: tab === "memory" });
  const ndtConfiguration = useQuery({
    queryKey: ["ndt-configuration"],
    queryFn: loadNdtConfiguration,
    enabled: tab === "providers" || tab === "skills",
  });
  const channels = useQuery({ queryKey: ["channels"], queryFn: listChannels, enabled: canManage && tab === "memory" });
  const runtimePaths = useQuery({
    queryKey: ["runtime-paths", owner],
    queryFn: loadRuntimePathConfig,
    enabled: canManage && tab === "storage",
    retry: false,
  });

  useEffect(() => {
    if (mcp.data) setMcpText(JSON.stringify(mcp.data, null, 2));
  }, [mcp.data]);

  useEffect(() => {
    if (pdfParser.data)
      setPdfParserForm(pdfParserFormFromConfig(pdfParser.data));
  }, [pdfParser.data]);

  useEffect(() => {
    if (runtimePaths.data) {
      const {
        ndt_agent_home,
        runtime_home,
        workspace_root,
        knowledge_root,
        drafts_root,
        projects_root,
        logs_root,
      } = runtimePaths.data;
      setRuntimePathForm({
        ndt_agent_home,
        runtime_home,
        workspace_root,
        knowledge_root,
        drafts_root,
        projects_root,
        logs_root,
      });
    }
  }, [runtimePaths.data]);

  const createModel = useMutation({
    mutationFn: () =>
      createManagedModel({
        model_name: newModel.model_name.trim(),
        provider: newModel.provider.trim(),
        url: optionalTrim(newModel.url),
        api_key: optionalTrim(newModel.api_key),
      }),
    onSuccess: async () => {
      setNewModel(emptyModel);
      setAddModelOpen(false);
      await queryClient.invalidateQueries({ queryKey: ["managed-models"] });
      await queryClient.invalidateQueries({ queryKey: ["models"] });
    },
  });

  const test = useMutation({
    mutationFn: (name: string) => testModel(name),
    onSuccess: (result) => {
      setTestResult((current) => ({
        ...current,
        [result.name]: result.ok
          ? `可用${result.latency_ms ? ` · ${result.latency_ms}ms` : ""}`
          : result.message?.trim()
            ? result.message
            : "不可用",
      }));
    },
    onError: (error, name) => {
      setTestResult((current) => ({ ...current, [name]: error.message }));
    },
  });

  const toggleSkill = useMutation({
    mutationFn: ({ name, enabled }: { name: string; enabled: boolean }) =>
      setSkillEnabled(name, enabled),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["skills"] });
      await queryClient.invalidateQueries({ queryKey: ["ndt-configuration"] });
    },
  });

  const upload = useMutation({
    mutationFn: (file: File) => uploadSkill(file),
    onMutate: () => setSkillMessage(""),
    onSuccess: async (result) => {
      setSkillMessage(`已添加 ${result.skill_name}`);
      await queryClient.invalidateQueries({ queryKey: ["skills"] });
      await queryClient.invalidateQueries({ queryKey: ["ndt-configuration"] });
    },
  });

  const saveMcp = useMutation({
    mutationFn: () => saveMcpConfig(JSON.parse(mcpText) as MCPConfig),
    onSuccess: async () =>
      queryClient.invalidateQueries({ queryKey: ["mcp-config"] }),
  });

  const savePdfParser = useMutation({
    mutationFn: () => updatePdfParserConfig(pdfParserForm),
    onSuccess: async (config) => {
      setPdfParserForm(pdfParserFormFromConfig(config));
      setPdfParserMessage("已同步到后端配置");
      await queryClient.invalidateQueries({ queryKey: ["pdf-parser-config"] });
    },
    onError: (error) => {
      setPdfParserMessage(error instanceof Error ? error.message : "保存失败");
    },
  });

  const saveMemory = useMutation({
    mutationFn: (enabled: boolean) =>
      updateMemoryConfig({
        enabled,
        injection_enabled: enabled,
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["memory-config"] });
      await queryClient.invalidateQueries({ queryKey: ["memory-engineering"] });
      await queryClient.invalidateQueries({ queryKey: ["ndt-configuration"] });
    },
  });

  const saveRuntimePaths = useMutation({
    mutationFn: () => updateRuntimePathConfig(runtimePathForm!),
    onSuccess: async (saved) => {
      setRuntimePathMessage(
        `已保存到 ${saved.env_path}；需迁移旧数据并重启服务后生效。`,
      );
      await queryClient.invalidateQueries({ queryKey: ["runtime-paths"] });
    },
    onError: (error) => setRuntimePathMessage(`保存失败：${error.message}`),
  });

  const restart = useMutation({
    mutationFn: (name: string) => restartChannel(name),
    onSuccess: async () =>
      queryClient.invalidateQueries({ queryKey: ["channels"] }),
  });

  const addFact = useMutation({
    mutationFn: () => createMemoryFact(memoryFact),
    onSuccess: async () => {
      setMemoryFact("");
      await queryClient.invalidateQueries({ queryKey: ["memory"] });
    },
  });

  return (
    <main className={`codex-main single ${styles.settings}`}>
      <div className={`settings-view ${styles.stage}`}>
        <h1 className={styles.heading}>系统设置</h1>
        <nav className={`settings-nav ${styles.navigation}`} aria-label="设置分类">
          {tabs.filter((item) => !item.adminOnly || canManage).map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                type="button"
                className={["sn-item", tab === item.id && "active"]
                  .filter(Boolean)
                  .join(" ")}
                aria-current={tab === item.id ? "page" : undefined}
                onClick={() => setTab(item.id)}
              >
                <Icon aria-hidden="true" />
                {item.id === "memory" && !canManage ? "记忆" : item.label}
              </button>
            );
          })}
        </nav>

        <section className={`settings-content ${styles.content}`}>
          {tab === "providers" ? (
            <div className="settings-panel">
              <h2 className={styles.panelTitle}>模型供应商</h2>
              <div className="embedding-actions" aria-label="模型用途">
                <button
                  type="button"
                  className="ghost-btn"
                  aria-pressed={providerKind === "chat"}
                  onClick={() => setProviderKind("chat")}
                >
                  对话模型
                </button>
                <button
                  type="button"
                  className="ghost-btn"
                  aria-pressed={providerKind === "embedding"}
                  onClick={() => setProviderKind("embedding")}
                >
                  向量模型
                </button>
              </div>
              {providerKind === "embedding" ? (
                <EmbeddingSettings />
              ) : (
                <>
                  {managedModels.isPending && <p role="status">正在读取对话模型…</p>}
                  {managedModels.error && <p role="alert">对话模型读取失败：{managedModels.error.message}</p>}
                  <div className="provider-list">
                    {managedModels.data?.models?.map((model) => (
                      <div key={model.name} className="provider-row">
                        <div className="provider-logo">
                          {(model.provider?.trim()
                            ? model.provider
                            : model.name
                          )
                            .slice(0, 1)
                            .toUpperCase()}
                        </div>
                        <div className="provider-info">
                          <strong>
                            {model.display_name?.trim()
                              ? model.display_name
                              : model.name}
                          </strong>
                          <span>
                            {model.provider?.trim() ? model.provider : "custom"}{" "}
                            · {model.model?.trim() ? model.model : model.name}
                          </span>
                          {testResult[model.name] ? (
                            <small role="status">{testResult[model.name]}</small>
                          ) : null}
                        </div>
                        <button
                          type="button"
                          className="ghost-btn"
                          disabled={test.isPending}
                          onClick={() => test.mutate(model.name)}
                        >
                          {test.isPending && test.variables === model.name ? (
                            <Loader2Icon size={14} className="spin" />
                          ) : (
                            <RefreshCwIcon size={14} />
                          )}
                          测试
                        </button>
                      </div>
                    ))}
                  </div>

                  <button
                    type="button"
                    className="primary-btn"
                    disabled={!managedModels.data}
                    onClick={() => setAddModelOpen((current) => !current)}
                    aria-expanded={addModelOpen}
                  >
                    <PlusIcon size={15} />
                    新增模型
                  </button>
                  {addModelOpen ? (
                    <div className="add-model-menu">
                      <div className="form-grid add-model-form">
                        <select
                          aria-label="模型供应商"
                          value={newModel.provider}
                          onChange={(event) => {
                            const provider = modelProviderOptions.find(
                              (item) => item.value === event.target.value,
                            );
                            setNewModel((model) => ({
                              ...model,
                              provider: event.target.value,
                              url: provider?.url ?? "",
                            }));
                          }}
                        >
                          <option value="">选择模型供应商</option>
                          {modelProviderOptions.map((provider) => (
                            <option key={provider.value} value={provider.value}>
                              {provider.label}
                            </option>
                          ))}
                        </select>
                        <input
                          placeholder="模型名称"
                          value={newModel.model_name}
                          onChange={(event) =>
                            setNewModel((model) => ({
                              ...model,
                              model_name: event.target.value,
                            }))
                          }
                        />
                        <input
                          placeholder="URL"
                          value={newModel.url ?? ""}
                          onChange={(event) =>
                            setNewModel((model) => ({
                              ...model,
                              url: event.target.value,
                            }))
                          }
                        />
                        <input
                          placeholder="API Key"
                          type="password"
                          value={newModel.api_key ?? ""}
                          onChange={(event) =>
                            setNewModel((model) => ({
                              ...model,
                              api_key: event.target.value,
                            }))
                          }
                        />
                      </div>
                      <div className="add-model-actions">
                        <button
                          type="button"
                          className="primary-btn"
                          onClick={() => createModel.mutate()}
                          disabled={
                            !newModel.model_name.trim() ||
                            !newModel.provider.trim() ||
                            createModel.isPending
                          }
                        >
                          {createModel.isPending ? (
                            <Loader2Icon size={15} className="spin" />
                          ) : (
                            <SaveIcon size={15} />
                          )}
                          保存模型
                        </button>
                        <button
                          type="button"
                          className="ghost-btn"
                          onClick={() => {
                            setNewModel(emptyModel);
                            setAddModelOpen(false);
                          }}
                        >
                          取消
                        </button>
                      </div>
                    </div>
                  ) : null}
                </>
              )}
            </div>
          ) : null}

          {tab === "storage" && (
            <div className="settings-panel">
              <h2 className={styles.panelTitle}>存储目录</h2>
              {canManage && runtimePaths.isPending && (
                <p role="status">正在读取服务器存储配置…</p>
              )}
              {runtimePaths.error && (
                <p role="alert">
                  全局目录读取失败：{runtimePaths.error.message}
                </p>
              )}
              {runtimePathForm && (
                <>
                  {runtimePaths.data?.effective_storage && (
                    <details className={styles.storageDetails}>
                      <summary>当前服务使用的目录</summary>
                      <dl>{Object.entries(runtimePaths.data.effective_storage).map(([label, value]) => (
                        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>
                      ))}</dl>
                    </details>
                  )}
                  <h3 className="sc-title small">下次启动配置</h3>
                  <p>保存后需迁移原数据并重启服务。</p>
                  {runtimePaths.data?.restart_required && <p role="status" className={styles.pending}>已保存的目录配置有待重启生效。</p>}
                  {(
                    [
                      ["ndt_agent_home", "NDT Agent 根目录"],
                      ["runtime_home", "运行数据目录"],
                      ["workspace_root", "工作区目录"],
                      ["knowledge_root", "公共知识库目录"],
                      ["drafts_root", "草稿目录"],
                      ["projects_root", "项目目录"],
                      ["logs_root", "日志目录"],
                    ] as const
                  ).map(([field, label]) => (
                    <label key={field} className="settings-field full">
                      <span>{label}</span>
                      <input
                        value={runtimePathForm[field]}
                        onChange={(event) => {
                          setRuntimePathMessage("");
                          setRuntimePathForm({
                            ...runtimePathForm,
                            [field]: event.target.value,
                          });
                        }}
                      />
                    </label>
                  ))}
                  <button
                    type="button"
                    className="primary-btn"
                    disabled={
                      saveRuntimePaths.isPending ||
                      Object.values(runtimePathForm).some(
                        (value) => !value.trim(),
                      )
                    }
                    onClick={() => saveRuntimePaths.mutate()}
                  >
                    <SaveIcon size={15} />
                    {saveRuntimePaths.isPending ? "保存中…" : "保存存储目录"}
                  </button>
                  {runtimePathMessage && (
                    <p role={saveRuntimePaths.isError ? "alert" : "status"}>
                      {runtimePathMessage}
                    </p>
                  )}
                </>
              )}
              <div className="sc-title small">当前账号目录</div>
              {personalStorage.isPending && <p role="status">正在读取…</p>}
              {personalStorage.error && (
                <p role="alert">{personalStorage.error.message}</p>
              )}
              <label className="settings-field full">
                <span>默认工作区目录</span>
                <input readOnly value={personalStorage.data?.workspace ?? ""} />
              </label>
              <label className="settings-field full">
                <span>个人知识库目录</span>
                <input readOnly value={personalStorage.data?.knowledge ?? ""} />
              </label>
            </div>
          )}
          {tab === "skills" ? (
            <div className="settings-panel">
              <h2 className={styles.panelTitle}>智能体技能</h2>
              <button
                type="button"
                className="primary-btn"
                style={{ marginBottom: 16 }}
                disabled={upload.isPending}
                onClick={() => skillUploadRef.current?.click()}
              >
                {upload.isPending ? "上传中…" : "新增技能"}
              </button>
              {skills.isLoading || ndtConfiguration.isLoading ? (
                <p role="status">正在读取技能配置…</p>
              ) : null}
              {[
                skills.error,
                ndtConfiguration.error,
                toggleSkill.error,
                upload.error,
              ]
                .filter(Boolean)
                .map((error, index) => (
                  <p key={index} role="alert">
                    {error?.message}
                  </p>
                ))}
              {ndtConfiguration.data?.configuration_errors?.map((error) => (
                <p key={error} role="alert">
                  {error}
                </p>
              ))}
              {skillMessage ? <p role="status">{skillMessage}</p> : null}
              <div className="skill-grid">
                {skills.data?.skills?.map((skill) => {
                  const usage = skill.personal
                    ? undefined
                    : ndtConfiguration.data?.skill_usage?.find(
                        (item) => item.name === skill.name,
                      );
                  const bound = Boolean(usage?.used_by.length);
                  return (
                    <div
                      key={`${skill.personal ? "personal:" : ""}${skill.name}`}
                      className="skill-card"
                    >
                      <div className="skill-head">
                        <div className="skill-icon">
                          <Settings2Icon size={16} />
                        </div>
                        <div>
                          <div className="skill-name">{skill.name}</div>
                          <div className="skill-desc">
                            {skill.personal
                              ? "个人技能"
                              : usage?.required
                                ? "主工作流 · 始终生效"
                                : bound
                                  ? `${usage?.effective ? "已生效" : "暂未生效"} · ${usage?.used_by.join("、")}`
                                  : skill.enabled !== false
                                    ? "已启用 · 未绑定 NDT 专家"
                                    : "已停用"}
                          </div>
                          <div className="skill-desc">
                            {skill.description?.trim()
                              ? skill.description
                              : skill.category?.trim()
                                ? skill.category
                                : "暂无说明"}
                          </div>
                        </div>
                      </div>
                      {!skill.personal && canManage && (
                        <button
                          type="button"
                          className={`switch ${skill.enabled !== false ? "on" : ""}`}
                          role="switch"
                          aria-checked={skill.enabled !== false}
                          aria-label={`启停 ${skill.name}`}
                          disabled={
                            toggleSkill.isPending ||
                            !ndtConfiguration.data ||
                            Boolean(usage?.required) ||
                            (bound && skill.enabled !== false)
                          }
                          title={
                            usage?.required
                              ? "主工作流始终生效"
                              : bound && skill.enabled !== false
                                ? "系统内置技能"
                                : undefined
                          }
                          onClick={() =>
                            toggleSkill.mutate({
                              name: skill.name,
                              enabled: skill.enabled === false,
                            })
                          }
                        />
                      )}
                    </div>
                  );
                })}
              </div>
              <input
                ref={skillUploadRef}
                accept=".zip,.skill,.md"
                aria-label="上传个人技能压缩包"
                type="file"
                hidden
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) upload.mutate(file);
                  event.currentTarget.value = "";
                }}
              />
            </div>
          ) : null}

          {tab === "pdf" ? (
            <div className="settings-panel">
              <h2 className={styles.panelTitle}>PDF 解析</h2>
              {pdfParser.error && <p role="alert">PDF 配置读取失败：{pdfParser.error.message}</p>}

              <div className="settings-status-row">
                <div className="provider-info">
                  <strong>MinerU</strong>
                  <span>
                    {pdfParser.data ? (pdfParser.data.token_configured ? "Token 已配置" : "Token 未配置") : "配置待读取"}{" "}
                    · {pdfParserForm.model_version || "vlm"} ·{" "}
                    {pdfParserForm.language || "ch"}
                  </span>
                </div>
                {pdfParser.isFetching ? (
                  <Loader2Icon size={15} className="spin" />
                ) : null}
              </div>

              <div className="form-grid pdf-parser-form">
                <label className="settings-field full">
                  <span>API Token</span>
                  <input
                    type="password"
                    value={pdfParserForm.api_token ?? ""}
                    placeholder={
                      pdfParser.data?.token_configured
                        ? "已配置，留空保留当前 Token"
                        : "MinerU API Token"
                    }
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        api_token: event.target.value,
                        clear_token: false,
                      }));
                    }}
                  />
                </label>

                <label className="settings-field full">
                  <span>API Base URL</span>
                  <input
                    value={pdfParserForm.api_base_url}
                    placeholder="https://mineru.net"
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        api_base_url: event.target.value,
                      }));
                    }}
                  />
                </label>

                <label className="settings-field">
                  <span>模型版本</span>
                  <input
                    value={pdfParserForm.model_version}
                    placeholder="vlm"
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        model_version: event.target.value,
                      }));
                    }}
                  />
                </label>

                <label className="settings-field">
                  <span>语言</span>
                  <input
                    value={pdfParserForm.language}
                    placeholder="ch"
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        language: event.target.value,
                      }));
                    }}
                  />
                </label>

                <label className="settings-field">
                  <span>请求超时（秒）</span>
                  <input
                    type="number"
                    min={1}
                    max={600}
                    value={pdfParserForm.timeout_seconds}
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        timeout_seconds: Number(event.target.value),
                      }));
                    }}
                  />
                </label>

                <label className="settings-field">
                  <span>轮询间隔（秒）</span>
                  <input
                    type="number"
                    min={1}
                    max={120}
                    value={pdfParserForm.poll_interval_seconds}
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        poll_interval_seconds: Number(event.target.value),
                      }));
                    }}
                  />
                </label>

                <label className="settings-field">
                  <span>最长等待（秒）</span>
                  <input
                    type="number"
                    min={30}
                    max={7200}
                    value={pdfParserForm.max_wait_seconds}
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        max_wait_seconds: Number(event.target.value),
                      }));
                    }}
                  />
                </label>

                <label className="settings-field">
                  <span>转换策略</span>
                  <select
                    value={pdfParserForm.pdf_converter}
                    onChange={(event) => {
                      setPdfParserMessage("");
                      setPdfParserForm((form) => ({
                        ...form,
                        pdf_converter: event.target
                          .value as PdfParserConfigUpdate["pdf_converter"],
                      }));
                    }}
                  >
                    <option value="auto">auto</option>
                    <option value="pymupdf4llm">pymupdf4llm</option>
                    <option value="markitdown">markitdown</option>
                  </select>
                </label>
              </div>

              <div className="settings-actions-row">
                <button
                  type="button"
                  className="primary-btn"
                  onClick={() => savePdfParser.mutate()}
                  disabled={
                    savePdfParser.isPending ||
                    !pdfParser.data ||
                    !pdfParserForm.api_base_url.trim() ||
                    !pdfParserForm.model_version.trim() ||
                    !pdfParserForm.language.trim()
                  }
                >
                  {savePdfParser.isPending ? (
                    <Loader2Icon size={15} className="spin" />
                  ) : (
                    <SaveIcon size={15} />
                  )}
                  保存 PDF 解析配置
                </button>
                {pdfParser.data?.token_configured ? (
                  <button
                    type="button"
                    className="ghost-btn"
                    onClick={() => {
                      setPdfParserMessage("保存后清空 Token");
                      setPdfParserForm((form) => ({
                        ...form,
                        api_token: "",
                        clear_token: true,
                      }));
                    }}
                  >
                    清空 Token
                  </button>
                ) : null}
                {pdfParserMessage ? (
                  <span className="settings-inline-message">
                    {pdfParserMessage}
                  </span>
                ) : null}
              </div>
            </div>
          ) : null}

          {tab === "mcp" ? (
            <div className="settings-panel">
              <h2 className={styles.panelTitle}>MCP 接入</h2>
              {mcp.isPending && <p role="status">正在读取 MCP 配置…</p>}
              {mcp.error && <p role="alert">MCP 配置读取失败：{mcp.error.message}</p>}
              <textarea
                className="json-editor"
                aria-label="MCP JSON 配置"
                disabled={!mcp.data || saveMcp.isPending}
                spellCheck={false}
                value={mcpText}
                onChange={(event) => setMcpText(event.target.value)}
              />
              <button
                type="button"
                className="primary-btn"
                onClick={() => saveMcp.mutate()}
                disabled={!mcp.data || saveMcp.isPending}
              >
                <SaveIcon size={15} />
                {saveMcp.isPending ? "正在保存 MCP 配置…" : "保存 MCP 配置"}
              </button>
              {saveMcp.isSuccess && <p role="status">MCP 配置已保存。</p>}
              {saveMcp.error && <p role="alert">MCP 配置保存失败：{saveMcp.error.message}</p>}
            </div>
          ) : null}

          {tab === "memory" ? (
            <div className="settings-panel">
              <h2 className={styles.panelTitle}>{canManage ? "记忆与通道" : "记忆"}</h2>
              <div className="provider-row">
                <div className="provider-info">
                  <strong>长期记忆</strong>
                  <span>
                    {memoryConfig.data
                      ? memoryConfig.data.enabled ? "已启用" : "未启用"
                      : memoryConfig.isPending ? "正在读取…" : "状态不可用"}
                  </span>
                </div>
                <button
                  type="button"
                  className="ghost-btn"
                  onClick={() => saveMemory.mutate(!memoryConfig.data?.enabled)}
                  disabled={!memoryConfig.data || saveMemory.isPending}
                >
                  <SaveIcon size={14} />
                  {memoryConfig.data?.enabled ? "关闭" : "启用"}
                </button>
              </div>
              {memoryConfig.error && <p role="alert">记忆配置读取失败：{memoryConfig.error.message}</p>}
              {saveMemory.error && (
                <p role="alert">{saveMemory.error.message}</p>
              )}
              <MemoryEngineering />
              <div className="sc-title small">通用智能体记忆（NDT 不读取）</div>
              {memory.isPending && <p role="status">正在读取记忆…</p>}
              {memory.error && <p role="alert">记忆读取失败：{memory.error.message}</p>}
              {memory.data && <p>{memory.data.facts?.length ?? 0} 条事实</p>}
              <input
                value={memoryFact}
                placeholder="新增一条用户记忆事实"
                onChange={(event) => setMemoryFact(event.target.value)}
              />
              <button
                type="button"
                className="primary-btn"
                onClick={() => addFact.mutate()}
                disabled={!memoryFact.trim() || addFact.isPending}
              >
                <PlusIcon size={15} />
                新增记忆
              </button>
              {addFact.error && <p role="alert">新增记忆失败：{addFact.error.message}</p>}

              <div className="sc-title small">智能体</div>
              <div className="provider-list">
                {agents.data?.agents?.map((agent) => (
                  <div key={agent.name} className="mcp-row">
                    <span className="mcp-dot" />
                    <div>
                      <strong>{agent.name}</strong>
                      <span>
                        {agent.model?.trim() ? agent.model : "默认模型"} ·{" "}
                        {(agent.tools ?? []).length} 个工具
                      </span>
                    </div>
                  </div>
                ))}
              </div>

              {canManage && <>
              <div className="sc-title small">通道</div>
              {channels.isPending && <p role="status">正在读取通道…</p>}
              {channels.data && !channels.data.service_running && <p>通道服务未运行。</p>}
              <div className="provider-list">
                {Object.entries(channels.data?.channels ?? {}).map(
                  ([name, channel]) => (
                    <div key={name} className="mcp-row">
                      <div>
                        <strong>{name}</strong>
                        <span className={styles.channelStatus} data-running={channel.enabled && channel.running}>
                          {!channel.enabled
                            ? "未启用"
                            : channel.running
                              ? "运行中"
                              : "未运行"}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="ghost-btn"
                        disabled={!channel.enabled || restart.isPending}
                        onClick={() => restart.mutate(name)}
                      >
                        <RefreshCwIcon size={14} />
                        重启
                      </button>
                    </div>
                  ),
                )}
              </div>
              {channels.error && (
                <p role="alert">通道状态读取失败：{channels.error.message}</p>
              )}
              {restart.error && <p role="alert">通道重启失败：{restart.error.message}</p>}
              {restart.data && (restart.data.success
                ? <p role="status">{restart.variables} 已重启。</p>
                : <p role="alert">{restart.variables} 重启失败。</p>)}
              </>}
            </div>
          ) : null}
        </section>
      </div>
    </main>
  );
}
