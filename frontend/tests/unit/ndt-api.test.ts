import { afterEach, describe, expect, it, vi } from "vitest";

import {
  createNdtDeliverable,
  createNdtDeliverableVersion,
  createNdtProject,
  getNdtDeliverable,
  getNdtDeliverableVersion,
  getNdtProject,
  listNdtDeliverables,
  listNdtDeliverableVersions,
  listNdtProjects,
  patchNdtDeliverable,
  patchNdtProject,
} from "@/features/ndt/api";

const metadata = {
  schema_version: "1.0.0" as const,
  method: "impact_echo" as const,
};

const project = {
  project_id: "project-1",
  name: "桥梁冲击回波检测",
  type: "ndt-impact-echo" as const,
  status: "draft" as const,
  metadata,
  version: 2,
  created_at: "2026-09-14T00:00:00Z",
  updated_at: "2026-09-14T00:00:00Z",
};

const deliverable = {
  deliverable_id: "deliverable-1",
  project_id: project.project_id,
  kind: "report" as const,
  status: "draft" as const,
  title: "检测报告草稿",
  content: "# 检测报告",
  content_hash: "sha256:current",
  version: 3,
  created_at: "2026-09-14T00:00:00Z",
  updated_at: "2026-09-14T00:01:00Z",
};

const version = {
  version_id: "version-1",
  deliverable_id: deliverable.deliverable_id,
  project_id: project.project_id,
  version: 3,
  content: deliverable.content,
  content_hash: deliverable.content_hash,
  created_at: "2026-09-14T00:01:00Z",
};

function requestAt(fetchMock: ReturnType<typeof vi.fn>, index: number) {
  return fetchMock.mock.calls[index] as [string, RequestInit];
}

function expectCredentials(init: RequestInit) {
  expect(init.credentials).toBe("include");
}

