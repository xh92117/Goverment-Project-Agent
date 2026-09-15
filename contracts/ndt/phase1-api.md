# NDT Phase 1 API contract

This contract freezes the Phase 1 HTTP surface. It is independent of the
execution-plan version and does not define Dataset import, native analysis,
review/approval, or a browser workspace.

All resources are private to the authenticated owner. A guessed identifier or
a resource in another project/account returns the existing non-leaking `404`
semantics. Clients must not send `owner_user_id`, a filesystem path, status, or
generic legacy Project metadata.

Every NDT write requires a nonempty `Idempotency-Key` header. Reusing the same
owner/operation/key with the same JSON request replays the recorded response;
using a different request returns `409`. Version-sensitive writes also require
`expected_version`; a stale value returns `409`.

## Project

`GET /api/ndt/projects` lists the current owner's NDT projects.

`POST /api/ndt/projects` accepts:

```json
{
  "name": "Bridge impact-echo inspection",
  "project_id": "optional-tenant-local-id",
  "metadata": {
    "schema_version": "1.0.0",
    "method": "impact_echo"
  }
}
```

`GET /api/ndt/projects/{project_id}` reads one project. `PATCH` accepts
`expected_version` plus at least one of `name` or the same validated
`metadata` object. Responses always expose `type: "ndt-impact-echo"`,
`status: "draft"`, `version`, and timestamps. NDT metadata is persisted in
application tables; it is not the legacy `/api/projects` `metadata` field.
The legacy Project API cannot create the reserved NDT type and rejects generic
PATCH/DELETE for an NDT Project, so those paths cannot bypass version checks.

## Deliverable draft and immutable versions

`GET|POST /api/ndt/projects/{project_id}/deliverables` lists or creates a
draft. Create body:

```json
{
  "kind": "plan",
  "title": "Inspection plan draft",
  "content": "# Draft"
}
```

`GET|PATCH /api/ndt/deliverables/{deliverable_id}` reads or updates a draft.
The patch body has `expected_version` and at least one of `title` or `content`.
Each accepted update creates a new immutable content snapshot and increments
the head version.

`GET|POST /api/ndt/deliverables/{deliverable_id}/versions` lists snapshots or
creates a new immutable snapshot of the current draft using
`{"expected_version": n}`. `GET
/api/ndt/deliverables/{deliverable_id}/versions/{version_id}` reads a snapshot.
Version responses contain `version_id`, `deliverable_id`, `project_id`,
`version`, `content`, `content_hash`, and `created_at`.

The only Phase 1 status is `draft`. Review, approval, finalization, export,
Dataset import, Artifact content access, Evidence retrieval, and analysis task
submission remain deliberately out of scope for later phases.
