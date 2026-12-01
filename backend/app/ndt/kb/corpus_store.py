"""Public standards policies, evidence grants and portable corpus access."""

import json
from datetime import date

from pydantic import Field, model_validator

from app.ndt.json_utils import canonical_json, canonical_json_hash
from app.ndt.kb.corpus_import import _filesystem_path
from app.ndt.kb.corpus_retrieval import _active_database, _catalog, _staged_database, is_corpus_reference, read_corpus, search_corpus
from app.ndt.kb.corpus_versions import _active_digest, _was_published
from app.ndt.kb.schemas import LibraryReference, StandardStatus, StrictModel
from deerflow.config.paths import get_paths
from deerflow.knowledge.generations import GenerationConflict, KnowledgeGenerations
from deerflow.utils.time import now_iso


class CorpusPermissions(StrictModel):
    store_full_text: bool = True
    display: bool = True
    snippets: bool = True
    export: bool = False
    external_model: bool = False
    external_embedding: bool = False
    external_parser: bool = False
    snippet_chars: int = Field(default=2000, ge=1, le=2000)
    authorization_source: str = Field(min_length=1, max_length=2000)


class CorpusStandardStatus(StandardStatus):
    effective_on: date | None = Field(default=None, exclude_if=lambda value: value is None)
    valid_until: date | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def dates(self):
        if self.valid_until and (not self.effective_on or self.valid_until < self.effective_on):
            raise ValueError("有效期结束日期需要生效日期，且不得早于生效日期")
        return self


class CorpusPolicyPatch(StrictModel):
    permissions: CorpusPermissions
    deleted: bool = False
    expected_version: int = Field(ge=0)
    status: CorpusStandardStatus | None = None


_PERMISSION_FLAGS = tuple(key for key in CorpusPermissions.model_fields if key not in {"snippet_chars", "authorization_source"})


def _scope_key(digest, document_id):
    return f"corpus:{digest}:{document_id}"


def _policy_rows(db, document_id, digest):
    key = _scope_key(digest, document_id)
    rows = {row[0]: json.loads(row[1]) for row in db.execute(
        "SELECT resource_id,policy FROM policies WHERE resource_id IN (?,?)", (document_id, key)
    )}
    return rows.get(document_id), rows.get(key)


def _effective_policy(live, version):
    if not live or not version:
        return version or live
    # Edition-wide restrictions cover historical references and survive pointer rollback.
    allowed, requested = live.get("permissions", {}), version["permissions"]
    permissions = {**requested, **{key: bool(allowed.get(key) and requested.get(key)) for key in _PERMISSION_FLAGS}}
    permissions["snippet_chars"] = min(allowed.get("snippet_chars", 2000), requested["snippet_chars"])
    policy = {**live, **version, "permissions": permissions, "deleted": live.get("deleted", False) or version.get("deleted", False)}
    if live.get("status", {}).get("status") == "withdrawn" or (
        live.get("status", {}).get("status") == "superseded" and version.get("status", {}).get("status") != "withdrawn"
    ):
        policy["status"] = live["status"]
    return policy