function expectHeaders(init: RequestInit, expected: Record<string, string>) {
  const headers = new Headers(init.headers);
  for (const [name, value] of Object.entries(expected)) {
    expect(headers.get(name)).toBe(value);
  }
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("NDT api", () => {
  it("uses the NDT Project endpoints with the frozen create and patch contracts", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json([project]))
      .mockResolvedValueOnce(Response.json(project))
      .mockResolvedValueOnce(Response.json(project))
      .mockResolvedValueOnce(Response.json({ ...project, version: 3 }));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("document", { cookie: "csrf_token=csrf-token" });

    await listNdtProjects();
    await createNdtProject({
      idempotencyKey: "project-create-1",
      name: project.name,
      projectId: project.project_id,
      metadata,
    });
    await getNdtProject("project / 1");
    await patchNdtProject(project.project_id, {
      idempotencyKey: "project-patch-1",
      expectedVersion: 2,
      name: "更新后的项目名称",
    });

    const [listUrl, listInit] = requestAt(fetchMock, 0);
    expect(listUrl).toBe("/api/ndt/projects");
    expectCredentials(listInit);

    const [createUrl, createInit] = requestAt(fetchMock, 1);
    expect(createUrl).toBe("/api/ndt/projects");
    expect(createInit.method).toBe("POST");
    expectCredentials(createInit);
    expectHeaders(createInit, {
      "Content-Type": "application/json",
      "Idempotency-Key": "project-create-1",
      "X-CSRF-Token": "csrf-token",
    });
    expect(JSON.parse(createInit.body as string)).toEqual({
      name: project.name,
      project_id: project.project_id,
      metadata,
    });

    const [getUrl, getInit] = requestAt(fetchMock, 2);
    expect(getUrl).toBe("/api/ndt/projects/project%20%2F%201");
    expectCredentials(getInit);

    const [patchUrl, patchInit] = requestAt(fetchMock, 3);
    expect(patchUrl).toBe("/api/ndt/projects/project-1");
    expect(patchInit.method).toBe("PATCH");
    expectCredentials(patchInit);
    expectHeaders(patchInit, {
      "Content-Type": "application/json",
      "Idempotency-Key": "project-patch-1",
      "X-CSRF-Token": "csrf-token",
    });
    expect(JSON.parse(patchInit.body as string)).toEqual({
      expected_version: 2,
      name: "更新后的项目名称",
    });
  });

  it("uses project-scoped Deliverable list and create endpoints", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json([deliverable]))
      .mockResolvedValueOnce(Response.json(deliverable));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("document", { cookie: "csrf_token=csrf-token" });

    await listNdtDeliverables("project / 1");
    await createNdtDeliverable(project.project_id, {
      idempotencyKey: "deliverable-create-1",
      kind: "report",
      title: deliverable.title,
      content: deliverable.content,
    });

    const [listUrl, listInit] = requestAt(fetchMock, 0);
    expect(listUrl).toBe("/api/ndt/projects/project%20%2F%201/deliverables");
    expectCredentials(listInit);

    const [createUrl, createInit] = requestAt(fetchMock, 1);
    expect(createUrl).toBe("/api/ndt/projects/project-1/deliverables");
    expect(createInit.method).toBe("POST");
    expectCredentials(createInit);
    expectHeaders(createInit, {
      "Content-Type": "application/json",
      "Idempotency-Key": "deliverable-create-1",
      "X-CSRF-Token": "csrf-token",
    });
    expect(JSON.parse(createInit.body as string)).toEqual({
      kind: "report",
      title: deliverable.title,
      content: deliverable.content,
    });
  });

  it("uses the Deliverable read, patch, and immutable version endpoints", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(deliverable))
      .mockResolvedValueOnce(Response.json({ ...deliverable, version: 4 }))
      .mockResolvedValueOnce(Response.json([version]))
      .mockResolvedValueOnce(Response.json(version))
      .mockResolvedValueOnce(Response.json(version));
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("document", { cookie: "csrf_token=csrf-token" });

    await getNdtDeliverable("deliverable / 1");
    await patchNdtDeliverable(deliverable.deliverable_id, {
      idempotencyKey: "deliverable-patch-1",
      expectedVersion: 3,
      title: "修订后的报告草稿",
      content: "# 修订后的报告",
    });
    await listNdtDeliverableVersions(deliverable.deliverable_id);
    await createNdtDeliverableVersion(deliverable.deliverable_id, {
      idempotencyKey: "version-create-1",
      expectedVersion: 4,
    });
    await getNdtDeliverableVersion(deliverable.deliverable_id, "version / 1");

    const [getUrl, getInit] = requestAt(fetchMock, 0);
    expect(getUrl).toBe("/api/ndt/deliverables/deliverable%20%2F%201");
    expectCredentials(getInit);

    const [patchUrl, patchInit] = requestAt(fetchMock, 1);
    expect(patchUrl).toBe("/api/ndt/deliverables/deliverable-1");
    expect(patchInit.method).toBe("PATCH");
    expectCredentials(patchInit);
    expectHeaders(patchInit, {
      "Content-Type": "application/json",
      "Idempotency-Key": "deliverable-patch-1",
      "X-CSRF-Token": "csrf-token",
    });
    expect(JSON.parse(patchInit.body as string)).toEqual({
      expected_version: 3,
      title: "修订后的报告草稿",
      content: "# 修订后的报告",
    });

    const [listVersionsUrl, listVersionsInit] = requestAt(fetchMock, 2);
    expect(listVersionsUrl).toBe(
      "/api/ndt/deliverables/deliverable-1/versions",
    );
    expectCredentials(listVersionsInit);

    const [createVersionUrl, createVersionInit] = requestAt(fetchMock, 3);
    expect(createVersionUrl).toBe(
      "/api/ndt/deliverables/deliverable-1/versions",
    );
    expect(createVersionInit.method).toBe("POST");
    expectCredentials(createVersionInit);
    expectHeaders(createVersionInit, {
      "Content-Type": "application/json",
      "Idempotency-Key": "version-create-1",
      "X-CSRF-Token": "csrf-token",
    });
    expect(JSON.parse(createVersionInit.body as string)).toEqual({
      expected_version: 4,
    });

    const [getVersionUrl, getVersionInit] = requestAt(fetchMock, 4);
    expect(getVersionUrl).toBe(
      "/api/ndt/deliverables/deliverable-1/versions/version%20%2F%201",
    );
    expectCredentials(getVersionInit);
  });
});
