import { apiJson, jsonBody } from "@/shared/api/client";

export type NdtProjectType = "ndt" | "ndt-impact-echo";
export type NdtProjectMethod = "impact_echo" | "low_strain";
export type NdtProjectStatus = "draft";
export type NdtDeliverableKind = "plan" | "report";
export type NdtDeliverableStatus = "draft";

interface LegacyNdtProjectMetadata {
  schema_version: "1.0.0";
  method: "impact_echo";
}

export interface NdtProjectRegistration {
  schema_version: "1.1.0";
  method: NdtProjectMethod | null;
  specimen_ids: string[] | null;
}

export type NdtProjectMetadata = LegacyNdtProjectMetadata | NdtProjectRegistration;

export interface NdtProject {
  project_id: string;
  name: string;
  type: NdtProjectType;
  status: NdtProjectStatus;
  metadata: NdtProjectMetadata;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface NdtDeliverable {
  deliverable_id: string;
  project_id: string;
  kind: NdtDeliverableKind;
  status: NdtDeliverableStatus;
  title: string;
  content: string;
  content_hash: string;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface NdtDeliverableVersion {
  version_id: string;
  deliverable_id: string;
  project_id: string;
  version: number;
  content: string;
  content_hash: string;
  demo_result_ids?: string[];
  based_on_version_id?: string | null;
  analysis_result_ids: string[];
  published_result_ids: string[];
  source_plan_version_id: string | null;
  evidence_ref_ids: string[];
  project_facts_snapshot: Record<string, unknown>;
  analysis_lineage: Record<string, unknown>[];
  published_result_lineage: Record<string, unknown>[];
  revalidation_reasons: string[];
  created_at: string;
}

type DeliverableVersionIdentity = Pick<NdtDeliverableVersion, "project_id" | "deliverable_id" | "version" | "content_hash">;

export function matchesDeliverableVersion(head: DeliverableVersionIdentity, version: DeliverableVersionIdentity) {
  return head.project_id === version.project_id && head.deliverable_id === version.deliverable_id
    && head.version === version.version && head.content_hash === version.content_hash;
}

export function draftVersionNeedsReadback(saved: DeliverableVersionIdentity, latest: DeliverableVersionIdentity | undefined) {
  if (latest?.project_id !== saved.project_id || latest.deliverable_id !== saved.deliverable_id)
    return true;
  return latest.version < saved.version || (latest.version === saved.version && !matchesDeliverableVersion(saved, latest));
}

export interface CreateNdtProjectInput {
  idempotencyKey: string;
  name: string;
  projectId?: string;
  metadata: NdtProjectMetadata;
}

export interface PatchNdtProjectInput {
  idempotencyKey: string;
  expectedVersion: number;
  name?: string;
  metadata?: NdtProjectMetadata;
}

export interface CreateNdtDeliverableInput {
  idempotencyKey: string;
  kind: NdtDeliverableKind;
  title: string;
  content: string;
  analysisResultIds?: string[];
  publishedResultIds?: string[];
  sourcePlanVersionId?: string | null;
  evidenceRefIds?: string[];
}

export interface PatchNdtDeliverableInput {
  idempotencyKey: string;
  expectedVersion: number;
  title?: string;
  content?: string;
  analysisResultIds?: string[];
  publishedResultIds?: string[];
  sourcePlanVersionId?: string | null;
  evidenceRefIds?: string[];
}

export interface CreateNdtDeliverableVersionInput {
  idempotencyKey: string;
  expectedVersion: number;
}

const NDT_PROJECTS_PATH = "/api/ndt/projects";
const NDT_DELIVERABLES_PATH = "/api/ndt/deliverables";

function idempotencyHeaders(idempotencyKey: string) {
  return { "Idempotency-Key": idempotencyKey };
}

function ndtProjectPath(projectId: string) {
  return `${NDT_PROJECTS_PATH}/${encodeURIComponent(projectId)}`;
}

function ndtDeliverablePath(deliverableId: string) {
  return `${NDT_DELIVERABLES_PATH}/${encodeURIComponent(deliverableId)}`;
}

export function listNdtProjects(signal?: AbortSignal) {
  return apiJson<NdtProject[]>(NDT_PROJECTS_PATH, { signal });
}

export function createNdtProject(input: CreateNdtProjectInput) {
  return apiJson<NdtProject>(NDT_PROJECTS_PATH, {
    method: "POST",
    headers: idempotencyHeaders(input.idempotencyKey),
    body: jsonBody({
      name: input.name,
      project_id: input.projectId,
      metadata: input.metadata,
    }),
  });
}

export function getNdtProject(projectId: string) {
  return apiJson<NdtProject>(ndtProjectPath(projectId));
}

export function patchNdtProject(
  projectId: string,
  input: PatchNdtProjectInput,
) {
  return apiJson<NdtProject>(ndtProjectPath(projectId), {
    method: "PATCH",
    headers: idempotencyHeaders(input.idempotencyKey),
    body: jsonBody({
      expected_version: input.expectedVersion,
      name: input.name,
      metadata: input.metadata,
    }),
  });
}

export function listNdtDeliverables(projectId: string) {
  return apiJson<NdtDeliverable[]>(`${ndtProjectPath(projectId)}/deliverables`);
}

export interface DocumentPreviewSaveReceipt {
  deliverable_id: string;
  version_id: string;
  version: number;
  title: string;
  content_hash: string;
}

export interface DocumentPreview {
  preview_id: string;
  content_hash: string;
  base_report: DocumentPreviewSaveReceipt | null;
  base_report_current?: boolean;
  saved: DocumentPreviewSaveReceipt | null;
}

export function ndtDocumentPreviewPath(project: string, previewId: string) {
  return `${ndtProjectPath(project)}/document-previews/${encodeURIComponent(previewId)}`;
}

export function getNdtDocumentPreview(project: string, thread: string, previewId: string, signal?: AbortSignal) {
  return apiJson<DocumentPreview>(`${ndtDocumentPreviewPath(project, previewId)}?thread_id=${encodeURIComponent(thread)}`, { signal });
}

export function createNdtDeliverable(
  projectId: string,
  input: CreateNdtDeliverableInput,
) {
  return apiJson<NdtDeliverable>(`${ndtProjectPath(projectId)}/deliverables`, {
    method: "POST",
    headers: idempotencyHeaders(input.idempotencyKey),
    body: jsonBody({
      kind: input.kind,
      title: input.title,
      content: input.content,
      analysis_result_ids: input.analysisResultIds,
      published_result_ids: input.publishedResultIds,
      source_plan_version_id: input.sourcePlanVersionId,
      evidence_ref_ids: input.evidenceRefIds,
    }),
  });
}

export function getNdtDeliverable(deliverableId: string) {
  return apiJson<NdtDeliverable>(ndtDeliverablePath(deliverableId));
}

export function patchNdtDeliverable(
  deliverableId: string,
  input: PatchNdtDeliverableInput,
) {
  return apiJson<NdtDeliverable>(ndtDeliverablePath(deliverableId), {
    method: "PATCH",
    headers: idempotencyHeaders(input.idempotencyKey),
    body: jsonBody({
      expected_version: input.expectedVersion,
      title: input.title,
      content: input.content,
      analysis_result_ids: input.analysisResultIds,
      published_result_ids: input.publishedResultIds,
      source_plan_version_id: input.sourcePlanVersionId,
      evidence_ref_ids: input.evidenceRefIds,
    }),
  });
}

export function listNdtDeliverableVersions(deliverableId: string) {
  return apiJson<NdtDeliverableVersion[]>(
    `${ndtDeliverablePath(deliverableId)}/versions`,
  );
}

export function createNdtDeliverableVersion(
  deliverableId: string,
  input: CreateNdtDeliverableVersionInput,
) {
  return apiJson<NdtDeliverableVersion>(
    `${ndtDeliverablePath(deliverableId)}/versions`,
    {
      method: "POST",
      headers: idempotencyHeaders(input.idempotencyKey),
      body: jsonBody({ expected_version: input.expectedVersion }),
    },
  );
}

export function getNdtDeliverableVersion(
  deliverableId: string,
  versionId: string,
) {
  return apiJson<NdtDeliverableVersion>(
    `${ndtDeliverablePath(deliverableId)}/versions/${encodeURIComponent(versionId)}`,
  );
}
