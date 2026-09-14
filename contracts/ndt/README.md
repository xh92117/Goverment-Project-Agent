# Initial NDT contract

Stage 0 freezes only a required `schema_version` header (`1.0.0`). This is the
contract version, independent of execution-plan v2.1.0 and the future library
version. It is not a Project, Dataset, AnalysisResult, API response, or native ABI.
Missing/unsupported versions and additional fields are rejected; validated
headers cannot be mutated. No default silently upgrades an unversioned object.

`backend/app/ndt/schemas.py::ContractHeader` is the source of truth.
`header.schema.json` is its Pydantic-generated JSON Schema; `header.example.json`
is the only initial example. `test_ndt_contracts.py` checks drift, invalid input,
immutability, and import without filesystem writes/network/process/native loading.
New business schemas are defined and versioned in their assigned stages.
