# NDT contracts

Stage 0 freezes only a required `schema_version` header (`1.0.0`). This is the
contract version, independent of execution-plan v2.1.0 and the future library
version. It is not a Project, Dataset, AnalysisResult, API response, or native ABI.
Missing/unsupported versions and additional fields are rejected; validated
headers cannot be mutated. No default silently upgrades an unversioned object.

`backend/app/ndt/schemas.py::ContractHeader` is the source of truth.
`header.schema.json` is its Pydantic-generated JSON Schema; `header.example.json`
is the only initial example. `test_ndt_contracts.py` checks drift, invalid input,
immutability, and import without filesystem writes/network/process/native loading.
Phase 1 adds the owner-scoped Project and Deliverable draft contract in
[phase1-api.md](phase1-api.md). The Pydantic request/response source of truth
is `backend/app/ndt/schemas.py`; the frontend mirrors its narrow client types
in `frontend/src/features/ndt/api.ts`. These contracts intentionally exclude
Dataset import, native analysis, review/finalization, and four-mode UI work.

Phase 2 standards ingestion/publication is documented in
[phase2-standards.md](phase2-standards.md). Phase 3 adds exact/filtered search,
immutable EvidenceRef/Evidence Pack, status revisions and fixed evaluation in
[phase3-retrieval.md](phase3-retrieval.md). The request schemas are owned by
`backend/app/ndt/kb/schemas.py`; real-corpus acceptance still requires U05.

## 阶段 7

受控 Agent、严格工具操作、项目绑定与持久执行记录见 [phase7-agent.md](phase7-agent.md)。
软件依赖和真实模型/标准评测未通过，不代表完整阶段验收。