class CorpusLibrary:
    scope = "public"

    def __init__(self, owner):
        if not owner:
            raise PermissionError("需要真实账号")
        self.owner = owner
        self.root = _filesystem_path(get_paths().base_dir / "ndt_public" / "library")
        self.store = KnowledgeGenerations(self.root / "generations")

    def catalog(self, digest=None):
        source = _active_database(self.root) if digest is None else _staged_database(self.root, digest)
        with source as active:
            docs = _catalog(active[1]).values() if active else ()
            with self.store.connect(readonly=True) as db:
                db.execute("BEGIN")
                revision = db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()[0]
                if digest is None and _active_digest(self.root, db) != (active[0] if active else None):
                    raise GenerationConflict("活动标准库已变化，请刷新目录")
                return {"revision": revision, "documents": [
                    {**doc, "policy": self.corpus_policy(doc["document_id"], active[0], db=db)} for doc in docs
                ]}

    def policy(self, document_id, body, key, *, corpus_digest=None):
        payload = body.model_dump(mode="json") | {"operation": "corpus_policy", "document_id": document_id}
        if corpus_digest is not None:
            payload["corpus_digest"] = corpus_digest
        previous = self.store.mutation_receipt(key, payload)
        if previous is not None:
            return previous
        source = _active_database(self.root) if corpus_digest is None else _staged_database(self.root, corpus_digest)
        with source as active:
            if active is None or not any(doc["document_id"] == document_id for doc in _catalog(active[1]).values()):
                raise KeyError(document_id)
            digest = active[0]

        def change(db):
            live, version = _policy_rows(db, document_id, digest)
            key = _scope_key(digest, document_id)
            if corpus_digest is not None:
                if _was_published(self.root, db, digest):
                    raise GenerationConflict("已发布版本的许可须从正式库修改")
                prior = version or {}
                if live and not body.deleted and (live.get("deleted") or any(
                    getattr(body.permissions, field) and not live.get("permissions", {}).get(field)
                    for field in _PERMISSION_FLAGS
                ) or body.permissions.snippet_chars > live.get("permissions", {}).get("snippet_chars", 2000)):
                    raise PermissionError("候选许可不能扩大正式库许可")
                targets = (key,)
            else:
                if _active_digest(self.root, db) != digest:
                    raise GenerationConflict("活动标准库已变化，请刷新目录")
                prior = _effective_policy(live, version) or {}
                targets = (document_id, key) if version else (document_id,)
            value = {**prior, "permissions": body.permissions.model_dump(), "deleted": body.deleted}
            if body.status is not None:
                value["status"] = body.status.model_dump(mode="json")
            db.executemany("INSERT OR REPLACE INTO policies VALUES (?,?)", [(target, canonical_json(value)) for target in targets])
            db.execute("""CREATE TABLE IF NOT EXISTS library_events (id INTEGER PRIMARY KEY, actor TEXT NOT NULL,
                action TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)""")
            action = "corpus_candidate_policy" if corpus_digest is not None else "policy"
            db.execute("INSERT INTO library_events(actor,action,payload,created_at) VALUES (?,?,?,?)", (
                self.owner, action, canonical_json({"document_id": document_id, "corpus_digest": digest, **value}), now_iso(),
            ))
            return {"document_id": document_id, "deleted": body.deleted}

        return self.store.mutate(key, payload, change)

    def corpus_policy(self, document_id, digest, *, db):
        return _effective_policy(*_policy_rows(db, document_id, digest))

    @staticmethod
    def corpus_access(doc, purpose, *, db, digest):
        policy = _effective_policy(*_policy_rows(db, doc["document_id"], digest)) or {}
        permissions = policy.get("permissions", {})
        if policy.get("deleted") or not permissions.get("store_full_text") or not permissions.get(purpose):
            return None
        status = {"status": "unknown", "status_source": None, "status_checked_on": None, **policy.get("status", {})}
        limit = permissions.get("snippet_chars", 2000) if purpose in {"external_model", "snippets"} else None
        return {"status": status, "snippet_chars": limit, "model_excerpt": purpose == "external_model"}

    def grant(self, reference):
        self._grant_many([reference])

    def _grant_many(self, references):
        if references:
            with self.store.connect() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS library_grants (owner TEXT NOT NULL, reference_hash TEXT NOT NULL,
                    PRIMARY KEY(owner, reference_hash))""")
                db.executemany("INSERT OR IGNORE INTO library_grants VALUES (?,?)", [
                    (self.owner, canonical_json_hash(reference.model_dump())) for reference in references
                ])

    def check_grant(self, reference):
        if not is_corpus_reference(reference) or reference.scope != self.scope or reference.owner:
            raise PermissionError("证据不属于公共标准库")
        with self.store.connect(readonly=True) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_grants'").fetchone()
            if not table or not db.execute("SELECT 1 FROM library_grants WHERE owner=? AND reference_hash=?", (
                self.owner, canonical_json_hash(reference.model_dump()),
            )).fetchone():
                raise PermissionError("请先检索取得证据引用")

    def search(self, request, *, purpose="external_model", diagnostics=None, **options):
        with self.store.connect(readonly=True) as db:
            generation, results = search_corpus(self.root, request, self._authorize(db, purpose), diagnostics=diagnostics, **options)
        self._grant_many([LibraryReference.model_validate(item["reference"]) for item in results if item.get("reference")])
        return generation, results

    def _authorize(self, db, purpose):
        return lambda doc, digest: self.corpus_access(doc, purpose, db=db, digest=digest)

    def read(self, reference, *, purpose="external_model", include=(), image_key=None):
        from app.ndt.kb.corpus_related import read_corpus_related

        if purpose == "external_model" and (include or image_key is not None):
            raise PermissionError("智能体仅可读取检索片段")
        self.check_grant(reference)
        with self.store.connect(readonly=True) as db:
            authorize = self._authorize(db, purpose)
            if include:
                related = read_corpus_related(self.root, reference, authorize, kinds=include)
                result = related.pop("evidence")
                result["related"] = related
            else:
                result = read_corpus(self.root, reference, authorize)
        pagination = result["pagination"]
        followups = [pagination[key] for key in ("previous_reference", "next_reference") if pagination.get(key)]
        followups.extend(item["reference"] for item in result.get("related", {}).get("context", []))
        self._grant_many([LibraryReference.model_validate(item) for item in followups])
        if image_key is not None:
            _, result["selected_image"] = self.image(reference, image_key, purpose=purpose)
        return result

    def image(self, reference, image_key, *, purpose="display"):
        from app.ndt.kb.corpus_related import read_corpus_image

        if purpose == "external_model":
            raise PermissionError("智能体仅可读取检索片段")
        self.check_grant(reference)
        with self.store.connect(readonly=True) as db:
            return read_corpus_image(self.root, reference, self._authorize(db, purpose), image_key=image_key)
