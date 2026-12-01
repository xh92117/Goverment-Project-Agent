export interface ReportPreviewSource {
  deliverable_id: string;
  version_id: string;
}

export function reportPreviewSource(value: unknown): ReportPreviewSource | null {
  if (!value || typeof value !== "object") return null;
  const { deliverable_id, version_id } = value as Partial<ReportPreviewSource>;
  return typeof deliverable_id === "string" && deliverable_id.length > 0 && deliverable_id.length <= 64 && !/\s/.test(deliverable_id)
    && typeof version_id === "string" && version_id.length > 0 && version_id.length <= 64 && !/\s/.test(version_id)
    ? { deliverable_id, version_id } : null;
}
