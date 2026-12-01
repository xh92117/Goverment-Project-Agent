import { apiJson, jsonBody } from "@/shared/api/client";

import type { Dataset } from "./datasets-api";
import { projectPath, type Analysis } from "./workbench-api";

interface SoftwareRuntime {
  state: string;
  can_execute: boolean;
  blockers: string[];
  warnings?: string[];
  parameter_blockers?: string[];
}

export interface SoftwareOperation {
  id: string;
  name: string;
  version: string;
  input_formats: string[];
  default_profile?: { version: string; parameters: Record<string, number | string> } | null;
  parameters: Array<{
    name: string;
    label: string;
    kind: "number" | "integer" | "text" | "choice";
    unit: string;
    required: boolean;
    minimum: number | null;
    maximum: number | null;
    choices: string[];
    choice_labels: Record<string, string>;
    source_field: string | null;
    group?: string | null;
    preset?: number | string | null;
    applies_when?: Record<string, string[]>;
  }>;
  sop_version: string;
  verification_required: string[];
  recipe_id: string | null;
  recipe_version: string | null;
  result_kind?: "vendor_image_unreviewed" | "vendor_json_unreviewed" | null;
  requires_companion?: boolean;
  parameter_mode?: "saved" | "task";
  runtime?: SoftwareRuntime | null;
}

export interface SoftwarePackage {
  software_id: string;
  skill_name?: string | null;
  method_family: string;
  name: string;
  version: string;
  package_sha256: string;
  platforms: string[];
  input_extensions: string[];
  operations: SoftwareOperation[];
  runtime: SoftwareRuntime;
}

export function analysisMatchesOperation(
  analysis: Analysis,
  software: SoftwarePackage,
  operation: SoftwareOperation,
  dataset: Dataset,
) {
  return analysis.dataset_id === dataset.dataset_id &&
    analysis.dataset_version === dataset.version &&
    analysis.recipe_id === operation.recipe_id &&
    analysis.recipe_version === operation.recipe_version &&
    (!analysis.software_id || analysis.software_id === software.software_id) &&
    (!analysis.operation_id || analysis.operation_id === operation.id);
}

export interface PreflightResult {
  software_id: string;
  operation_id: string;
  sop_version: string;
  creates_tasks: false;
  summary: { total: number; input_ready: number; executable: number };
  items: Array<{
    dataset_id: string;
    dataset_version: number;
    input_ready: boolean;
    can_submit: boolean;
    checks: Array<{ id: string; state: string; messages: string[] }>;
  }>;
}

export function listSoftware(project: string, signal?: AbortSignal) {
  return apiJson<SoftwarePackage[]>(`${projectPath(project)}/software`, {
    signal,
  });
}

export function matchSoftware(project: string, dataset: Dataset, softwareId?: string, operationId?: string, signal?: AbortSignal) {
  return apiJson<{ candidates: Array<{ software_id: string; operation_id: string; blockers: string[] }>; needs_choice: boolean }>(
    `${projectPath(project)}/software/match`,
    {
      method: "POST",
      signal,
      body: jsonBody({
        software_id: softwareId ?? null,
        operation_id: operationId ?? null,
        inputs: [{
          dataset_id: dataset.dataset_id,
          dataset_version: dataset.version,
          raw_sha256: dataset.raw_sha256,
          input_manifest_sha256: dataset.input_manifest_sha256 ?? null,
        }],
      }),
    },
  );
}

export function preflightSoftware(
  project: string,
  software: SoftwarePackage,
  operation: SoftwareOperation,
  datasets: Dataset[],
  parameters: Dataset["parameters"] | null,
  signal?: AbortSignal,
) {
  return apiJson<PreflightResult>(
    `${projectPath(project)}/software/preflight`,
    {
      method: "POST",
      signal,
      body: jsonBody({
        software_id: software.software_id,
        software_version: software.version,
        package_sha256: software.package_sha256,
        operation_id: operation.id,
        inputs: datasets.map((item) => ({
          dataset_id: item.dataset_id,
          dataset_version: item.version,
          raw_sha256: item.raw_sha256,
          input_manifest_sha256: item.input_manifest_sha256 ?? null,
          parameters: parameters ?? item.parameters,
        })),
      }),
    },
  );
}

export function importDatasetPair(
  project: string,
  binary: File,
  metadata: File,
  key: string,
  signal?: AbortSignal,
  softwareId?: string,
) {
  const body = new FormData();
  body.append("bin", binary);
  body.append("metadata", metadata);
  const selection = softwareId ? `?${new URLSearchParams({ software_id: softwareId })}` : "";
  return apiJson<Dataset>(`${projectPath(project)}/datasets/pair${selection}`, {
    method: "POST",
    headers: { "Idempotency-Key": key },
    body,
    signal,
  });
}

export function resumeDatasetPair(project: string, previous: Dataset, file: File, key: string, signal?: AbortSignal) {
  const body = new FormData();
  body.append(/\.oac3$/i.test(file.name) ? "metadata" : "bin", file);
  const query = new URLSearchParams({ resume_dataset_id: previous.dataset_id, resume_version: String(previous.version) });
  return apiJson<Dataset>(`${projectPath(project)}/datasets/pair?${query}`, {
    method: "POST",
    headers: { "Idempotency-Key": key },
    body,
    signal,
  });
}

export function softwareAnalysisRequest(
  software: SoftwarePackage,
  operation: SoftwareOperation,
  item: Dataset,
  parameters: Dataset["parameters"],
) {
  return {
    dataset_id: item.dataset_id,
    dataset_version: item.version,
    raw_sha256: item.raw_sha256,
    input_manifest_sha256: item.input_manifest_sha256,
    recipe_id: operation.recipe_id,
    recipe_version: operation.recipe_version,
    software_version: software.version,
    package_sha256: software.package_sha256,
    parameters,
  };
}

export function submitSoftwareAnalysis(
  project: string,
  request: ReturnType<typeof softwareAnalysisRequest>,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<Analysis>(`${projectPath(project)}/analyses`, {
    method: "POST",
    headers: { "Idempotency-Key": key },
    body: jsonBody(request),
    signal,
  });
}

export function pairSoftwareFiles(files: File[]) {
  const groups = new Map<string, { binary?: File; metadata?: File }>();
  const errors: string[] = [];
  for (const file of files) {
    const match = /^(.*)\.(bin|oac3)$/i.exec(file.name);
    if (!match) {
      errors.push(`${file.name}：请选择 BIN 或 OAC3 文件。`);
      continue;
    }
    const group = groups.get(match[1]!) ?? {};
    const field = match[2]!.toLowerCase() === "bin" ? "binary" : "metadata";
    if (group[field]) errors.push(`${file.name}：存在同名文件，请分批导入。`);
    else group[field] = file;
    groups.set(match[1]!, group);
  }
  const pairs: Array<{ binary: File; metadata: File }> = [];
  for (const [name, group] of groups) {
    if (group.binary && group.metadata)
      pairs.push({ binary: group.binary, metadata: group.metadata });
    else errors.push(`${name}：缺少同名 ${group.binary ? "OAC3" : "BIN"}。`);
  }
  if (pairs.length > 100) errors.push("每批最多导入 100 组成对数据。");
  return { pairs, errors };
}
