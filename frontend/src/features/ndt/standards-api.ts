import { apiJson, jsonBody } from "@/shared/api/client";

export type StandardsScope = "private" | "public";
export interface StandardLicense {
  store_full_text: boolean;
  display: boolean;
  snippets: boolean;
  export: boolean;
  external_model: boolean;
  external_embedding: boolean;
  snippet_chars: number;
  authorization_source: string;
}
export interface StandardMetadata {
  standard_number: string;
  edition: string;
  title: string;
  method: "impact_echo";
  status: "unknown" | "current" | "superseded" | "withdrawn";
  source: string;
  status_source: string | null;
  status_checked_on: string | null;
  effective_on: string | null;
  replaces: string[];
  license: StandardLicense;
}
export interface StandardsCatalog {
  active: string | null;
  generation: string | null;
  revision: number;
  versions: (StandardMetadata & {
    standard_id: string;
    source_sha256: string;
  })[];
  generations: {
    id: string;
    status: "ready" | "failed" | "incomplete";
    created_at: string;
    error: string | null;
  }[];
}
export interface StandardImport {
  metadata: StandardMetadata;
  pages: { page: number | null; text: string }[];
  base_generation: string | null;
}

const endpoint = (scope: StandardsScope, path = "") =>
  `/api/ndt/standards${path}?scope=${scope}`;

export function getStandardsCatalog(
  scope: StandardsScope,
  generation?: string,
  signal?: AbortSignal,
) {
  return apiJson<StandardsCatalog>(
    endpoint(scope) +
      (generation ? `&generation=${encodeURIComponent(generation)}` : ""),
    { signal },
  );
}

export function buildStandards(
  scope: StandardsScope,
  body: StandardImport,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<{ generation: string; status: string }>(
    endpoint(scope, "/builds"),
    {
      method: "POST",
      signal,
      headers: { "Idempotency-Key": key },
      body: jsonBody(body),
    },
  );
}

export function activateStandards(
  scope: StandardsScope,
  generation: string,
  revision: number,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<{ active: string; revision: number }>(
    endpoint(scope, "/activation"),
    {
      method: "POST",
      signal,
      headers: { "Idempotency-Key": key },
      body: jsonBody({ generation, expected_version: revision }),
    },
  );
}
