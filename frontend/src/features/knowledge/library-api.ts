import { apiJson } from "@/shared/api/client";

export type Scope = "private" | "public";

export const standardsCorpusPath = "/standards-corpus";

export interface StandardsCorpusVersion {
  digest: string;
  base_digest: string | null;
  preview_sha256: string | null;
  accepted_at: string | null;
  activated_at: string | null;
}

export interface StandardsCorpusVersions {
  revision: number;
  active_digest: string | null;
  versions: StandardsCorpusVersion[];
  staged: string[];
  can_rollback_to_empty: boolean;
}

type CorpusChange = "added" | "changed" | "removed" | "unchanged";
type CorpusChangeCounts = Record<CorpusChange, number>;

export interface StandardsCorpusDiffSection {
  counts: CorpusChangeCounts;
  by_standard: Record<string, CorpusChangeCounts>;
  by_standard_truncated: boolean;
  examples: {
    identity_sha256: string;
    change: CorpusChange;
    standard_id: string | null;
    kind: string;
    locator: string | null;
    record_key: string;
  }[];
  examples_truncated: boolean;
}

export interface StandardsCorpusDiff {
  base_digest: string | null;
  candidate_digest: string;
  preview_id: string;
  published: StandardsCorpusDiffSection;
  upstream_candidates: StandardsCorpusDiffSection;
  metadata: StandardsCorpusDiffSection;
}

export interface StandardsCorpusDocument {
  document_id: string;
  standard_id: string;
  title: string;
  policy: { permissions: Permissions; deleted: boolean } | null;
}

export interface StandardsCorpusCatalog {
  revision: number;
  documents: StandardsCorpusDocument[];
}

export function uploadStandardsCorpus(
  file: File,
  digest: string,
  signal: AbortSignal,
) {
  return apiJson<{
    database_sha256: string;
    status: "staged";
    activates: false;
  }>(
    `/api/ndt/library/public${standardsCorpusPath}/stage?sha256=${encodeURIComponent(digest)}`,
    {
      method: "POST",
      body: file,
      headers: { "Content-Type": "application/zip" },
      signal,
    },
  );
}
export type DocType =
  | "standard"
  | "plan_template"
  | "report_template"
  | "reference";
