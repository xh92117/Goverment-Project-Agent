import { describe, expect, it } from "vitest";

import { reportPreviewSource } from "@/features/ndt/report-preview-source";

describe("NDT report preview source", () => {
  it("restores a structured source selection from run metadata only with both identifiers", () => {
    expect(reportPreviewSource({ deliverable_id: "report", version_id: "v2-id" }))
      .toEqual({ deliverable_id: "report", version_id: "v2-id" });
    expect(reportPreviewSource({ deliverable_id: "report" })).toBeNull();
    expect(reportPreviewSource({ deliverable_id: "report", version_id: 2 })).toBeNull();
    expect(reportPreviewSource({ deliverable_id: "report", version_id: "v 2" })).toBeNull();
    expect(reportPreviewSource({ deliverable_id: "report", version_id: "v2\n" })).toBeNull();
  });
});
