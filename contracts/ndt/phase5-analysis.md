# Phase 5 analysis admission (software integration deferred)

Plan v2.1.1 D11 applies to this first Phase 5 increment. The user confirmed
that software materials remain unavailable. This is an admission contract,
not a native ABI or a completed analysis API. U01/U02/U03b/U04 remain open.

## Capabilities

`GET /api/ndt/capabilities` uses the existing Gateway authentication boundary.
The response is private/no-store:

```json
{
  "schema_version": "ndt-analysis-capabilities-v1",
  "analysis_available": false,
  "recipes": [],
  "blockers": ["U01", "U02", "U03b", "U04"]
}
```

There are no verified recipes, supported software versions, execution formats,
concurrency values or cancellation promises to advertise. File formats accepted
by Dataset validation do not establish software capabilities. Adding a usable
recipe requires a separately verified native implementation and its parameter
and result schemas; this release has no environment flag that unlocks execution.

## Submission admission

`POST /api/ndt/projects/{project_id}/analyses` requires `Idempotency-Key` and:

```json
{
  "dataset_id": "server-issued-dataset-id",
  "dataset_version": 2,
  "raw_sha256": "64 lowercase hexadecimal characters",
  "recipe_id": "verified recipe identifier (none available yet)",
  "recipe_version": "exact recipe version",
  "parameters": {}
}
```

The hash above is descriptive, not a valid request example. Parameters reuse
Dataset's bounded `value/unit/source` declarations. They are not a software
parameter schema and cannot unlock execution. Unknown top-level fields, owner,
status, native function/path/work directory, nonpositive or coerced versions,
invalid hashes and blank keys are rejected with 422.

Admission checks, in order:

1. Resolve the authenticated owner's Project and exact immutable Dataset version.
   Missing, cross-project, cross-owner and admin access to another owner's data
   all return the existing generic 404.
2. Compare the submitted hash with that version (409 `input_hash_mismatch`).
3. Reuse Dataset original manifest/size/type/path/hash verification (409 on
   integrity failure; underlying storage failures retain Dataset error semantics).
4. Reject non-valid Dataset snapshots with 409 `dataset_not_valid`.
5. Return 503 `analysis_unavailable` with the capability blockers. Even a valid
   file cannot be analysed without a verified recipe and software input mapping.

Structured admission errors are `{"detail":{"code":"...","blockers":[]}}`;
the final unavailable error includes U01/U02/U03b/U04. Existing Dataset errors
retain their existing `detail` string. An explicit historical valid version can
be selected; the latest Dataset version does not silently replace it.

No request is accepted, no analysis ID is returned, and no task, attempt, result,
artifact or idempotency record is written. Repeating a rejected submission has
no side effects; it does not reserve the key or freeze its error forever.
Successful submission will require the plan's durable idempotency semantics.
There is no successful 200/202 response in this increment.

## Remaining Phase 5 work

Real ABI/binding, Linux process isolation, one authoritative durable queue with
conditional claim/attempt/result acceptance, recipe parameter validation,
result provenance/artifacts and independent numerical Golden acceptance remain
blocked. Status/list/result/artifacts/cancel/retry are not implemented here.
Continue in the existing application-owned Phase 1 analysis tables, not a second
queue. Do not register Agent tools or bypass `analysis_ready=false`.

Rollback this increment by reverting the new facade and its router registration;
no schema or stored objects need reverting. Original Dataset history remains intact.