export interface Field {
  name: string;
  kind: "text" | "number" | "date";
  unit: string;
  required: boolean;
  source: "project" | "equipment" | "result" | "evidence" | "manual";
  source_key: string;
  anchor: string;
}
export interface Parameters {
  chunk_strategy?: "structure" | "parent_child" | "delimiter";
  delimiter?: string;
  parent_target_tokens?: number;
  target_tokens: number;
  overlap_tokens: number;
  protect_tables: true;
  summary_chars: number;
  semantic_index?: boolean;
  max_embedding_chars?: number;
  pages?: number[];
  ocr?: boolean;
  graph_extraction?: "references" | "model";
  graph_model?: string;
  graph_profile?:
    | "auto"
    | "reference"
    | "standard"
    | "paper"
    | "patent"
    | "manual"
    | "plan"
    | "report";
  max_graph_calls?: number;
  wiki_model?: string;
  max_wiki_calls?: number;
}
export interface Permissions {
  store_full_text: boolean;
  display: boolean;
  snippets: boolean;
  export: boolean;
  external_model: boolean;
  external_embedding: boolean;
  external_parser?: boolean;
  snippet_chars?: number;
  authorization_source: string;
}
export interface Reference {
  schema_version: "ndt-library-v2";
  scope: Scope;
  owner: string;
  generation: string;
  document_id: string;
  revision: string;
  anchor: string;
  source_sha256: string;
  content_sha256: string;
  context_start?: number;
  context_end?: number;
}
export interface Standard {
  standard_number: string;
  edition: string;
  title: string;
  source: string;
  method: string;
  status: "unknown" | "current" | "superseded" | "withdrawn";
  status_source: string | null;
  status_checked_on: string | null;
  effective_on?: string | null;
  valid_until?: string | null;
  license: Permissions;
}
export interface Selection {
  upload_id: string;
  document_id?: string;
  independent: boolean;
  title: string;
  document_type: DocType;
  edition: string;
  method: "chunks" | "llm_wiki" | "wiki" | "graph" | "visual";
  parameters: Parameters;
  permissions: Permissions;
  standard: Standard | null;
  fields: Field[];
  confirmed: boolean;
}
export interface Upload {
  upload_id: string;
  filename: string;
  error: string | null;
  fields: Field[];
  recommendation: {
    method: Selection["method"];
    document_type: DocType;
    parameters: Parameters;
    reason: string;
  } | null;
  authorization_source: string;
}
export interface Block {
  anchor: string;
  text: string;
  title: string;
  parent: string | null;
  page: number | null;
  token_estimate: number;
  content_sha256: string;
  enabled?: boolean;
  edited?: boolean;
  child_count?: number;
}
export interface Document {
  graph_prompt?: {
    label: string;
    profile: string;
    format: string;
    version: string;
    signature: string;
  } | null;
  parser?: string;
  document_id: string;
  revision: string;
  generation: string;
  title: string;
  filename: string;
  document_type: DocType;
  standard?: Standard | null;
  method: string;
  edition: string;
  source_sha256: string;
  permissions: Permissions;
  deleted: boolean;
  folder?: string;
  tags?: string[];
  block_hashes: string[];
  contract: {
    mode: string;
    fields: Field[];
    sections: string[];
    confirmed: boolean;
  } | null;
  warnings: string[];
  change: string;
  reused_blocks: number;
  blocks?: Block[];
  parameters?: Parameters;
  chunk_count?: number;
  wiki_page_count?: number;
  enabled_chunk_count?: number;
  edited_chunk_count?: number;
  retrieval_chunk_count?: number;
}
export interface ChunkDraft {
  anchor: string | null;
  source_anchors: string[];
  title: string;
  text: string;
  enabled: boolean;
}
export interface ChunkAdjustment {
  generation: string;
  revision: string;
  expected_version: number;
  chunks: ChunkDraft[];
  rechunk: boolean;
  target_tokens: number;
  confirm_template: boolean;
}
export interface ChunkPreview {
  preview_id: string;
  files: Document[];
  request: ChunkAdjustment;
}
export interface Method {
  id: string;
  group: string;
  name: string;
  available: boolean;
  reason?: string;
  steps?: string[];
  defaults?: Partial<Parameters>;
}
export interface Job {
  superseded_by?: string;
  id: string;
  state: string;
  error: string | null;
  created_at: string;
  result: {
    generation: string;
    elapsed_ms: number;
    changes: {
      title: string;
      change: string;
      reused_blocks: number;
      warnings: string[];
    }[];
  } | null;
}
export interface Catalog {
  capabilities?: {
    mineru?: boolean;
    embedding: boolean;
    embedding_execution: "local" | "external";
    rerank: boolean;
    graph_models?: string[];
    graph_prompts?: {
      version: string;
      profiles: Record<string, string>;
    };
    packages?: { signing: boolean; trust: boolean };
  };
  active: string | null;
  revision: number;
  documents: Document[];
  inventory?: Document[];
  history?: { offset: number; limit: number; total: number; has_more: boolean };
  retrieval?: RetrievalSettings;
  methods: Method[];
  types: Record<DocType, string>;
  jobs: Job[];
  generations: {
    id: string;
    status: string;
    created_at: string;
    usage?: "active" | "pending" | "history";
    retrieval?: RetrievalSettings;
  }[];
  events: { id: number; action: string; created_at: string }[];
  test_sets: { id: string; name: string; cases: TestCase[] }[];
}
export interface BuildRequest {
  embedding_profile?: string;
  files: Selection[];
  base_generation: string | null;
  retrieval?: RetrievalSettings;
}
export interface Preview {
  preview_id: string;
  files: Document[];
  request: BuildRequest;
  base_generation: string | null;
}
export interface RetrievalSettings {
  strategy: "auto" | "keyword" | "semantic" | "hybrid" | "graph" | "wiki";
  graph_depth: number;
  candidate_limit: number;
  similarity_threshold: number;
  rerank: boolean;
  max_model_calls: number;
  limit: number;
}
export const defaultRetrieval: RetrievalSettings = {
  strategy: "auto",
  graph_depth: 1,
  candidate_limit: 30,
  similarity_threshold: 0,
  rerank: false,
  max_model_calls: 1,
  limit: 5,
};
export interface Search extends Partial<
  Omit<RetrievalSettings, "strategy" | "limit">
