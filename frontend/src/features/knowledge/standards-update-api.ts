import { apiJson, jsonBody } from "@/shared/api/client";

import type { RecallModelReadiness } from "./library-api";

const standardsCorpusPath = "/api/ndt/library/public/standards-corpus";
const standardsRecallPath = `${standardsCorpusPath}/recall`;

export interface StandardsSearchInput {
  query: string;
  standard_number?: string;
  clause_number?: string;
}

interface StandardsReference {
  schema_version: "ndt-library-v2";
  scope: "public";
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

export interface StandardsHit {
  reference: StandardsReference;
  title: string;
  standard_number: string;
  edition: string;
  status: "current" | "unknown" | "superseded" | "withdrawn";
  locator: string | null;
  page: number | null;
  snippet: string;
}

export function searchPublishedStandards(
  input: StandardsSearchInput,
  signal: AbortSignal,
) {
  return apiJson<{
    results: StandardsHit[];
    model_readiness?: RecallModelReadiness;
  }>(standardsRecallPath, {
    method: "POST",
    body: jsonBody({ ...input, limit: 10, statuses: ["current", "unknown"] }),
    signal,
  });
}

export function readPublishedClause(
  reference: StandardsReference,
  signal: AbortSignal,
) {
  return apiJson<{
    content: string;
    location: {
      clause_number: string | null;
      source_page: number | null;
      source_page_end: number | null;
      printed_page_label: string | null;
    };
    pagination: {
      truncated: boolean;
      previous_reference: StandardsReference | null;
      next_reference: StandardsReference | null;
    };
  }>(`${standardsRecallPath}/evidence`, {
    method: "POST",
    body: jsonBody(reference),
    signal,
  });
}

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
  }>(`${standardsCorpusPath}/stage?sha256=${encodeURIComponent(digest)}`, {
    method: "POST",
    body: file,
    headers: { "Content-Type": "application/zip" },
    signal,
  });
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

export function standardsCorpusRequest<T>(
  path: string,
  {
    body,
    key,
    signal,
    method = body === undefined ? "GET" : "POST",
  }: {
    body?: unknown;
    key?: string;
    signal: AbortSignal;
    method?: "GET" | "POST" | "PATCH";
  },
) {
  return apiJson<T>(`${standardsCorpusPath}${path}`, {
    method,
    body: body === undefined ? undefined : jsonBody(body),
    headers: key ? { "Idempotency-Key": key } : undefined,
    signal,
  });
}

export function standardsCorpusQuery(digest?: string) {
  return digest ? `?sha256=${encodeURIComponent(digest)}` : "";
}
