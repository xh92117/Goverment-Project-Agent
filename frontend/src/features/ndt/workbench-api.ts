import type { Reference } from "@/features/knowledge/library-api";
import {
  apiErrorFromResponse,
  apiFetch,
  apiJson,
  apiUrl,
  jsonBody,
} from "@/shared/api/client";

import type { NdtDeliverable, NdtDeliverableKind } from "./api";

export interface DeliverableTemplate {
  title: string;
  scope: "private" | "public";
  reference: Reference;
  sections: string[];
  field_count: number;
}

export interface Analysis {
  analysis_id: string;
  project_id: string;
  dataset_id: string;
  dataset_version: number;
  raw_sha256: string;
  recipe_id: string;
  recipe_version: string;
  software_id?: string | null;
  operation_id?: string | null;
  skill_name?: string | null;
  state: string;
  revision: number;
  attempt: { attempt_id: string; attempt_number: number; state: string } | null;
  progress: null;
  filename?: string | null;
  created_at?: string | null;
}

const ACTIVE_ANALYSIS_STATES = new Set([
  "queued",
  "running",
  "cancel_requested",
]);

export function analysisListPollInterval(
  activeAnalysisId: string,
  analyses: Analysis[] | undefined,
) {
  const active = activeAnalysisId
    ? analyses?.find((item) => item.analysis_id === activeAnalysisId)
    : undefined;
  return (activeAnalysisId &&
    (!active || ACTIVE_ANALYSIS_STATES.has(active.state))) ||
    analyses?.some((item) => ACTIVE_ANALYSIS_STATES.has(item.state))
    ? 3000
    : false;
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
  templateReference?: Reference,
) {
  return apiJson<NdtDeliverable>(
    `${projectPath(project)}/deliverables/candidate`,
    {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: jsonBody({ kind, ...(templateReference ? { template_reference: templateReference } : {}) }),
      signal,
    },
  );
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

export function getAnalysisStatus(
  project: string,
  analysis: string,
  signal?: AbortSignal,
) {
  return apiJson<Analysis>(
    `${projectPath(project)}/analyses/${id(analysis)}`,
    { signal },
  );
}

export function getCapabilities(signal?: AbortSignal) {
  return apiJson<{
    analysis_available: boolean;
    recipes: Array<{ recipe_id: string; recipe_version: string; name: string }>;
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

export function retryAnalysis(
  project: string,
  analysis: Analysis,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<Analysis>(
    `${projectPath(project)}/analyses/${id(analysis.analysis_id)}/retry`,
    {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: jsonBody({ expected_revision: analysis.revision }),
      signal,
    },
  );
}

export function deleteAnalysis(
  project: string,
  analysis: Analysis,
  signal?: AbortSignal,
) {
  return apiJson<void>(
    `${projectPath(project)}/analyses/${id(analysis.analysis_id)}?expected_revision=${analysis.revision}`,
    { method: "DELETE", signal },
  );
}

export interface PublishedAnalysisResult {
  published_result_id: string;
  project_id: string;
  source_project_id: string;
  source_analysis_id: string;
  source_result_id: string;
  title: string;
  software_id: string;
  recipe_id: string;
  recipe_version: string;
  adapter_version: string | null;
  metrics: Record<string, unknown>;
  warnings: string[];
  record_result_count: number;
  source_result_hash: string;
  published_at: string;
}

export function publishAnalysisResult(
  targetProject: string,
  sourceProject: string,
  analysis: string,
  title: string,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<PublishedAnalysisResult>(
    `${projectPath(targetProject)}/published-results`,
    {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: jsonBody({
        source_project_id: sourceProject,
        analysis_id: analysis,
        title: title.trim() || undefined,
      }),
      signal,
    },
  );
}

export interface AnalysisImage {
  artifact_id: string;
  sha256: string;
  size_bytes: number;
  width: number;
  height: number;
  mime_type: "image/png" | "image/bmp";
  derived_from_artifact_id?: string;
}

export interface AnalysisParameterResolution {
  profile_version: string;
  effective_parameters: Partial<Record<string, {
    value: number | string;
    unit: string;
    source: string;
  }>>;
}

export interface IaeResultData {
  schema_version: "iae-result-v1";
  axes: {
    x_start: number;
    x_end: number;
    y_start: number;
    y_end: number;
    x_quantity: "depth" | "frequency";
    x_unit: "m" | "sdk_frequency";
    y_unit: "m";
  };
  evaluation: {
    mileage_start_m: number;
    point_interval_m: number;
    impacts_per_point: number;
    direction: string;
    wave_speed_km_s: number;
    auto_wave_speed_correction: boolean;
    design_thickness_m: number[];
    point_distances_m: number[];
  };
  mileage: {
    records: number;
    last_point_m: number | null;
    filename_range_m: [number, number] | null;
    filename_matches_points: boolean | null;
  };
}

export interface AnalysisResult {
  analysis_id: string;
  state: string;
  result_id: string | null;
  output_sha256: string;
  vendor_result: Record<string, unknown> | null;
  record_results?: Array<Record<string, unknown>>;
  vendor_json: string | null;
  images?: { preview: AnalysisImage; original: AnalysisImage } | null;
  iae_result?: IaeResultData;
  error_code: string | null;
  elapsed_seconds: number | null;
  warnings: string[];
  adapter_version: string;
  platform: "windows" | "linux";
  provenance: Record<string, unknown> & { parameter_resolution?: AnalysisParameterResolution | null };
  binary_sha256: Record<string, string>;
}

export function getAnalysisResult(
  project: string,
  analysis: string,
  signal?: AbortSignal,
) {
  return apiJson<AnalysisResult>(
    `${projectPath(project)}/analyses/${id(analysis)}/result`,
    { signal },
  );
}

export function analysisResultUrl(project: string, analysis: string) {
  return `${projectPath(project)}/analyses/${id(analysis)}/result/raw`;
}

export function analysisImageUrl(project: string, analysis: string, image: "preview" | "original") {
  return apiUrl(`${projectPath(project)}/analyses/${id(analysis)}/result/images/${image}`);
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
