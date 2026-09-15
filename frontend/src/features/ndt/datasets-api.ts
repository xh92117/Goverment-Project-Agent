import { apiJson, jsonBody } from "@/shared/api/client";

import { projectPath } from "./workbench-api";

export type WaveformKind = "bin-oac-f32le-v1" | "waveform-csv-v1";
export interface Dataset {
  dataset_id: string;
  project_id: string;
  raw_artifact_id: string;
  raw_sha256: string;
  size_bytes: number;
  filename: string;
  version: number;
  source_format: "unconfirmed" | WaveformKind;
  parameters: Record<
    string,
    { value: number | string; unit: string; source: string }
  >;
  validation_status: "valid" | "invalid" | "needs_parameters";
  validator_version: string;
  waveform_format: { kind: WaveformKind; oac_text: string | null } | null;
  waveform: {
    records: number;
    points_per_record: number;
    channels: number;
    sample_interval_us: number;
    amplitude_unit: string;
    time_origin: string;
    source: string;
  } | null;
  errors: string[];
  analysis_ready: false;
}

export interface DatasetPreview {
  dataset_id: string;
  version: number;
  status:
    | "ready"
    | "invalid"
    | "needs_parameters"
    | "waiting_for_format_confirmation";
  record: number;
  channel: number;
  points: Array<{ sample: number; time_us: number; voltage: number }>;
}

export const datasetPath = (project: string, dataset: string) =>
  `${projectPath(project)}/datasets/${encodeURIComponent(dataset)}`;

export function listDatasets(
  project: string,
  offset: number,
  signal?: AbortSignal,
) {
  return apiJson<Dataset[]>(
    `${projectPath(project)}/datasets?limit=50&offset=${offset}`,
    { signal },
  );
}

export function importDataset(
  project: string,
  file: File,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<Dataset>(
    `${projectPath(project)}/datasets?filename=${encodeURIComponent(file.name)}`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "Idempotency-Key": key,
      },
      body: file,
      signal,
    },
  );
}

export function validateDataset(
  project: string,
  dataset: Dataset,
  format: NonNullable<Dataset["waveform_format"]>,
  key: string,
  signal?: AbortSignal,
) {
  return apiJson<Dataset>(
    `${datasetPath(project, dataset.dataset_id)}/validate`,
    {
      method: "POST",
      headers: { "Idempotency-Key": key },
      body: jsonBody({
        expected_version: dataset.version,
        parameters: dataset.parameters,
        waveform_format: format,
      }),
      signal,
    },
  );
}

export function getDataset(
  project: string,
  dataset: string,
  version: number | null,
  signal?: AbortSignal,
) {
  return apiJson<Dataset>(
    `${datasetPath(project, dataset)}${version === null ? "" : `?version=${version}`}`,
    { signal },
  );
}

export function getPreview(
  project: string,
  dataset: string,
  version: number,
  record: number,
  channel: number,
  signal?: AbortSignal,
) {
  return apiJson<DatasetPreview>(
    `${datasetPath(project, dataset)}/preview?version=${version}&record=${record}&channel=${channel}&limit=1024`,
    { signal },
  );
}

export async function readOac(file: File) {
  if (file.size > 65536)
    throw new Error("OAC 文件过大，请提供不超过 16384 字符的元数据。");
  const bytes = await file.arrayBuffer();
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    text = new TextDecoder("gb18030", { fatal: true }).decode(bytes);
  }
  if (text.length > 16384) throw new Error("OAC 文本不能超过 16384 字符。");
  return text;
}
