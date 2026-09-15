import {
  apiErrorFromResponse,
  apiFetch,
  apiJson,
  jsonBody,
} from "@/shared/api/client";

import type { NdtDeliverable, NdtDeliverableKind } from "./api";

export interface Readiness {
  version: number;
  version_id: string;
  can_approve: boolean;
  can_finalize: boolean;
  blockers: string[];
  current_reviews: string[];
  reviews: Array<{
    review_id: string;
    version_id: string;
    findings: string;
    reviewer_id: string;
    created_at: string;
  }>;
}

export interface Analysis {
  analysis_id: string;
  project_id: string;
  dataset_id: string;
  dataset_version: number;
  raw_sha256: string;
  recipe_id: string;
  recipe_version: string;
  state: string;
  revision: number;
  attempt: { attempt_id: string; attempt_number: number; state: string } | null;
  progress: null;
}

const id = encodeURIComponent;
export const ndtKey = (owner: string, project: string) =>
  ["ndt", owner, project] as const;
export const projectPath = (project: string) =>
  `/api/ndt/projects/${id(project)}`;
export const deliverablePath = (value: string) =>
  `/api/ndt/deliverables/${id(value)}`;

export function createCandidate(
  project: string,
  kind: NdtDeliverableKind,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<NdtDeliverable>(
    `${projectPath(project)}/deliverables/candidate`,
    {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: jsonBody({ kind }),
      signal,
    },
  );
}

export function getReadiness(value: string, signal?: AbortSignal) {
  return apiJson<Readiness>(`${deliverablePath(value)}/readiness`, { signal });
}

export function reviewDraft(
  value: string,
  body: {
    expected_version: number;
    version_id: string;
    content_hash: string;
    findings: string;
  },
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<unknown>(`${deliverablePath(value)}/review`, {
    method: "POST",
    headers: { "Idempotency-Key": key },
    body: jsonBody(body),
    signal,
  });
}

export function listAnalyses(
  project: string,
  offset: number,
  signal?: AbortSignal,
) {
  return apiJson<Analysis[]>(
    `${projectPath(project)}/analyses?limit=50&offset=${offset}`,
    { signal },
  );
}

export function getCapabilities(signal?: AbortSignal) {
  return apiJson<{
    analysis_available: false;
    recipes: never[];
    blockers: string[];
  }>("/api/ndt/capabilities", { signal });
}

export function cancelAnalysis(
  project: string,
  analysis: Analysis,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<Analysis>(
    `${projectPath(project)}/analyses/${id(analysis.analysis_id)}/cancel`,
    {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: jsonBody({ expected_revision: analysis.revision }),
      signal,
    },
  );
}

export async function exportDraft(
  value: string,
  version: string,
  format: "md" | "docx",
  signal?: AbortSignal,
) {
  const response = await apiFetch(
    `${deliverablePath(value)}/versions/${id(version)}/export?format=${format}`,
    { signal },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.blob();
}
