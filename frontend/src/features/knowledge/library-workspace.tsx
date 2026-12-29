"use client";

import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDownIcon, SearchIcon } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { AUTH_STATE_QUERY_KEY } from "@/features/auth/auth-gate";
import { probeAuthState } from "@/features/auth/route-policy";
import { MarkdownRenderer } from "@/features/chat/markdown-renderer";
import { ArtifactPanel } from "@/features/ndt/artifact-panel";
import { apiJson } from "@/shared/api/client";
import { createId } from "@/shared/lib/ids";

import { canManagePublicKnowledge } from "./knowledge-access";
import {
  defaultParameters,
  defaultRetrieval,
  libraryApi,
  selectionFromUpload,
} from "./library-api";
import type {
  BuildRequest,
  ChunkPreview,
  RetrievalSettings,
  Catalog,
  DocType,
  Document,
  Field,
  Hit,
  Job,
  Preview,
  Recall,
  Reference,
  Scope,
  Search,
  Selection,
  TestCase,
  Upload,
} from "./library-api";
import {
  buildParameterError,
  LibraryBuildParameters,
} from "./library-build-parameters";
import { LibraryContentSearch } from "./library-content-search";
import {
  LibraryDocumentDialog,
  LibraryWikiNavigation,
  ReaderDialog,
} from "./library-document-dialog";
import { LibraryGraph } from "./library-graph";
import { librarySection, librarySections } from "./library-navigation";
import { LibraryPackages } from "./library-packages";
import {
  LibraryRetrievalParameters,
  retrievalParameterError,
} from "./library-retrieval-parameters";
import { LibraryStandardsRecall } from "./library-standards-recall";
import { LibraryStandardsUpdate } from "./library-standards-update";
import {
  EmbeddingProfileSelect,
  LibraryVectorStatus,
} from "./library-vector-status";

import styles from "./library-workspace.module.css";

const stateNames: Record<string, string> = {
  queued: "排队中",
  parsing: "解析中",
  extracting: "整理知识内容中",
  storing: "保存知识内容中",
  indexing: "建立索引中",
  testable: "待启用",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
  ready: "可用",
  incomplete: "未完成",
};
const changeNames: Record<string, string> = {
  added: "新增",
  modified: "修改",
  duplicate: "重复",
};
const eventNames: Record<string, string> = {
  activate: "启用版本",
  build_queued: "构建排队",
  build_testable: "候选构建完成",
  visual_parse: "页面解析",
  package_prepared: "发行文件已准备",
  package_candidate: "安装候选已生成",
  migration_copy: "已复制迁移候选",
  metadata: "修改文档信息",
  policy: "更新资料许可",
  document_deleted: "彻底删除资料",
};
const referenceKey = (ref: Reference) =>
  `${ref.document_id}:${ref.revision}:${ref.anchor}`;
const primaryLibrarySections = librarySections.filter(
  ({ id }) => id !== "overview" && id !== "maintenance",
);
const documentStates = {
  disabled: "已停用",
  active: "已启用",
  pending: "待确认启用",
  inactive: "未启用",
};

export function LibraryWorkspace() {
  const params = useSearchParams();
  const auth = useQuery({
    queryKey: AUTH_STATE_QUERY_KEY,
    queryFn: probeAuthState,
    retry: false,
  });
  if (auth.isPending) return <p role="status">正在读取账号…</p>;
  if (auth.isError) return <p role="alert">账号信息读取失败，请刷新重试。</p>;
  if (auth.data?.kind !== "authenticated" && auth.data?.kind !== "disabled")
    return <p>请登录后使用知识库。</p>;
  const owner =
    auth.data.kind === "authenticated" ? auth.data.user.id : "auth-disabled";
  const admin = canManagePublicKnowledge(auth.data);
  const effective =
    admin && params.get("scope") === "public" ? "public" : "private";
  if (admin && params.get("section") === "standards-update") {
    return (
      <div className={styles.workspace}>
        <main className={styles.main}>
          <header className={styles.header}>
            <h1>标准库更新</h1>
            <Link
              className={styles.button}
              href={sectionHref(params, "documents")}
            >
              返回知识库管理
            </Link>
          </header>
          <LibraryStandardsUpdate key={owner} owner={owner} />
        </main>
      </div>
    );
  }
  return (
    <Workspace
      key={`${owner}:${effective}:${admin}`}
      owner={owner}
      scope={effective}
      admin={admin}
      onScope={(scope) => {
        const next = new URLSearchParams(params.toString());
        if (scope === "public") next.set("scope", scope);
        else next.delete("scope");
        window.history.pushState(null, "", `/workspace/knowledge?${next}`);
      }}
    />
  );
}

function sectionHref(
  params: ReturnType<typeof useSearchParams>,
  section: string,
) {
  const next = new URLSearchParams(params.toString());
  next.set("section", section);
  return `/workspace/knowledge?${next}`;
}