> {
  query: string;
  document_type?: DocType;
  document_ids?: string[];
  edition?: string;
  standard_number?: string;
  valid_on?: string;
  strategy: RetrievalSettings["strategy"];
  limit: number;
}
export interface Hit {
  kind?: string;
  wiki?: {
    sources: { title: string; reference: Reference }[];
    links: { title: string; reference: Reference }[];
    unresolved_links: string[];
  };
  retrieval_children?: {
    anchor: string;
    text: string;
    token_estimate: number;
  }[];
  matched_child_reference?: Reference;
  context_truncated?: boolean;
  title: string;
  edition: string;
  content: string;
  reference: Reference;
  location: {
    title: string;
    page: number | null;
    visual?: { bbox: number[]; location_precision: string };
    enabled?: boolean;
    edited?: boolean;
    token_estimate?: number;
  };
  metadata: Document;
  template?: { template_id: string };
  route: string;
  evaluation_anchor?: string;
  citation_path?: {
    source: Reference;
    target: Reference;
    kind: string;
    quote: string;
    subject?: string;
    predicate?: string;
    object?: string;
    traversal?: "forward" | "reverse";
  }[];
}
export interface RecallModelReadiness {
  model_access_unavailable: number;
  standard_status_unverified: number;
}
export interface Recall {
  warnings?: string[];
  model_readiness?: RecallModelReadiness;
  usage?: { embedding_calls?: number; rerank_pairs?: number };
  results: Hit[];
  count: number;
  generation: string | null;
  scope: Scope;
  elapsed_ms: number;
  comparison?: Recall;
  comparison_note?: string;
  joint?: Recall;
}
export type StandardStatus = Standard["status"];
export type StandardReference =
  | Reference
  | {
      schema_version: "ndt-evidence-v1";
      scope: Scope;
      generation: string;
      standard_id: string;
      clause_id: string;
      source_sha256: string;
      content_sha256: string;
    };
export interface StandardRecallHit {
  reference: StandardReference;
  source: "library" | "corpus" | "legacy";
  title: string;
  standard_number: string;
  edition: string;
  status: StandardStatus;
  locator: string | null;
  page: number | null;
}
export interface StandardRecall {
  results: StandardRecallHit[];
  count: number;
  elapsed_ms: number;
  warnings: string[];
  generation?: string | null;
  legacy_generation?: string | null;
  corpus_generation?: string | null;
  statuses?: StandardStatus[];
  corpus_retrieval?: {
    warnings?: string[];
    catalog_matches?: {
      standard_id: string;
      title: string;
      status: StandardStatus;
      availability: "catalog_only" | "published_body";
    }[];
  };
}
export interface StandardRecallRead {
  content: string;
  status: StandardStatus;
  pagination: {
    truncated: boolean;
    previous_reference: Reference | null;
    next_reference: Reference | null;
  } | null;
}
export interface TestCase {
  search: Search;
  expected: string[] | null;
  exhaustive?: boolean;
  locations?: { anchor: string; page?: number; quote?: string }[];
}

export function libraryApi<T>(
  scope: Scope,
  path = "",
  body?: unknown,
  key?: string,
  signal?: AbortSignal,
  method?: string,
) {
  return apiJson<T>(`/api/ndt/library/${scope}${path}`, {
    method: method ?? (body === undefined ? "GET" : "POST"),
    body:
      body === undefined
        ? undefined
        : body instanceof FormData
          ? body
          : JSON.stringify(body),
    headers: key ? { "Idempotency-Key": key } : undefined,
    signal,
  });
}
export const initialPermissions = (source: string): Permissions => ({
  store_full_text: true,
  display: true,
  snippets: true,
  export: false,
  external_model: false,
  external_embedding: false,
  external_parser: false,
  authorization_source: source,
});
export const defaultParameters: Parameters = {
  chunk_strategy: "structure",
  delimiter: "\n\n",
  parent_target_tokens: 1200,
  target_tokens: 400,
  overlap_tokens: 0,
  protect_tables: true,
  summary_chars: 200,
};
export interface BuildPreset {
  method: Selection["method"];
  parameters: Parameters;
  templateType: "plan_template" | "report_template";
  externalEmbedding: boolean;
}

export function selectionFromUpload(
  upload: Upload,
  preset?: BuildPreset,
): Selection {
  return {
    upload_id: upload.upload_id,
    independent: false,
    title: upload.filename,
    document_type:
      preset?.method === "wiki"
        ? preset.templateType
        : (upload.recommendation?.document_type ?? "reference"),
    edition: "未标注",
    method: preset?.method ?? upload.recommendation?.method ?? "chunks",
    parameters: {
      ...(preset?.parameters ??
        upload.recommendation?.parameters ??
        defaultParameters),
    },
    permissions: {
      ...initialPermissions(upload.authorization_source),
      external_embedding: preset?.externalEmbedding ?? false,
    },
    standard: null,
    fields: upload.fields,
    confirmed: false,
  };
}
