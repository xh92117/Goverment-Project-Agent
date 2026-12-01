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

The workbench now sends metadata schema `1.1.0`. Set `method` to `impact_echo`,
`low_strain`, or `null` when the method is pending. Optional `specimen_ids`
records distinct user-supplied IDs. Use `null` for an unspecified specimen set.
Project registration supplies planning context. Native analysis still selects
software and validates compatible formats independently.

`GET /api/ndt/projects/{project_id}` reads one project. `PATCH` accepts
`expected_version` plus at least one of `name` or `metadata`. A metadata patch
replaces the registration. A legacy project can upgrade to `1.1.0` through this
versioned patch, retaining its project identity and previous snapshots. New
`1.1.0` projects use `type: "ndt"`. Legacy `1.0.0` requests retain
`type: "ndt-impact-echo"`. All responses expose `status: "draft"`, `version`,
and timestamps. Project metadata lives in the NDT application tables. Both NDT
types require the versioned gateway for creation, updates, and deletion.

The project tool projects `registered_inputs` with `legacy`, `confirmed`, or
`unset` origins. New drafts snapshot the explicit registration with the project
revision. Registration describes inputs supplied to the project and carries no
claim about completed inspections or native and published results.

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