function Workspace({
  owner,
  scope,
  admin,
  onScope,
}: {
  owner: string;
  scope: Scope;
  admin: boolean;
  onScope: (scope: Scope) => void;
}) {
  const queryClient = useQueryClient();
  const params = useSearchParams();
  const activeSection = librarySection(params.get("section"));
  const activeModule = activeSection.label;
  const contentSearch = activeSection.id === "search";
  const libraryHome = activeSection.id === "documents" || contentSearch;
  function setModule(label: (typeof librarySections)[number]["label"]) {
    const section = librarySections.find((section) => section.label === label)!;
    window.history.pushState(null, "", sectionHref(params, section.id));
  }
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [historyOffset, setHistoryOffset] = useState(0);
  const [parseRecovery, setParseRecovery] = useState<BuildRequest | null>(null);
  const [embeddingProfile, setEmbeddingProfile] = useState("");
  const controller = useRef<AbortController | null>(null);
  const keys = useRef(new Map<string, string>());
  useEffect(() => {
    const value = new AbortController();
    controller.current = value;
    return () => value.abort();
  }, []);
  const catalog = useQuery({
    queryKey: ["ndt-library", owner, scope, historyOffset],
    queryFn: ({ signal }) =>
      libraryApi<Catalog>(
        scope,
        `?history_offset=${historyOffset}`,
        undefined,
        undefined,
        signal,
      ),
    refetchInterval: (query) =>
      query.state.data?.jobs.some((job) =>
        ["queued", "parsing", "extracting", "storing", "indexing"].includes(
          job.state,
        ),
      )
        ? 2000
        : false,
  });
  const corpusVersions = useQuery({
    queryKey: ["ndt-standards-corpus-versions", owner, scope],
    queryFn: ({ signal }) =>
      libraryApi<{ active_digest: string | null }>(
        scope,
        "/standards-corpus/versions",
        undefined,
        undefined,
        signal,
      ),
    enabled: admin && scope === "public" && activeModule === "概览",
  });
  const [uploads, setUploads] = useState<Upload[]>([]);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [configurationOpen, setConfigurationOpen] = useState(false);
  const [buildRetrieval, setBuildRetrieval] =
    useState<RetrievalSettings | null>(null);
  const [testRetrieval, setTestRetrieval] = useState<RetrievalSettings | null>(
    null,
  );
  const [uploadMethod, setUploadMethod] = useState<Selection["method"] | null>(
    null,
  );
  const [parameterError, setParameterError] = useState("");
  const importDialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (parameterError) setPreview(null);
  }, [parameterError]);
  const [selections, setSelections] = useState<Selection[]>([]);
  const [selectedFile, setSelectedFile] = useState(0);
  const [authorization, setAuthorization] = useState("自有资料");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [base, setBase] = useState("");
  const [selectedDocument, setSelectedDocument] = useState<Document | null>(
    null,
  );
  const [showDocumentSettings, setShowDocumentSettings] = useState(false);
  const [deletingDocument, setDeletingDocument] = useState<Document | null>(
    null,
  );
  const [structure, setStructure] = useState<Hit[]>([]);
  const [documentFilter, setDocumentFilter] = useState("");
  const [graphDocument, setGraphDocument] = useState("");
  const openGraph = (doc: Document) => {
    setGraphDocument(doc.document_id);
    setModule("知识图谱");
  };
  const [editVersion, setEditVersion] = useState(0);
  const [documentVersion, setDocumentVersion] = useState<string | null>(null);
  const documentGeneration =
    documentVersion ??
    catalog.data?.active ??
    catalog.data?.generations.find((item) => item.status === "ready")?.id ??
    "";
  const documents = useQuery({
    queryKey: [
      "ndt-library-documents",
      owner,
      scope,
      documentGeneration,
      catalog.data?.revision,
    ],
    queryFn: ({ signal }) =>
      libraryApi<Document[]>(
        scope,
        `/documents?${new URLSearchParams({ generation: documentGeneration })}`,
        undefined,
        undefined,
        signal,
      ),
    enabled:
      activeModule === "知识库管理" &&
      Boolean(documentGeneration) &&
      (documentVersion !== null || !catalog.data?.inventory),
  });
  const [query, setQuery] = useState("");
  const [purpose, setPurpose] = useState<DocType | "">("");
  const [edition, setEdition] = useState("");
  const [number, setNumber] = useState("");
  const [validOn, setValidOn] = useState("");
  const [generation, setGeneration] = useState("");
  const [comparisonGeneration, setComparisonGeneration] = useState("");
  const [pageImage, setPageImage] = useState<{
    reference: string;
    image: string;
  } | null>(null);
  const [selectedRecallSource, setRecallSource] = useState<
    "documents" | "standards"
  >("documents");
  const recallSource = admin ? selectedRecallSource : "documents";
  const [recallMode, setRecallMode] = useState("single");
  const [joint, setJoint] = useState(false);
  const [recall, setRecall] = useState<Recall | null>(null);
  const [executedSearch, setExecutedSearch] = useState<Search | null>(null);
  const [read, setRead] = useState<Hit | null>(null);
  useEffect(() => {
    setRead(null);
    setSelectedDocument(null);
    setDeletingDocument(null);
  }, [activeModule]);
  const [marked, setMarked] = useState<string[]>([]);
  const [labelled, setLabelled] = useState(false);
  const [savedCases, setSavedCases] = useState<TestCase[]>([]);
  const [testName, setTestName] = useState("");
  const [evaluation, setEvaluation] = useState<{
    labelled: number;
    unlabelled: number;
    recall_at_k: number | null;
    mrr_labelled?: number | null;
    ndcg_labelled?: number | null;
    p95_ms?: number | null;
    comparison?: { recall_at_k: number | null; generation: string };
  } | null>(null);
  const [migration, setMigration] = useState<{
    files: { legacy_path: string; title: string }[];
    standards: { versions?: unknown[] };
  } | null>(null);
  const [projectId, setProjectId] = useState("");
  const projects = useQuery({
    queryKey: ["ndt-library-projects", owner],
    queryFn: ({ signal }) =>
      apiJson<{ project_id: string; name: string }[]>("/api/ndt/projects", {
        signal,
      }),
    enabled: !contentSearch && Boolean(read?.metadata.contract),
  });

  async function request<T>(
    path: string,
    body?: unknown,
    method?: string,
    targetScope: Scope = scope,
  ): Promise<T> {
    const signal = controller.current?.signal;
    if (!signal || signal.aborted)
      throw new DOMException("已切换范围", "AbortError");
    const identity = targetScope + path + JSON.stringify(body);
    let key: string | undefined;
    if (body !== undefined) {
      key = keys.current.get(identity) ?? createId();
      keys.current.set(identity, key);
    }
    const result = await libraryApi<T>(
      targetScope,
      path,
      body,
      key,
      signal,
      method,
    );
    if (signal.aborted) throw new DOMException("已切换范围", "AbortError");
    keys.current.delete(identity);
    return result;
  }
  async function run(action: () => Promise<void>) {
    if (busy) return;
    setBusy(true);
    setError("");
    setMessage("");
    const signal = controller.current?.signal;
    try {
      await action();
      if (!signal?.aborted) await catalog.refetch();
    } catch (failure) {
      if (!signal?.aborted)
        setError(
          failure instanceof Error ? failure.message : "操作失败，请重试",
        );
    } finally {
      if (!signal?.aborted) setBusy(false);
    }
  }
  function changeFile(patch: Partial<Selection>) {
    if (patch.method) {
      const parameters = {
        ...selections[selectedFile]!.parameters,
        ...patch.parameters,
      };
      const selectedParameters =
        patch.method === "llm_wiki"
          ? {
              ...defaultParameters,
              wiki_model: parameters.wiki_model ?? "",
              max_wiki_calls: parameters.max_wiki_calls ?? 10,
            }
          : { ...parameters, wiki_model: "", max_wiki_calls: 10 };
      patch = {
        ...patch,
        parameters: {
          ...selectedParameters,
          ...(patch.method !== "chunks"
            ? { chunk_strategy: "structure" as const, semantic_index: false }
            : {}),
        },
      };
    }
    setSelections((items) =>
      items.map((item, index) =>
        index === selectedFile ? { ...item, ...patch } : item,
      ),
    );
    setPreview(null);
  }
  function searchRequest(): Search {
    return {
      query,
      ...recallSettings,
      ...(purpose ? { document_type: purpose } : {}),
      ...(edition ? { edition } : {}),
      ...(number ? { standard_number: number } : {}),
      ...(validOn ? { valid_on: validOn } : {}),
    };
  }
  function buildRequest(): BuildRequest {
    return {
      ...(embeddingProfile ? { embedding_profile: embeddingProfile } : {}),
      files: selections,
      ...(selections.some((item) => item.method === "chunks")
        ? { retrieval: buildSettings }
        : {}),
      base_generation: base || (catalog.data?.active ?? null),
    };
  }
  async function inspect(doc: Document, showSettings = false) {
    setShowDocumentSettings(showSettings);
    setSelectedDocument(doc);
    setEditVersion(catalog.data?.revision ?? 0);
    setStructure([]);
    setRead(null);
    const result = await request<{ results: Hit[] }>(
      `/documents/${doc.document_id}/structure?generation=${doc.generation}`,
    );
    setStructure(result.results);
  }
  function openDocuments(version: string) {
    setDocumentVersion(version);
    setSelectedDocument(null);
    setStructure([]);
    setRead(null);
    setPageImage(null);
    setError("");
    setMessage("");
    setModule("知识库管理");
  }
  async function inspectHit(hit: Hit) {
    const result = await request<Hit>(
      "/evidence",
      hit.reference,
      undefined,
      hit.reference.scope,
    );
    if (!readingCurrentSection()) return;
    setPageImage(null);
    setRead({ ...hit, ...result });
  }
  function readingCurrentSection() {
    const current = new URLSearchParams(window.location.search);
    return librarySection(current.get("section")).id === activeSection.id;
  }
  async function inspectReference(reference: Reference, route = "wiki:navigation") {
    const result = await request<Hit>(
      "/evidence",
      reference,
      undefined,
      reference.scope,
    );
    if (!readingCurrentSection()) return;
    setPageImage(null);
    setRead({
      ...result,
      title: result.metadata.title,
      edition: result.metadata.edition,
      route,
    });
  }
  async function uploadFiles() {
    if (!pendingFiles.length || !authorization.trim()) return;
    if (pendingFiles.length + selections.length > 20) {
      setError("每批最多20份文件");
      return;
    }
    await run(async () => {
      setPreview(null);
      let first = true;
      for (const file of pendingFiles) {
        const form = new FormData();
        form.append("file", file);
        form.append("authorization_source", authorization);
        const uploaded = await request<Upload>("/uploads", form);
        setUploads((items) => [...items, uploaded]);
        setPendingFiles((items) => items.filter((item) => item !== file));
        if (!uploaded.error) {
          const selection = selectionFromUpload(uploaded);
          if (uploadMethod) {
            selection.method = uploadMethod;
            if (uploadMethod === "graph")
              selection.parameters.graph_extraction = "model";
          } else if (
            selection.method === "visual" &&
            !data?.methods.some(
              (method) => method.id === "visual" && method.available,
            )
          ) {
            selection.method = "chunks";
          }
          setSelections((items) => [...items, selection]);
          if (first) {
            setSelectedFile(selections.length);
            setParameterError("");
            first = false;
          }
        }
      }
      importDialog.current?.close();
      setUploadMethod(null);
    });
  }
  const data = catalog.data;
  const file = selections[selectedFile];
  const buildSettings =
    buildRetrieval ??
    data?.generations.find((item) => item.id === (base || data?.active))
      ?.retrieval ??
    data?.retrieval ??
    defaultRetrieval;
  const buildRequestKey = JSON.stringify(buildRequest());
  useEffect(() => {
    setBase("");
    setPreview(null);
    setGeneration("");
    setTestRetrieval(null);
    setRecall(null);
  }, [historyOffset]);
  useEffect(() => {
    setParseRecovery(null);
  }, [buildRequestKey]);
  useEffect(() => {
    if (!data?.history) return;
    const { total, limit } = data.history;
    const lastOffset = Math.max(0, Math.ceil(total / limit) - 1) * limit;
    if (historyOffset > lastOffset) setHistoryOffset(lastOffset);
  }, [data?.history, historyOffset]);
  const recallSettings =
    testRetrieval ??
    data?.generations.find((item) => item.id === (generation || data?.active))
      ?.retrieval ??
    data?.retrieval ??
    defaultRetrieval;
  const inventory = data?.inventory ?? documents.data ?? data?.documents ?? [];
  const visibleDocuments =
    documentVersion !== null ? documents.data : inventory;
  const normalizedFilter = documentFilter.trim().toLowerCase();
  const filteredDocuments = (visibleDocuments ?? []).filter((doc) =>
    [doc.title, doc.filename, doc.standard?.standard_number].some((value) =>
      value?.toLowerCase().includes(normalizedFilter),
    ),
  );
  const pendingGenerations =
    data?.generations.filter(
      (item) =>
        item.status === "ready" &&
        item.id !== data.active &&
        item.usage !== "history",
    ) ?? [];
  const pendingJobs =
    data?.jobs.filter(
      (job) =>
        !job.superseded_by &&
        ([
          "queued",
          "parsing",
          "extracting",
          "storing",
          "indexing",
          "failed",
          "interrupted",
        ].includes(job.state) ||
          (job.state === "testable" &&
            pendingGenerations.some(
              (item) => item.id === job.result?.generation,
            ))),
    ) ?? [];

  const selectedUpload = uploads.find(
    (upload) => upload.upload_id === file?.upload_id,
  );
  function uploadIssue(item: Selection) {
    if (!item.title.trim() || !item.edition.trim()) return "请填写名称和版次";
    if (
      item.document_type === "standard" &&
      (!item.standard?.standard_number.trim() || !item.standard.method.trim())
    )
      return "请填写标准编号和试验方法";
    if (
      item.standard &&
      item.standard.status !== "unknown" &&
      (!item.standard.status_source?.trim() || !item.standard.status_checked_on)
    )
      return "请填写标准状态的核验来源和日期";
    if (
      item.method !== "visual" &&
      uploads
        .find((upload) => upload.upload_id === item.upload_id)
        ?.filename.toLowerCase()
        .endsWith(".pdf")
    ) {
      if (data?.capabilities?.mineru === false) return "PDF 解析服务尚未配置";
      if (!(item.standard?.license ?? item.permissions).external_parser)
        return "请确认 PDF 解析授权";
    }
    if (
      (item.method === "llm_wiki" ||
        (item.method === "graph" &&
          item.parameters.graph_extraction === "model")) &&
      !(item.standard?.license ?? item.permissions).external_model
    )
      return "请确认模型处理授权";
    if (
      data?.methods.some(
        (method) => method.id === item.method && !method.available,
      )
    )
      return "所选整理方式暂不可用，请更换整理方式";
    return (
      buildParameterError(item.parameters) ||
      (item.method === "chunks" ? retrievalParameterError(buildSettings) : "")
    );
  }

  function openUploadSettings(index: number) {
    setSelectedFile(index);
    setParameterError("");
    setConfigurationOpen(true);
  }
  const incompleteUpload = selections.findIndex(uploadIssue);
  const unconfirmedTemplate = selections.findIndex(
    (item) => item.method === "wiki" && !item.confirmed,
  );
  const recoverableParse =
    parseRecovery && JSON.stringify(parseRecovery) === buildRequestKey
      ? parseRecovery
      : null;
  const field = (label: string, element: React.ReactNode) => (
    <label className={styles.field}>
      <span>{label}</span>
      {element}
    </label>
  );
  const button = (
    text: string,
    action: () => Promise<void>,
    disabled = false,
    primary = false,
  ) => (
    <button
      type="button"
      className={primary ? styles.primary : styles.button}
      disabled={busy || disabled}
      onClick={() => void run(action)}
    >
      {text}
    </button>
  );
  const generations = (
    <>
      <option value="">当前已启用版本</option>
      {data?.generations
        .filter((item) => item.status === "ready")
        .map((item) => (
          <option key={item.id} value={item.id}>
            {item.created_at.slice(0, 19).replace("T", " ")} ·{" "}
            {item.id === data.active
              ? "当前使用"
              : item.usage === "history"
                ? "历史记录"
                : "待启用"}
          </option>
        ))}
    </>
  );
  function hits(result: Recall, label: string) {
    const {
      model_access_unavailable: modelAccessUnavailable = 0,
      standard_status_unverified: standardStatusUnverified = 0,
    } = result.model_readiness ?? {};
    return (
      <section>
        <h2>{label}</h2>
        <p className={styles.muted}>
          {result.count} 条命中 · {result.elapsed_ms} ms · 费用未知
        </p>
        {(modelAccessUnavailable > 0 || standardStatusUnverified > 0) && (
          <p className={styles.notice} role="status">
            {[
              modelAccessUnavailable > 0 &&
                `本次命中中有 ${modelAccessUnavailable} 份资料的许可不含模型读取。`,
              standardStatusUnverified > 0 &&
                `本次命中中有 ${standardStatusUnverified} 份标准的效力待核验。`,
            ]
              .filter(Boolean)
              .join("")}
          </p>
        )}
        {result.warnings?.map((warning) => (
          <p className={styles.notice} key={warning}>
            {warning}
          </p>
        ))}
        {!result.results.length && (
          <p className={styles.empty}>未找到匹配依据</p>
        )}
        {result.results.map((hit) => (
          <article className={styles.hit} key={referenceKey(hit.reference)}>
            <h3>{hit.title}</h3>
            <p className={styles.muted}>
              {hit.edition} · {hit.location.title} ·{" "}
              {hit.location.page ? `第${hit.location.page}页` : ""}
              {admin
                ? ` · ${result.scope === "public" ? "公共" : "本人私人"}`
                : ""}
            </p>
            {hit.wiki ? (
              <MarkdownRenderer content={hit.content} />
            ) : (
              <pre>{hit.content}</pre>
            )}
            <p className={styles.muted}>
              命中途径：
              {hit.route
                .replace("keyword+structure", "关键词＋结构")
                .replace("keyword+embedding", "关键词＋语义")
                .replace("embedding", "语义")
                .replace("wiki:page", "LLM Wiki 知识页面")
                .replace("graph:triple", "图谱三元组")
                .replace("graph:entity_relation", "实体关联路径")
                .replace("graph:explicit_reference", "明确引用")
                .replace("graph:parent", "父级条款")
                .replace("+rerank", "＋重排")}
            </p>
            {!!hit.citation_path?.length && (
              <details>
                <summary>引用路径</summary>
                {hit.citation_path.map((edge, index) => (
                  <p key={index}>
                    {edge.kind === "entity_relation"
                      ? `${edge.subject} — ${edge.predicate} → ${edge.object}${edge.traversal === "reverse" ? "（逆向访问）" : ""}`
                      : `${edge.quote} · ${edge.kind === "parent" ? "父级条款" : "明确引用"}`}{" "}
                    {button("核对引用出处", async () => {
                      const source = await request<Hit>(
                        "/evidence",
                        edge.source,
                        undefined,
                        edge.source.scope,
                      );
                      setRead({ ...source, title: source.metadata.title });
                    })}
                  </p>
                ))}
              </details>
            )}
            <div className={styles.toolbar}>
              {button(hit.wiki ? "打开知识页面" : "核对原文", () =>
                inspectHit(hit),
              )}
              {!joint && (
                <label className={styles.check}>
                  <input
                    type="checkbox"
                    checked={marked.includes(
                      hit.evaluation_anchor ?? referenceKey(hit.reference),
                    )}
                    onChange={(event) =>
                      setMarked((items) =>
                        event.target.checked
                          ? [
                              ...items,
                              hit.evaluation_anchor ??
                                referenceKey(hit.reference),
                            ]
                          : items.filter(
                              (item) =>
                                item !==
                                (hit.evaluation_anchor ??
                                  referenceKey(hit.reference)),
                            ),
                      )
                    }
                  />
                  相关证据
                </label>
              )}
            </div>
          </article>
        ))}
      </section>
    );
  }

  const renderPendingJobs = (data: Catalog) => (
    <>
      {pendingJobs.map((job) => (
        <section className={styles.jobRow} key={job.id}>
          <div className={styles.toolbar}>
            <strong>{stateNames[job.state] ?? job.state}</strong>
            <span className={styles.muted}>
              {job.created_at.slice(0, 19).replace("T", " ")}
            </span>
            {job.state === "failed" &&
              button("重试", async () => {
                await request(`/jobs/${job.id}/retry`, {});
              })}
            {job.state === "queued" &&
              button("取消", async () => {
                await request(`/jobs/${job.id}/cancel`, {});
              })}
          </div>
          {job.error && <p className={styles.error}>{job.error}</p>}
          {job.result?.changes.map((change) => (
            <p key={change.title}>
              {change.title} · {changeNames[change.change]}
            </p>
          ))}
          {job.result && (
            <div className={styles.toolbar}>
              <button
                className={styles.button}
                disabled={busy}
                onClick={() => openDocuments(job.result!.generation)}
              >
                预览
              </button>
              <button
                className={styles.button}
                onClick={() => {
                  setRecallSource("documents");
                  setGeneration(job.result!.generation);
                  setTestRetrieval(null);
                  setModule("召回测试");
                }}
              >
                测试候选
              </button>
              {button(
                "确认启用",
                async () => {
                  await request("/activation", {
                    generation: job.result!.generation,
                    expected_version: data.revision,
                  });
                  setMessage("资料已启用");
                },
                job.result.generation === data.active,
                true,
              )}
            </div>
          )}
        </section>
      ))}
    </>
  );

  const documentReader = activeSection.id === "documents" && data && selectedDocument && (
    <LibraryDocumentDialog
      key={`${selectedDocument.document_id}:${selectedDocument.generation}:${showDocumentSettings}`}
      document={selectedDocument}
      hits={structure}
      loading={busy}
      error={error}
      version={editVersion}
      active={selectedDocument.generation === data.active}
      initialAdvanced={showDocumentSettings}
      onOpenSettings={showDocumentSettings ? undefined : () => setShowDocumentSettings(true)}
      onClose={() => {
        setSelectedDocument(null);
        setStructure([]);
        setError("");
      }}
      onEvidence={(hit) => void run(() => inspectHit(hit))}
      onNavigate={(reference) =>
        void run(() => inspectReference(reference))
      }
      onPreview={(body) =>
        request<ChunkPreview>(
          `/documents/${selectedDocument.document_id}/chunks/preview`,
          body,
        )
      }
      onBuild={async (adjustment) => {
        await request(
          `/documents/${selectedDocument.document_id}/chunks/builds`,
          {
            preview_id: adjustment.preview_id,
            request: adjustment.request,
          },
        );
        setSelectedDocument(null);
        setStructure([]);
        setMessage("分块调整已提交");
        setModule("更新与历史");
        await catalog.refetch();
      }}
    >
      <p className={styles.muted}>
        整理方式：
        {data.methods.find(
          (method) => method.id === selectedDocument.method,
        )?.name ?? selectedDocument.method}
        {selectedDocument.method === "llm_wiki" &&
          selectedDocument.wiki_page_count != null &&
          ` · ${selectedDocument.wiki_page_count} 个知识页面`}
        {selectedDocument.method !== "graph" &&
          selectedDocument.method !== "llm_wiki" && (
            <>
              {` · ${selectedDocument.chunk_count ?? selectedDocument.block_hashes.length} 个分块`}
              {selectedDocument.parameters?.chunk_strategy ===
                "parent_child" &&
                ` · ${selectedDocument.retrieval_chunk_count ?? 0} 个检索子块`}
              {selectedDocument.edited_chunk_count
                ? ` · ${selectedDocument.edited_chunk_count} 个已调整`
                : ""}
            </>
          )}
      </p>
      {selectedDocument.method !== "llm_wiki" && (
        <LibraryVectorStatus
          owner={owner}
          scope={scope}
          generation={selectedDocument.generation}
          documentId={selectedDocument.document_id}
        />
      )}
      {selectedDocument.generation === data.active && (
        <>
          <details>
            <summary>文档设置</summary>
            <div className={styles.toolbar}>
              {button("上传新修订", async () => {
                setModule("知识库管理");
                setMessage(
                  "上传文件后，在“换版目标”中选择此文档。",
                );
              })}
              {button("停用文档", async () => {
                await request(
                  `/documents/${selectedDocument.document_id}/policy`,
                  {
                    permissions: selectedDocument.permissions,
                    deleted: true,
                    expected_version: data.revision,
                  },
                  "PATCH",
                );
                setSelectedDocument(null);
                setStructure([]);
              })}
              {selectedDocument.filename
                .toLowerCase()
                .endsWith(".pdf") &&
                button(
                  selectedDocument.permissions.external_parser
                    ? "撤销 MinerU 解析许可"
                    : "允许发送原件至 MinerU",
                  async () => {
                    await request(
                      `/documents/${selectedDocument.document_id}/policy`,
                      {
                        permissions: {
                          ...selectedDocument.permissions,
                          external_parser:
                            !selectedDocument.permissions
                              .external_parser,
                        },
                        deleted: selectedDocument.deleted,
                        expected_version: data.revision,
                      },
                      "PATCH",
                    );
                    setSelectedDocument(null);
                    setStructure([]);
                    setMessage("解析许可已更新。");
                  },
                )}
            </div>
            <form
              className={styles.toolbar}
              onSubmit={(event) => {
                event.preventDefault();
                const form = new FormData(event.currentTarget);
                void run(async () => {
                  const updated = await request<{
                    revision: number;
                  }>(
                    `/documents/${selectedDocument.document_id}`,
                    {
                      title: form.get("title"),
                      folder: form.get("folder"),
                      tags: (form.get("tags") as string)
                        .split(/[，,]/)
                        .map((item) => item.trim())
                        .filter(Boolean),
                      expected_version: data.revision,
                    },
                    "PATCH",
                  );
                  setEditVersion(updated.revision);
                  setSelectedDocument(
                    (current) =>
                      current && {
                        ...current,
                        title: String(
                          form.get("title") as string,
                        ),
                      },
                  );
                  setMessage(
                    "文档信息已更新，原件及引用保持不变。",
                  );
                });
              }}
              key={selectedDocument.document_id}
            >
              <input
                name="title"
                aria-label="文档名称"
                defaultValue={selectedDocument.title}
                required
              />
              <input
                name="folder"
                aria-label="逻辑目录"
                placeholder="逻辑目录"
                defaultValue={selectedDocument.folder ?? ""}
              />
              <input
                name="tags"
                aria-label="标签"
                placeholder="标签，以逗号分隔"
                defaultValue={
                  selectedDocument.tags?.join("，") ?? ""
                }
              />
              <button disabled={busy} className={styles.button}>
                保存信息
              </button>
            </form>
          </details>
        </>
      )}
    </LibraryDocumentDialog>
  );
  const readerTitle = read && `${read.wiki ? "知识页面" : read.location.edited ? "人工编辑分块" : "原文核对"} · ${read.title}`;
  const readerBody = read && data && (
    <div className={styles.readerBody}>
      {read.wiki ? (
        <MarkdownRenderer content={read.content} />
      ) : (
        <pre className={styles.preview}>{read.content}</pre>
      )}
      <LibraryWikiNavigation
        hit={read}
        disabled={busy}
        onNavigate={(reference) =>
          void run(() => inspectReference(reference))
        }
      />
      {read.location.page &&
        read.metadata.filename.toLowerCase().endsWith(".pdf") &&
        button("查看原件页面", async () => {
          const result = await request<{ image: string }>(
            "/page-image",
            read.reference,
            undefined,
            read.reference.scope,
          );
          setPageImage({
            reference: referenceKey(read.reference),
            image: result.image,
          });
        })}
      {pageImage?.reference === referenceKey(read.reference) && (
        <figure>
          {/* Native img is required for an authenticated, in-memory data URL. */}
          {}
          <img
            src={pageImage.image}
            alt={`原件第 ${read.location.page} 页`}
            className={styles.pageImage}
          />
          <figcaption>
            第 {read.location.page} 页 · 数值、符号和图表须核对原图
          </figcaption>
        </figure>
      )}
      {!contentSearch && read.metadata.contract && (
        <>
          <p>
            模板能力：
            {read.metadata.contract.mode === "fillable"
              ? "字段契约"
              : "章节参考"}
          </p>
          {field(
            "目标项目",
            <select
              value={projectId}
              onChange={(event) => setProjectId(event.target.value)}
            >
              <option value="">选择项目</option>
              {projects.data?.map((project) => (
                <option
                  key={project.project_id}
                  value={project.project_id}
                >
                  {project.name}
                </option>
              ))}
            </select>,
          )}
          {button(
            "生成候选草稿",
            async () => {
              const signal = controller.current?.signal;
              await request(
                "/template-grant",
                read.reference,
                undefined,
                read.reference.scope,
              );
              const identity =
                projectId + referenceKey(read.reference);
              const key = keys.current.get(identity) ?? createId();
              keys.current.set(identity, key);
              const response = await apiJson<{ title: string }>(
                `/api/ndt/projects/${projectId}/deliverables/candidate`,
                {
                  method: "POST",
                  signal,
                  headers: { "Idempotency-Key": key },
                  body: JSON.stringify({
                    kind:
                      read.metadata.document_type ===
                      "plan_template"
                        ? "plan"
                        : "report",
                    template_reference: read.reference,
                  }),
                },
              );
              if (signal?.aborted) return;
              keys.current.delete(identity);
              setMessage(
                `${response.title}已保存，可在成果中心查看。`,
              );
            },
            !projectId ||
              !read.metadata.contract.confirmed ||
              read.reference.generation !==
                (read.reference.scope === scope
                  ? data.active
                  : recall?.joint?.generation),
          )}
        </>
      )}
    </div>
  );

  return (
    <div className={styles.workspace}>
      <main className={styles.main}>
        <header className={styles.header}>
          <h1>{libraryHome ? "知识库" : activeModule}</h1>
          <div className={styles.headerActions}>
            {admin && (
              <label>
                管理范围{" "}
                <select
                  aria-label="管理范围"
                  value={scope}
                  onChange={(event) => onScope(event.target.value as Scope)}
                >
                  <option value="private">我的知识库</option>
                  <option value="public">公共知识库</option>
                </select>
              </label>
            )}
            <DropdownMenu.Root>
              <DropdownMenu.Trigger className={styles.button}>
                高级工具 <ChevronDownIcon size={14} aria-hidden="true" />
              </DropdownMenu.Trigger>
              <DropdownMenu.Portal>
                <DropdownMenu.Content
                  className={styles.actionMenu}
                  align="end"
                  sideOffset={6}
                >
                  {librarySections
                    .filter(({ id }) => id === "overview" || id === "maintenance")
                    .map(({ id, label }) => (
                      <DropdownMenu.Item key={id} asChild>
                        <Link href={sectionHref(params, id)}>{label}</Link>
                      </DropdownMenu.Item>
                    ))}
                  {admin && (
                    <DropdownMenu.Item asChild>
                      <Link href={sectionHref(params, "standards-update")}>
                        标准库更新
                      </Link>
                    </DropdownMenu.Item>
                  )}
                </DropdownMenu.Content>
              </DropdownMenu.Portal>
            </DropdownMenu.Root>
            {activeModule === "知识库管理" && (
              <label
                className={`${styles.primary} ${styles.filePicker}`}
                data-disabled={busy || !catalog.data}
              >
                上传资料
                <input
                  className={styles.fileInput}
                  aria-label="上传资料"
                  type="file"
                  accept=".pdf,.docx,.txt,.md,.markdown"
                  multiple
                  disabled={busy || !catalog.data}
                  onChange={(event) => {
                    const files = Array.from(event.target.files ?? []);
                    event.target.value = "";
                    if (!files.length) return;
                    if (files.length + selections.length > 20) {
                      setError("每批最多 20 份文件");
                      return;
                    }
                    setPendingFiles(files);
                    setDocumentVersion(null);
                    setError("");
                    importDialog.current?.showModal();
                  }}
                />
              </label>
            )}
          </div>
          <nav className={styles.libraryTabs} aria-label="知识库视图">
            {primaryLibrarySections.map(({ id, label }) => (
              <Link
                key={id}
                href={sectionHref(params, id)}
                aria-current={activeSection.id === id ? "page" : undefined}
              >
                {id === "documents" ? "资料列表" : label}
              </Link>
            ))}
          </nav>
        </header>
        {busy && <p role="status">正在处理…</p>}
        {error && (
          <p role="alert" className={`${styles.notice} ${styles.error}`}>
            {error}
          </p>
        )}
        {message && (
          <p role="status" className={styles.notice}>
            {message}
          </p>
        )}
        {catalog.isPending && <p role="status">正在加载知识库…</p>}
        {catalog.isError && (
          <div role="alert" className={styles.notice}>
            知识库读取失败。
            {button("重新加载", async () => {
              await catalog.refetch();
            })}
          </div>
        )}
        {data && (
          <>
            {contentSearch && (
              <LibraryContentSearch
                owner={owner}
                scope={scope}
                active={data.active}
                revision={data.revision}
                busy={busy}
                onOpen={(hit) => void run(() => inspectHit(hit))}
              />
            )}
            {activeModule === "概览" && (
              <>
                {scope === "public" && (
                  <p className={styles.step}>
                    公共迁入标准库 ·{" "}
                    {corpusVersions.isError
                      ? "状态读取失败"
                      : corpusVersions.isPending
                        ? "读取状态中"
                        : corpusVersions.data?.active_digest
                          ? "已启用"
                          : "未启用"}{" "}
                    <button
                      type="button"
                      className={styles.button}
                      disabled={busy}
                      onClick={() => {
                        setRecallSource("standards");
                        setModule("召回测试");
                      }}
                    >
                      标准检索测试
                    </button>
                  </p>
                )}
                <div className={styles.counts}>
                  <span>
                    <strong>
                      {inventory.filter((doc) => !doc.deleted).length}
                    </strong>
                    文档库已收录
                  </span>
                  <span>
                    <strong>{pendingJobs.length}</strong>
                    待处理任务
                  </span>
                  <span>
                    <strong>
                      {data.documents.filter((doc) => !doc.deleted).length}
                    </strong>
                    文档库已启用
                  </span>
                  <span>
                    <strong>{data.test_sets.length}</strong>测试集
                  </span>
                </div>
                <div className={styles.grid}>
                  <section>
                    <h2>资料分类</h2>
                    {Object.entries(data.types).map(([kind, name]) => (
                      <p className={styles.step} key={kind}>
                        {name}{" "}
                        <strong>
                          {
                            inventory.filter(
                              (doc) =>
                                doc.document_type === kind && !doc.deleted,
                            ).length
                          }
                        </strong>
                      </p>
                    ))}
                  </section>
                  <section>
                    <h2>待处理事项</h2>
                    {pendingJobs.slice(0, 5).map((job) => (
                      <p className={styles.step} key={job.id}>
                        {stateNames[job.state]} ·{" "}
                        {job.created_at.slice(0, 19).replace("T", " ")}
                        {job.result && (
                          <button
                            className={styles.button}
                            disabled={busy}
                            onClick={() =>
                              openDocuments(job.result!.generation)
                            }
                          >
                            预览
                          </button>
                        )}
                      </p>
                    ))}
                    {!pendingJobs.length && !!inventory.length && (
                      <p className={styles.muted}>暂无待处理事项。</p>
                    )}
                    {!inventory.length && !pendingJobs.length && (
                      <div className={styles.empty}>
                        文档库暂无资料
                        <div className={styles.toolbar}>
                          <button
                            className={styles.primary}
                            onClick={() => setModule("知识库管理")}
                          >
                            导入资料
                          </button>
                        </div>
                      </div>
                    )}
                  </section>
                </div>
                <h2>最近动态</h2>
                {data.events.length ? (
                  data.events.slice(0, 8).map((event) => (
                    <p key={event.id} className={styles.step}>
                      {eventNames[event.action] ?? event.action}{" "}
                      <span className={styles.muted}>
                        {event.created_at.slice(0, 19).replace("T", " ")}
                      </span>
                    </p>
                  ))
                ) : (
                  <p className={styles.muted}>暂无维护记录。</p>
                )}
              </>
            )}
            {activeModule === "知识库管理" && (
              <>
                <dialog
                  ref={importDialog}
                  className={styles.importDialog}
                  aria-labelledby="import-title"
                  onCancel={(event) => {
                    if (busy) event.preventDefault();
                  }}
                  onClose={() => {
                    setPendingFiles([]);
                    setUploadMethod(null);
                  }}
                >
                  <h2 id="import-title">上传 {pendingFiles.length} 份资料</h2>
                  <ul className={styles.importNames}>
                    {pendingFiles.map((item, index) => (
                      <li key={index}>{item.name}</li>
                    ))}
                  </ul>
                  {field(
                    "资料来源",
                    <select
                      value={authorization}
                      disabled={busy}
                      onChange={(event) => setAuthorization(event.target.value)}
                    >
                      <option value="自有资料">自有资料</option>
                      <option value="已获授权资料">已获授权资料</option>
                      <option value="公开许可资料">公开许可资料</option>
                    </select>,
                  )}
                  <p className={styles.muted}>上传即确认有权保存原文。</p>
                  {error && (
                    <p role="alert" className={styles.error}>
                      {error}
                    </p>
                  )}
                  <div className={styles.dialogActions}>
                    <button
                      type="button"
                      className={styles.button}
                      disabled={busy}
                      onClick={() => importDialog.current?.close()}
                    >
                      取消
                    </button>
                    <button
                      type="button"
                      className={styles.primary}
                      disabled={busy || !pendingFiles.length}
                      onClick={() => void uploadFiles()}
                    >
                      {busy ? "正在上传…" : "确认上传"}
                    </button>
                  </div>
                </dialog>
                {uploads
                  .filter((upload) => upload.error)
                  .map((upload) => (
                    <p
                      role="alert"
                      className={styles.notice}
                      key={upload.upload_id}
                    >
                      {upload.filename}：{upload.error}
                    </p>
                  ))}
                {!!selections.length && (
                  <section className={styles.fileList} aria-label="待整理资料">
                    <h2>待整理资料</h2>
                    {selections.map((item, index) => (
                      <div
                        className={styles.fileRow}
                        data-selected={
                          configurationOpen && index === selectedFile
                        }
                        key={item.upload_id}
                      >
                        <div className={styles.fileName}>
                          {item.title}
                          <small className={styles.fileDetail}>
                            {uploadIssue(item) ||
                              data.types[item.document_type]}
                          </small>
                        </div>
                        <button
                          type="button"
                          className={styles.textButton}
                          disabled={busy}
                          aria-label={`${item.title}的资料设置`}
                          onClick={() => openUploadSettings(index)}
                        >
                          资料设置
                        </button>
                        <button
                          type="button"
                          className={styles.textButton}
                          disabled={busy}
                          aria-label={`移除 ${item.title}`}
                          onClick={() => {
                            setSelections((items) =>
                              items.filter((_, position) => position !== index),
                            );
                            setUploads((items) =>
                              items.filter(
                                (upload) => upload.upload_id !== item.upload_id,
                              ),
                            );
                            setSelectedFile(0);
                            setPreview(null);
                            setParameterError("");
                          }}
                        >
                          移除
                        </button>
                      </div>
                    ))}
                  </section>
                )}
                {file && configurationOpen && (
                  <ReaderDialog
                    title="资料设置"
                    className={styles.buildDialog}
                    closeLabel="关闭资料设置"
                    onClose={() => {
                      setConfigurationOpen(false);
                      setParameterError("");
                    }}
                  >
                    <div className={styles.readerBody}>
                      <fieldset
                        disabled={busy}
                        className={styles.parameterFields}
                      >
                        <div className={styles.parameterGrid}>
                          {field(
                            "资料类型",
                            <select
                              value={file.document_type}
                              onChange={(event) => {
                                const kind = event.target.value as DocType;
                                changeFile({
                                  document_type: kind,
                                  method: kind.endsWith("template")
                                    ? "wiki"
                                    : file.method === "wiki"
                                      ? "chunks"
                                      : file.method,
                                  standard:
                                    kind === "standard"
                                      ? {
                                          standard_number: "",
                                          edition: file.edition,
                                          title: file.title,
                                          source:
                                            file.permissions
                                              .authorization_source,
                                          method: "",
                                          status: "unknown",
                                          status_source: null,
                                          status_checked_on: null,
                                          license: file.permissions,
                                        }
                                      : null,
                                  confirmed: false,
                                });
                              }}
                            >
                              {Object.entries(data.types).map(([key, name]) => (
                                <option value={key} key={key}>
                                  {name}
                                </option>
                              ))}
                            </select>,
                          )}
                          {field(
                            "资料名称",
                            <input
                              value={file.title}
                              onChange={(event) =>
                                changeFile({
                                  title: event.target.value,
                                  ...(file.standard
                                    ? {
                                        standard: {
                                          ...file.standard,
                                          title: event.target.value,
                                        },
                                      }
                                    : {}),
                                })
                              }
                            />,
                          )}
                          {field(
                            "资料版次",
                            <input
                              value={file.edition}
                              onChange={(event) =>
                                changeFile({
                                  edition: event.target.value,
                                  ...(file.standard
                                    ? {
                                        standard: {
                                          ...file.standard,
                                          edition: event.target.value,
                                        },
                                      }
                                    : {}),
                                })
                              }
                            />,
                          )}
                          {file.standard && (
                            <>
                              {field(
                                "标准编号",
                                <input
                                  required
                                  maxLength={120}
                                  value={file.standard.standard_number}
                                  onChange={(event) =>
                                    changeFile({
                                      standard: {
                                        ...file.standard!,
                                        standard_number: event.target.value,
                                      },
                                    })
                                  }
                                />,
                              )}
                              {field(
                                "试验方法（名称或编号）",
                                <input
                                  required
                                  maxLength={160}
                                  value={file.standard.method}
                                  onChange={(event) =>
                                    changeFile({
                                      standard: {
                                        ...file.standard!,
                                        method: event.target.value,
                                      },
                                    })
                                  }
                                />,
                              )}
                            </>
                          )}
                        </div>
                      </fieldset>
                      {selectedUpload?.filename
                        .toLowerCase()
                        .endsWith(".pdf") &&
                        file.method !== "visual" && (
                          <fieldset
                            disabled={busy}
                            className={styles.parameterFields}
                          >
                            <h2>PDF 解析授权</h2>
                            <label className={styles.check}>
                              <input
                                type="checkbox"
                                checked={
                                  file.standard?.license.external_parser ??
                                  file.permissions.external_parser ??
                                  false
                                }
                                onChange={(event) => {
                                  const permissions = {
                                    ...file.permissions,
                                    external_parser: event.target.checked,
                                  };
                                  changeFile({
                                    permissions,
                                    ...(file.standard
                                      ? {
                                          standard: {
                                            ...file.standard,
                                            license: {
                                              ...file.standard.license,
                                              external_parser:
                                                event.target.checked,
                                            },
                                          },
                                        }
                                      : {}),
                                  });
                                }}
                              />
                              允许将原件发送至已配置的 MinerU 服务解析
                            </label>
                            {data.capabilities?.mineru === false && (
                              <p className={styles.notice}>
                                PDF 解析服务尚未配置，请联系管理员。
                              </p>
                            )}
                          </fieldset>
                        )}
                      {(file.method === "llm_wiki" ||
                        (file.method === "graph" &&
                          file.parameters.graph_extraction === "model")) && (
                        <label className={styles.check}>
                          <input
                            type="checkbox"
                            checked={
                              file.standard?.license.external_model ??
                              file.permissions.external_model
                            }
                            onChange={(event) => {
                              const permissions = {
                                ...file.permissions,
                                external_model: event.target.checked,
                              };
                              changeFile({
                                permissions,
                                ...(file.standard
                                  ? {
                                      standard: {
                                        ...file.standard,
                                        license: {
                                          ...file.standard.license,
                                          external_model: event.target.checked,
                                        },
                                      },
                                    }
                                  : {}),
                              });
                            }}
                          />
                          {file.method === "llm_wiki"
                            ? "允许已配置的模型处理此资料以生成知识页面"
                            : "允许已配置的模型处理此资料以提取图谱"}
                        </label>
                      )}
                      {file.method === "wiki" && (
                        <fieldset
                          disabled={busy}
                          className={styles.parameterFields}
                        >
                          <h2>模板字段与来源</h2>
                          {file.fields.length ? (
                            <div className={styles.scroll}>
                              <table className={styles.table}>
                                <thead>
                                  <tr>
                                    <th>字段</th>
                                    <th>类型／单位</th>
                                    <th>允许来源</th>
                                    <th>来源键</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {file.fields.map((item, index) => {
                                    const update = (patch: Partial<Field>) =>
                                      changeFile({
                                        fields: file.fields.map(
                                          (old, position) =>
                                            position === index
                                              ? { ...old, ...patch }
                                              : old,
                                        ),
                                        confirmed: false,
                                      });
                                    return (
                                      <tr key={item.name}>
                                        <td>{item.name}</td>
                                        <td>
                                          <select
                                            aria-label={`${item.name}类型`}
                                            value={item.kind}
                                            onChange={(event) =>
                                              update({
                                                kind: event.target
                                                  .value as Field["kind"],
                                              })
                                            }
                                          >
                                            <option value="text">文字</option>
                                            <option value="number">数值</option>
                                            <option value="date">日期</option>
                                          </select>
                                          <input
                                            aria-label={`${item.name}单位`}
                                            value={item.unit}
                                            placeholder="单位"
                                            onChange={(event) =>
                                              update({
                                                unit: event.target.value,
                                              })
                                            }
                                          />
                                        </td>
                                        <td>
                                          <select
                                            aria-label={`${item.name}来源`}
                                            value={item.source}
                                            onChange={(event) =>
                                              update({
                                                source: event.target
                                                  .value as Field["source"],
                                              })
                                            }
                                          >
                                            <option value="manual">
                                              待人工补充
                                            </option>
                                            <option value="project">
                                              项目记录
                                            </option>
                                            <option value="equipment">
                                              设备资料
                                            </option>
                                            <option value="result">
                                              已确认结果
                                            </option>
                                            <option value="evidence">
                                              规范依据
                                            </option>
                                          </select>
                                        </td>
                                        <td>
                                          <input
                                            aria-label={`${item.name}来源键`}
                                            value={item.source_key}
                                            disabled={item.source === "manual"}
                                            onChange={(event) =>
                                              update({
                                                source_key: event.target.value,
                                              })
                                            }
                                          />
                                        </td>
                                      </tr>
                                    );
                                  })}
                                </tbody>
                              </table>
                            </div>
                          ) : (
                            <p className={styles.notice}>未检测到模板字段</p>
                          )}
                          <label className={styles.check}>
                            <input
                              type="checkbox"
                              checked={file.confirmed}
                              onChange={(event) =>
                                changeFile({
                                  confirmed: event.target.checked,
                                })
                              }
                            />
                            确认字段与来源（示例不作为事实）
                          </label>
                        </fieldset>
                      )}
                      <details className={styles.advanced}>
                        <summary>高级设置</summary>
                        {field(
                          "整理方式",
                          <select
                            value={file.method}
                            disabled={busy}
                            onChange={(event) => {
                              const method = event.target
                                .value as Selection["method"];
                              setParameterError("");
                              changeFile({
                                method,
                                confirmed: false,
                                parameters: {
                                  ...file.parameters,
                                  chunk_strategy:
                                    method === "chunks"
                                      ? file.parameters.chunk_strategy
                                      : "structure",
                                  ...(method === "graph"
                                    ? {
                                        graph_extraction:
                                          file.parameters.graph_extraction ??
                                          "model",
                                      }
                                    : {}),
                                },
                                ...(method === "wiki" &&
                                !file.document_type.endsWith("template")
                                  ? { document_type: "plan_template" }
                                  : {}),
                              });
                            }}
                          >
                            {data.methods.map((method) => (
                              <option
                                key={method.id}
                                value={method.id}
                                disabled={
                                  !method.available ||
                                  (file.document_type === "standard" &&
                                    method.id === "wiki")
                                }
                              >
                                {method.name}
                                {!method.available ? "（暂不可用）" : ""}
                              </option>
                            ))}
                          </select>,
                        )}
                        <LibraryBuildParameters
                          key={`${file.upload_id}:${file.method}`}
                          method={file.method}
                          value={file.parameters}
                          disabled={busy}
                          capabilities={data.capabilities}
                          onInvalid={setParameterError}
                          onChange={(parameters) => changeFile({ parameters })}
                          onReset={() => {
                            changeFile({
                              parameters: { ...defaultParameters, pages: [] },
                            });
                            setParameterError("");
                          }}
                          templateType={file.document_type}
                          onTemplateType={(document_type) =>
                            changeFile({ document_type, confirmed: false })
                          }
                          externalEmbedding={
                            file.permissions.external_embedding
                          }
                          onExternalEmbedding={(enabled) => {
                            const permissions = {
                              ...file.permissions,
                              external_embedding: enabled,
                            };
                            changeFile({
                              permissions,
                              ...(file.standard
                                ? {
                                    standard: {
                                      ...file.standard,
                                      license: {
                                        ...file.standard.license,
                                        external_embedding: enabled,
                                      },
                                    },
                                  }
                                : {}),
                            });
                          }}
                        />
                        {file.method === "chunks" && (
                          <section
                            className={styles.parameters}
                            aria-label="RAG 检索设置"
                          >
                            <h3>RAG 检索设置</h3>
                            <EmbeddingProfileSelect
                              owner={owner}
                              scope={scope}
                              value={embeddingProfile}
                              disabled={busy}
                              onChange={(value) => {
                                setEmbeddingProfile(value);
                                setPreview(null);
                              }}
                            />
                            <LibraryRetrievalParameters
                              value={buildSettings}
                              capabilities={data.capabilities}
                              disabled={busy}
                              onChange={(value) => {
                                setBuildRetrieval(value);
                                setPreview(null);
                                if (
                                  ["semantic", "hybrid"].includes(
                                    value.strategy,
                                  )
                                )
                                  changeFile({
                                    parameters: {
                                      ...file.parameters,
                                      semantic_index: true,
                                    },
                                  });
                              }}
                            />
                          </section>
                        )}
                        <fieldset
                          disabled={busy}
                          className={styles.parameterFields}
                        >
                          <div className={styles.parameterGrid}>
                            {field(
                              "换版目标",
                              <select
                                value={
                                  file.document_id ??
                                  (file.independent ? "independent" : "")
                                }
                                onChange={(event) =>
                                  changeFile({
                                    document_id:
                                      event.target.value &&
                                      event.target.value !== "independent"
                                        ? event.target.value
                                        : undefined,
                                    independent:
                                      event.target.value === "independent",
                                  })
                                }
                              >
                                <option value="">自动检查重复</option>
                                <option value="independent">
                                  作为独立文档
                                </option>
                                {data.documents.map((doc) => (
                                  <option
                                    value={doc.document_id}
                                    key={doc.document_id}
                                  >
                                    {doc.title}
                                  </option>
                                ))}
                              </select>,
                            )}
                            {file.standard && (
                              <>
                                {field(
                                  "状态",
                                  <select
                                    value={file.standard.status}
                                    onChange={(event) =>
                                      changeFile({
                                        standard: {
                                          ...file.standard!,
                                          status: event.target
                                            .value as NonNullable<
                                            Selection["standard"]
                                          >["status"],
                                        },
                                      })
                                    }
                                  >
                                    <option value="unknown">待核验</option>
                                    <option value="current">现行</option>
                                    <option value="superseded">已替代</option>
                                    <option value="withdrawn">已废止</option>
                                  </select>,
                                )}
                                {file.standard.status !== "unknown" && (
                                  <>
                                    {field(
                                      "状态核验来源",
                                      <input
                                        value={
                                          file.standard.status_source ?? ""
                                        }
                                        onChange={(event) =>
                                          changeFile({
                                            standard: {
                                              ...file.standard!,
                                              status_source: event.target.value,
                                            },
                                          })
                                        }
                                      />,
                                    )}
                                    {field(
                                      "核验日期",
                                      <input
                                        type="date"
                                        value={
                                          file.standard.status_checked_on ?? ""
                                        }
                                        onChange={(event) =>
                                          changeFile({
                                            standard: {
                                              ...file.standard!,
                                              status_checked_on:
                                                event.target.value,
                                            },
                                          })
                                        }
                                      />,
                                    )}
                                  </>
                                )}
                              </>
                            )}
                          </div>
                          {file.method !== "llm_wiki" &&
                            !(
                              file.method === "graph" &&
                              file.parameters.graph_extraction === "model"
                            ) && (
                              <label className={styles.check}>
                                <input
                                  type="checkbox"
                                  checked={file.permissions.external_model}
                                  onChange={(event) => {
                                    const permissions = {
                                      ...file.permissions,
                                      external_model: event.target.checked,
                                    };
                                    changeFile({
                                      permissions,
                                      ...(file.standard
                                        ? {
                                            standard: {
                                              ...file.standard,
                                              license: permissions,
                                            },
                                          }
                                        : {}),
                                    });
                                  }}
                                />
                                允许智能体将检索证据用于模型回答
                              </label>
                            )}
                        </fieldset>
                        {!!data.generations.length &&
                          field(
                            "构建基础版本",
                            <select
                              disabled={busy}
                              value={base}
                              onChange={(event) => {
                                setBase(event.target.value);
                                setPreview(null);
                              }}
                            >
                              {generations}
                            </select>,
                          )}
                      </details>
                    </div>
                    <footer className={styles.readerFooter}>
                      <div className={styles.dialogActions}>
                        <button
                          className={styles.primary}
                          disabled={busy || Boolean(parameterError)}
                          onClick={() => setConfigurationOpen(false)}
                        >
                          完成
                        </button>
                      </div>
                    </footer>
                  </ReaderDialog>
                )}
                {!!selections.length && !preview && (
                  <div className={styles.toolbar}>
                    {incompleteUpload !== -1 ? (
                      <button
                        type="button"
                        className={styles.primary}
                        disabled={busy}
                        onClick={() => openUploadSettings(incompleteUpload)}
                      >
                        检查资料设置
                      </button>
                    ) : recoverableParse ? (
                      button(
                        "检查解析进度",
                        async () => {
                          const recovered = await request<Preview>(
                            "/parses/recover",
                            recoverableParse,
                          );
                          setPreview(recovered);
                          setParseRecovery(null);
                          setMessage("解析已完成，请核对资料内容");
                        },
                        false,
                        true,
                      )
                    ) : (
                      button(
                        "查看内容预览",
                        async () => {
                          const body = buildRequest();
                          try {
                            setPreview(
                              await request<Preview>("/preview", body),
                            );
                          } catch (failure) {
                            if (
                              failure instanceof Error &&
                              /MinerU.*(待核验|正在进行)/.test(failure.message)
                            )
                              setParseRecovery(body);
                            throw failure;
                          }
                        },
                        Boolean(parameterError),
                        true,
                      )
                    )}
                  </div>
                )}
                {preview && (
                  <section>
                    <h2>确认资料内容</h2>
                    {preview.files.map((doc) => (
                      <article className={styles.panel} key={doc.document_id}>
                        <h3>
                          {doc.title} · {changeNames[doc.change]}
                        </h3>
                        {doc.warnings.map((warning) => (
                          <p key={warning} className={styles.notice}>
                            {warning}
                          </p>
                        ))}
                        {doc.blocks?.slice(0, 8).map((block) => (
                          <details key={block.anchor}>
                            <summary>{block.title}</summary>
                            <pre className={styles.preview}>{block.text}</pre>
                          </details>
                        ))}
                        <details className={styles.advanced}>
                          <summary>处理详情</summary>
                          <p>
                            {doc.blocks?.length}
                            {doc.method === "graph"
                              ? " 份原文"
                              : doc.parameters?.chunk_strategy ===
                                  "parent_child"
                                ? ` 个父块 · ${doc.blocks?.reduce((total, block) => total + (block.child_count ?? 0), 0)} 个检索子块`
                                : " 个结构块"}
                            {doc.method !== "graph" &&
                              `，${doc.reused_blocks} 个正文可复用`}
                            {doc.parser === "pdf:mineru" &&
                              " · MinerU Markdown"}
                          </p>
                          {doc.graph_prompt && (
                            <p>抽取模板：{doc.graph_prompt.label}</p>
                          )}
                        </details>
                      </article>
                    ))}
                    <div className={styles.toolbar}>
                      <button
                        className={styles.button}
                        disabled={busy}
                        onClick={() => setPreview(null)}
                      >
                        返回调整
                      </button>
                      {unconfirmedTemplate !== -1 ? (
                        <button
                          type="button"
                          className={styles.primary}
                          disabled={busy}
                          onClick={() =>
                            openUploadSettings(unconfirmedTemplate)
                          }
                        >
                          确认模板字段
                        </button>
                      ) : (
                        button(
                          "开始整理",
                          async () => {
                            await request<Job>("/builds", {
                              preview_id: preview.preview_id,
                              request: preview.request,
                            });
                            setPreview(null);
                            setSelections([]);
                            setUploads((items) =>
                              items.filter((item) => item.error),
                            );
                            setSelectedFile(0);
                            setBase("");
                            setBuildRetrieval(null);
                            setEmbeddingProfile("");
                            setMessage("已提交整理，可在本页查看进度");
                          },
                          Boolean(parameterError),
                          true,
                        )
                      )}
                    </div>
                  </section>
                )}
              </>
            )}
            {activeModule === "知识库管理" && (
              <>
                {pendingJobs.length > 0 && (
                  <details className={styles.pendingJobs}>
                    <summary>
                      资料处理（{pendingJobs.length}）
                      {pendingJobs.some((job) => job.state === "testable")
                        ? " · 有资料待确认启用"
                        : pendingJobs.some((job) =>
                              ["failed", "interrupted"].includes(job.state),
                            )
                          ? " · 有任务需要处理"
                          : " · 正在整理"}
                    </summary>
                    {renderPendingJobs(data)}
                  </details>
                )}
                {documentVersion !== null && (
                  <div className={styles.toolbar}>
                    <span className={styles.muted}>正在预览构建记录</span>
                    <button
                      className={styles.textButton}
                      onClick={() => setDocumentVersion(null)}
                    >
                      返回全部资料
                    </button>
                  </div>
                )}
                <div className={styles.documentSearch}>
                  <SearchIcon size={16} aria-hidden="true" />
                  <input
                    type="search"
                    aria-label="搜索资料"
                    placeholder="搜索资料名称或标准编号"
                    value={documentFilter}
                    onChange={(event) => setDocumentFilter(event.target.value)}
                  />
                </div>
                {(documentVersion !== null || !data.inventory) &&
                documentGeneration &&
                documents.isPending ? (
                  <p role="status">正在加载文档…</p>
                ) : documents.isError &&
                  (documentVersion !== null || !data.inventory) ? (
                  <div role="alert">
                    文档读取失败。
                    {button("重新读取文档", async () => {
                      await documents.refetch();
                    })}
                  </div>
                ) : !filteredDocuments.length ? (
                  <p className={styles.empty}>
                    {normalizedFilter && visibleDocuments?.length
                      ? "没有匹配的资料，请换个关键词试试。"
                      : documentVersion
                        ? "此版本暂无资料"
                        : "暂无资料，可点击右上角上传资料。"}
                  </p>
                ) : (
                  <div className={styles.scroll}>
                    <table className={styles.table}>
                      <thead>
                        <tr>
                          <th scope="col">资料名称</th>
                          <th scope="col">状态</th>
                          <th scope="col">操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {filteredDocuments.map((doc) => {
                          const state = doc.deleted
                            ? "disabled"
                            : doc.generation === data.active
                              ? "active"
                              : pendingGenerations.some(
                                    (item) => item.id === doc.generation,
                                  )
                                ? "pending"
                                : "inactive";
                          return (
                            <tr
                              key={doc.document_id}
                              data-selected={
                                selectedDocument?.document_id === doc.document_id
                              }
                            >
                              <td>
                                <strong>{doc.title}</strong>
                                <small className={styles.documentMeta}>
                                  {[
                                    data.types[doc.document_type],
                                    doc.standard?.standard_number,
                                    doc.edition !== "未标注" ? doc.edition : null,
                                  ]
                                    .filter(Boolean)
                                    .join(" · ")}
                                </small>
                              </td>
                              <td>
                                <span className={styles.documentStatus} data-state={state}>
                                  {documentStates[state]}
                                </span>
                              </td>
                              <td>
                                <div className={styles.documentActions}>
                                  <button
                                    type="button"
                                    disabled={busy}
                                    aria-label={`阅读 ${doc.title}`}
                                    onClick={() => void run(() => inspect(doc))}
                                  >
                                    阅读
                                  </button>
                                  <DropdownMenu.Root>
                                    <DropdownMenu.Trigger
                                      disabled={busy}
                                      aria-label={`${doc.title}的更多操作`}
                                    >
                                      更多{" "}
                                      <ChevronDownIcon
                                        size={12}
                                        aria-hidden="true"
                                      />
                                    </DropdownMenu.Trigger>
                                    <DropdownMenu.Portal>
                                      <DropdownMenu.Content
                                        className={styles.actionMenu}
                                        align="end"
                                        sideOffset={6}
                                      >
                                        <DropdownMenu.Item
                                          onSelect={() =>
                                            void run(() => inspect(doc, true))
                                          }
                                        >
                                          资料设置
                                        </DropdownMenu.Item>
                                        {doc.method === "graph" && (
                                          <DropdownMenu.Item
                                            onSelect={() => openGraph(doc)}
                                          >
                                            查看图谱
                                          </DropdownMenu.Item>
                                        )}
                                        <DropdownMenu.Item
                                          className={styles.error}
                                          onSelect={() => {
                                            setError("");
                                            setDeletingDocument(doc);
                                          }}
                                        >
                                          删除资料
                                        </DropdownMenu.Item>
                                      </DropdownMenu.Content>
                                    </DropdownMenu.Portal>
                                  </DropdownMenu.Root>
                                </div>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
                {deletingDocument && (
                  <ReaderDialog
                    title="删除资料"
                    className={styles.deleteDialog}
                    closeLabel="取消删除"
                    onClose={() => {
                      if (!busy) {
                        setDeletingDocument(null);
                        setError("");
                      }
                    }}
                  >
                    <p className={styles.deleteFilename}>
                      {deletingDocument.title}
                    </p>
                    <p>
                      将永久删除原件、全部历史副本及相关分块、图谱、索引和缓存。此操作无法撤销。
                    </p>
                    {scope === "public" && (
                      <p>包含该资料的本地发行包也会删除。</p>
                    )}
                    {error && (
                      <p role="alert" className={styles.error}>
                        {error}
                      </p>
                    )}
                    <div className={styles.deleteActions}>
                      <button
                        className={styles.button}
                        disabled={busy}
                        onClick={() => {
                          setDeletingDocument(null);
                          setError("");
                        }}
                      >
                        取消
                      </button>
                      <button
                        className={`${styles.button} ${styles.dangerButton}`}
                        disabled={busy}
                        onClick={() =>
                          void run(async () => {
                            await request(
                              `/documents/${deletingDocument.document_id}`,
                              { expected_version: data.revision },
                              "DELETE",
                            );
                            const cached = (query: {
                              queryKey: readonly unknown[];
                            }) =>
                              typeof query.queryKey[0] === "string" &&
                              query.queryKey[0].startsWith("ndt-library") &&
                              query.queryKey[1] === owner &&
                              query.queryKey[2] === scope;
                            await queryClient.cancelQueries({
                              predicate: cached,
                            });
                            queryClient.removeQueries({
                              predicate: (query) =>
                                cached(query) &&
                                query.queryKey[0] !== "ndt-library",
                            });
                            setDeletingDocument(null);
                            setSelectedDocument(null);
                            setStructure([]);
                            setRead(null);
                            setRecall(null);
                            setPageImage(null);
                            setEvaluation(null);
                            setPreview(null);
                            setUploads([]);
                            setSelections([]);
                            setMarked([]);
                            setSavedCases([]);
                            setMessage("资料及相关缓存已删除");
                          })
                        }
                      >
                        {busy ? "正在删除…" : "永久删除"}
                      </button>
                    </div>
                  </ReaderDialog>
                )}
              </>
            )}
            {activeModule === "知识图谱" && (
              <LibraryGraph
                initialDocument={graphDocument}
                owner={owner}
                scope={scope}
                documents={inventory}
                active={data.active}
                revision={data.revision}
                busy={busy}
                onUpload={() => {
                  setUploadMethod("graph");
                  setModule("知识库管理");
                }}
                onRead={(reference) => void run(() => inspectReference(reference, "graph"))}
              />
            )}
            {admin && activeModule === "召回测试" && (
              <>
                {field(
                  "测试对象",
                  <select
                    value={recallSource}
                    disabled={busy}
                    onChange={(event) => {
                      setRead(null);
                      setRecallSource(
                        event.target.value === "standards"
                          ? "standards"
                          : "documents",
                      );
                    }}
                  >
                    <option value="documents">文档版本测试</option>
                    <option value="standards">已启用标准检索</option>
                  </select>,
                )}
                {recallSource === "standards" && (
                  <LibraryStandardsRecall
                    scope={scope}
                    busy={busy}
                    run={run}
                    request={request}
                  />
                )}
              </>
            )}
            {activeModule === "召回测试" && recallSource === "documents" && (
              <>
                <div className={styles.toolbar}>
                  {[
                    ["single", "单题"],
                    ["compare", "策略对比"],
                    ["set", "测试集"],
                  ].map(([value, name]) => (
                    <button
                      key={value}
                      className={
                        recallMode === value ? styles.primary : styles.button
                      }
                      onClick={() => setRecallMode(value!)}
                    >
                      {name}
                    </button>
                  ))}
                </div>
                <div className={styles.grid}>
                  <section>
                    {field(
                      "测试版本",
                      <select
                        value={generation}
                        onChange={(event) => {
                          setGeneration(event.target.value);
                          setTestRetrieval(null);
                          setRecall(null);
                          setRead(null);
                        }}
                      >
                        {generations}
                      </select>,
                    )}
                    {field(
                      "问题",
                      <textarea
                        value={query}
                        onChange={(event) => {
                          setQuery(event.target.value);
                          setLabelled(false);
                        }}
                        placeholder="输入需要核验的条款或模板问题"
                      />,
                    )}
                    {field(
                      "资料用途",
                      <select
                        value={purpose}
                        onChange={(event) =>
                          setPurpose(event.target.value as DocType | "")
                        }
                      >
                        <option value="">文档版本中的全部类型</option>
                        {Object.entries(data.types).map(([key, name]) => (
                          <option value={key} key={key}>
                            {key === "standard" ? "文档库中的标准" : name}
                          </option>
                        ))}
                      </select>,
                    )}
                    <details>
                      <summary>检索策略与筛选</summary>
                      <LibraryRetrievalParameters
                        value={recallSettings}
                        onChange={setTestRetrieval}
                        capabilities={data.capabilities}
                        disabled={busy}
                      />
                      <button
                        className={styles.textButton}
                        type="button"
                        onClick={() => setTestRetrieval(null)}
                      >
                        恢复此记录的检索设置
                      </button>
                      {recallMode !== "single" &&
                        field(
                          "对照候选（留空为同版本关键词基线）",
                          <select
                            value={comparisonGeneration}
                            onChange={(e) =>
                              setComparisonGeneration(e.target.value)
                            }
                          >
                            {generations}
                          </select>,
                        )}
                      {field(
                        "标准编号",
                        <input
                          value={number}
                          onChange={(event) => setNumber(event.target.value)}
                        />,
                      )}
                      {field(
                        "版本",
                        <input
                          value={edition}
                          onChange={(event) => setEdition(event.target.value)}
                        />,
                      )}
                      {field(
                        "检测日期",
                        <input
                          type="date"
                          value={validOn}
                          onChange={(event) => setValidOn(event.target.value)}
                        />,
                      )}
                    </details>
                    {admin && (
                      <label className={styles.check}>
                        <input
                          type="checkbox"
                          checked={joint}
                          onChange={(event) => {
                            setJoint(event.target.checked);
                            setSavedCases([]);
                          }}
                        />
                        公共库＋本人私人库联调
                      </label>
                    )}
                    <div className={styles.toolbar}>
                      {button(
                        "运行召回",
                        async () => {
                          const executed = searchRequest();
                          setRecall(
                            await request<Recall>("/recall", {
                              search: executed,
                              generation: generation || null,
                              compare: recallMode === "compare",
                              comparison_generation:
                                comparisonGeneration || null,
                              joint,
                            }),
                          );
                          setExecutedSearch(executed);
                          setMarked([]);
                          setLabelled(false);
                          setRead(null);
                        },
                        !query.trim() ||
                          Boolean(retrievalParameterError(recallSettings)),
                        true,
                      )}
                    </div>
                    {recall && executedSearch && !recall.joint && !joint && (
                      <>
                        <label className={styles.check}>
                          <input
                            type="checkbox"
                            checked={labelled}
                            onChange={(event) =>
                              setLabelled(event.target.checked)
                            }
                          />
                          已标注全部相关证据（无勾选表示应无依据）
                        </label>
                        {button("加入待保存题集", async () => {
                          setSavedCases((items) => [
                            ...items,
                            {
                              search: executedSearch,
                              expected: labelled ? marked : null,
                            },
                          ]);
                          setMessage("已加入待保存题集。");
                        })}
                      </>
                    )}
                    {recallMode === "set" && (
                      <>
                        <h2>测试集</h2>
                        {field(
                          "测试集名称",
                          <input
                            value={testName}
                            onChange={(event) =>
                              setTestName(event.target.value)
                            }
                          />,
                        )}
                        {button(
                          `保存 ${savedCases.length} 道题`,
                          async () => {
                            await request("/test-sets", {
                              name: testName,
                              cases: savedCases,
                            });
                            setSavedCases([]);
                          },
                          !testName.trim() || !savedCases.length || joint,
                        )}
                        {data.test_sets.map((test) => (
                          <div className={styles.step} key={test.id}>
                            {test.name} · {test.cases.length}题{" "}
                            {button("运行题集", async () => {
                              setEvaluation(
                                await request(
                                  `/test-sets/${test.id}/run?${new URLSearchParams({ ...(generation ? { generation } : {}), ...(comparisonGeneration ? { comparison_generation: comparisonGeneration } : {}) })}`,
                                  {},
                                ),
                              );
                            })}
                          </div>
                        ))}
                      </>
                    )}
                  </section>
                  <section>
                    {recall ? (
                      <>
                        {hits(recall, "命中证据")}
                        {recall.comparison && (
                          <>
                            {hits(recall.comparison, "关键词基线")}
                            <p className={styles.notice}>
                              {recall.comparison_note}
                            </p>
                          </>
                        )}
                        {recall.joint && hits(recall.joint, "另一路独立召回")}
                      </>
                    ) : (
                      <p className={styles.empty}>仅检索，不生成答案。</p>
                    )}
                    {evaluation && (
                      <p className={styles.notice}>
                        已标注 {evaluation.labelled} 题，未评测{" "}
                        {evaluation.unlabelled} 题；Recall@K：
                        {evaluation.recall_at_k === null
                          ? "未评测"
                          : evaluation.recall_at_k.toFixed(3)}
                        {evaluation.mrr_labelled != null &&
                          ` · 已标注题 MRR：${evaluation.mrr_labelled.toFixed(3)}`}
                        {evaluation.ndcg_labelled != null &&
                          ` · nDCG：${evaluation.ndcg_labelled.toFixed(3)}`}
                        {evaluation.p95_ms != null &&
                          ` · P95：${evaluation.p95_ms} ms`}
                        {evaluation.comparison &&
                          ` · 对照 ${evaluation.comparison.generation.slice(-6)} Recall@K：${evaluation.comparison.recall_at_k?.toFixed(3) ?? "未评测"}`}
                      </p>
                    )}
                  </section>
                </div>
              </>
            )}
            {activeModule === "更新与历史" && (
              <>
                {admin && scope === "public" && (
                  <LibraryPackages
                    data={data}
                    busy={busy}
                    request={request}
                    run={run}
                  />
                )}
                <h2>待处理更新</h2>
                {!pendingJobs.length && (
                  <p className={styles.empty}>暂无待处理更新。</p>
                )}
                {renderPendingJobs(data)}
                <h2>当前使用</h2>
                {data.active ? (
                  <div className={styles.toolbar}>
                    <span>
                      {data.documents.filter((doc) => !doc.deleted).length}{" "}
                      份资料已启用
                    </span>
                    <button
                      className={styles.button}
                      onClick={() => openDocuments(data.active!)}
                    >
                      查看资料
                    </button>
                  </div>
                ) : (
                  <p className={styles.muted}>尚未启用资料</p>
                )}
                <details className={styles.advanced}>
                  <summary>历史与构建记录（{data.generations.length}）</summary>
                  <table className={styles.table}>
                    <thead>
                      <tr>
                        <th>创建时间</th>
                        <th>状态</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.generations.map((item) => (
                        <tr key={item.id}>
                          <td>
                            {item.created_at.slice(0, 19).replace("T", " ")}
                          </td>
                          <td>
                            {data.active === item.id
                              ? "已启用"
                              : item.usage === "history"
                                ? "历史记录"
                                : item.status === "ready"
                                  ? "待启用"
                                  : (stateNames[item.status] ?? item.status)}
                          </td>
                          <td>
                            {item.status === "ready" && (
                              <button
                                className={styles.button}
                                disabled={busy}
                                onClick={() => openDocuments(item.id)}
                              >
                                预览
                              </button>
                            )}
                            {item.status === "ready" &&
                              button(
                                "恢复使用",
                                async () => {
                                  await request("/activation", {
                                    generation: item.id,
                                    expected_version: data.revision,
                                  });
                                },
                                item.id === data.active,
                              )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {data.history && data.history.total > data.history.limit && (
                    <div className={styles.toolbar} aria-label="历史记录分页">
                      <button
                        className={styles.button}
                        disabled={
                          busy || catalog.isFetching || historyOffset === 0
                        }
                        onClick={() =>
                          setHistoryOffset(
                            Math.max(0, historyOffset - data.history!.limit),
                          )
                        }
                      >
                        上一页历史
                      </button>
                      <span>
                        历史第{" "}
                        {Math.floor(historyOffset / data.history.limit) + 1}{" "}
                        页，共{" "}
                        {Math.ceil(data.history.total / data.history.limit)} 页
                      </span>
                      <button
                        className={styles.button}
                        disabled={
                          busy || catalog.isFetching || !data.history.has_more
                        }
                        onClick={() =>
                          setHistoryOffset(historyOffset + data.history!.limit)
                        }
                      >
                        下一页历史
                      </button>
                    </div>
                  )}
                </details>
                <details className={styles.advanced}>
                  <summary>构建记录</summary>
                  {data.jobs.map((job) => (
                    <div className={styles.step} key={job.id}>
                      <strong>
                        {job.superseded_by
                          ? "已有后续构建"
                          : job.result?.generation === data.active
                            ? "已启用"
                            : (stateNames[job.state] ?? job.state)}
                      </strong>
                      <span className={styles.muted}>
                        {" "}
                        · {job.created_at.slice(0, 19).replace("T", " ")}
                      </span>
                      {job.error && <p>当时的构建错误：{job.error}</p>}
                    </div>
                  ))}
                </details>
                <details className={styles.advanced}>
                  <summary>从旧知识库导入</summary>
                  {button("检查旧库", async () => {
                    setMigration(await request("/migration"));
                  })}
                  {migration && (
                    <>
                      {field(
                        "迁移资料授权来源",
                        <input
                          value={authorization}
                          onChange={(event) =>
                            setAuthorization(event.target.value)
                          }
                        />,
                      )}
                      {migration.files.map((item) => (
                        <p className={styles.step} key={item.legacy_path}>
                          {item.title}{" "}
                          {button(
                            "复制到待构建列表",
                            async () => {
                              const upload = await request<Upload>(
                                "/migration",
                                {
                                  legacy_path: item.legacy_path,
                                  authorization_source: authorization,
                                },
                              );
                              setUploads((items) => [...items, upload]);
                              if (!upload.error)
                                setSelections((items) => [
                                  ...items,
                                  selectionFromUpload(upload),
                                ]);
                              setModule("知识库管理");
                            },
                            !authorization.trim(),
                          )}
                        </p>
                      ))}
                      {admin && scope === "public" && (
                        <p className={styles.muted}>
                          旧标准库保留{" "}
                          {migration.standards.versions?.length ?? 0}{" "}
                          个文档版本，可继续按原引用读取。
                        </p>
                      )}
                    </>
                  )}
                </details>
              </>
            )}
          </>
        )}
      </main>
      {documentReader && (
        <div className={styles.documentPanelMount} hidden={!!read && !showDocumentSettings}>
          {documentReader}
        </div>
      )}
      {readerBody && readerTitle && (showDocumentSettings && selectedDocument ? (
        <ReaderDialog title={readerTitle} onClose={() => setRead(null)}>{readerBody}</ReaderDialog>
      ) : (
        <ArtifactPanel
          title={readerTitle}
          onClose={() => setRead(null)}
          closeLabel="关闭原文阅读"
          actions={selectedDocument ? <button type="button" onClick={() => setRead(null)}>返回资料</button> : undefined}
        >
          {readerBody}
        </ArtifactPanel>
      ))}
    </div>
  );
}
