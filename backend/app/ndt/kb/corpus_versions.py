"""Administration and publication of verified portable standards snapshots."""

import os
import sqlite3
from pathlib import Path

from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.corpus_import import DATABASE_NAME, MANIFEST_NAME, REQUIRES_ACTIVATION, SHA256, _filesystem_path
from app.ndt.kb.corpus_retrieval import CORPUS_ENV, _catalog, _signature, _staged_database, _staged_files, _verify_file
from deerflow.knowledge.generations import GenerationConflict, KnowledgeGenerations
from deerflow.utils.time import now_iso


def _tables(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='corpus_publication'").fetchone() is not None


def _initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS corpus_versions (
        digest TEXT PRIMARY KEY, base_digest TEXT, preview_sha256 TEXT, policy_sha256 TEXT,
        index_sha256 TEXT, keyword_only INTEGER NOT NULL, accepted_at TEXT, activated_at TEXT,
        live_index_sha256 TEXT, live_keyword_only INTEGER NOT NULL DEFAULT 0
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS corpus_publication (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), digest TEXT REFERENCES corpus_versions(digest),
        initially_empty INTEGER NOT NULL DEFAULT 0
    )""")


def _environment_digest():
    digest = os.environ.get(CORPUS_ENV, "").strip().lower()
    if digest and not SHA256.fullmatch(digest):
        raise ValueError("配置的标准库摘要无效")
    return digest or None


def _active(db):
    if not _tables(db):
        return False, None
    pointer = db.execute("SELECT digest FROM corpus_publication WHERE singleton=1").fetchone()
    if pointer is None:
        return False, None
    if pointer["digest"] is None:
        return True, None
    active = db.execute("SELECT * FROM corpus_versions WHERE digest=? AND activated_at IS NOT NULL", (pointer["digest"],)).fetchone()
    if active is None:
        raise ValueError("标准规程发布记录不一致")
    return True, active


def _version(row):
    return {**dict(row), "keyword_only": bool(row["keyword_only"]), "live_keyword_only": bool(row["live_keyword_only"])}


def _live_version(row):
    return {**_version(row), "keyword_only": bool(row["live_keyword_only"]), "index_sha256": row["live_index_sha256"]}


def _legacy_selection(root: Path, db=None):
    digest = _environment_digest()
    if digest is None:
        return None
    try:
        receipt, _, _ = _staged_files(root, digest)
    except FileNotFoundError:
        return None
    # A new candidate becomes visible together with its activation requirement.
    if REQUIRES_ACTIVATION in receipt:
        return None
    if db is not None:
        # Older drafts may already have digest-scoped policies or acceptance records.
        draft = db.execute("SELECT 1 FROM policies WHERE resource_id GLOB ? LIMIT 1", (f"corpus:{digest}:*",)).fetchone()
        pending = _tables(db) and db.execute(
            "SELECT 1 FROM corpus_versions WHERE digest=? AND activated_at IS NULL", (digest,),
        ).fetchone()
        if draft or pending:
            return None
    return digest


def _active_digest(root: Path, db):
    managed, active = _active(db)
    return active["digest"] if active else None if managed else _legacy_selection(root, db)


def _was_published(root: Path, db, digest):
    managed, _ = _active(db)
    if managed:
        return db.execute("SELECT 1 FROM corpus_versions WHERE digest=? AND activated_at IS NOT NULL", (digest,)).fetchone() is not None
    return _legacy_selection(root, db) == digest


def select_corpus(root: Path, *, historical_digest: str | None = None) -> dict | None:
    """Select the current snapshot, or an exact snapshot known to have been active."""
    directory = _filesystem_path(root) / "generations"
    if (directory / "catalog.sqlite3").is_file():
        with KnowledgeGenerations(directory).connect(readonly=True) as db:
            managed, active = _active(db)
            if managed:
                if historical_digest is None:
                    return _live_version(active) if active else None
                row = db.execute("SELECT * FROM corpus_versions WHERE digest=? AND activated_at IS NOT NULL",
                                 (historical_digest,)).fetchone()
                return _live_version(row) if row else None
            digest = _legacy_selection(root, db)
    else:
        digest = _legacy_selection(root)
    if digest and (historical_digest is None or historical_digest == digest):
        return {"digest": digest, "keyword_only": False, "index_sha256": None}
    return None


def version_state(library) -> dict:
    _public(library)
    with library.store.connect(readonly=True) as db:
        # Keep revision and pointer in one read snapshot. Never hold it across file verification.
        db.execute("BEGIN")
        revision = db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()[0]
        managed, active = _active(db)
        versions = [_version(row) for row in db.execute(
            "SELECT * FROM corpus_versions ORDER BY coalesce(accepted_at,activated_at) DESC,digest"
        )] if _tables(db) else []
        active_digest = active["digest"] if active else None if managed else _legacy_selection(library.root, db)
        empty = managed and bool(db.execute("SELECT initially_empty FROM corpus_publication WHERE singleton=1").fetchone()[0])
    folder = _filesystem_path(library.root) / "corpora"
    staged = sorted(path.name for path in folder.iterdir()
                    if SHA256.fullmatch(path.name) and (path / MANIFEST_NAME).is_file()) if folder.is_dir() else []
    return {"revision": revision, "active_digest": active_digest, "managed": managed,
            "versions": versions, "staged": staged, "can_rollback_to_empty": bool(active and empty)}


def _public(library):
    if library.scope != "public":
        raise PermissionError("标准规程版本管理仅适用于公共库")


def _inspect(library, digest, *, require_authorized):
    with _staged_database(library.root, digest) as (_, db):
        catalog = _catalog(db)
        body_ids = {row[0] for row in db.execute(
            "SELECT DISTINCT standard_id FROM records WHERE dataset_id='published' AND kind='clause'"
        )}
        effective_policies = {}
        allowed = 0
        with library.store.connect(readonly=True) as policies:
            policies.execute("BEGIN")
            for standard_id, doc in catalog.items():
                effective_policies[doc["document_id"]] = library.corpus_policy(doc["document_id"], digest, db=policies)
                if standard_id in body_ids and library.corpus_access(doc, "external_model", db=policies, digest=digest):
                    allowed += 1
        if require_authorized and not allowed:
            raise PermissionError("候选库没有获准用于智能体的发布条款")
        if not body_ids:
            raise ValueError("标准规程版本缺少发布正文")
        path = _filesystem_path(library.root) / "corpora" / digest / DATABASE_NAME
        signatures = _signature(path), _signature(path.with_name(MANIFEST_NAME))
        return path, signatures, canonical_json_hash(effective_policies), allowed


def _start(library, key, payload):
    _public(library)
    operation_key = "corpus:" + key
    return operation_key, library.store.mutation_receipt(operation_key, payload)


def _state_at(library, expected_version):
    state = version_state(library)
    if state["revision"] != expected_version:
        raise GenerationConflict("标准规程目录已变更，请重新预览")
    return state


def _require_unchanged(path, signatures, root, digest, index_sha):
    from app.ndt.kb.corpus_ranking import _SIDECAR, read_vector_pin

    if (_signature(path), _signature(path.with_name(MANIFEST_NAME))) != signatures:
        raise GenerationConflict("候选源文件或索引在核验后发生变化")
    if index_sha:
        if read_vector_pin(root, digest) != index_sha:
            raise GenerationConflict("候选源文件或索引在核验后发生变化")
        index = path.with_name(_SIDECAR)
        _verify_file(index, index_sha, _signature(index))


def accept_candidate(library, candidate_digest: str, *, expected_version: int, preview_sha256: str,
                     keyword_only: bool = False, key: str) -> dict:
    from app.ndt.kb.corpus_diff import diff_corpora
    from app.ndt.kb.corpus_ranking import verify_corpus_vectors

    payload = {"operation": "corpus_accept", "expected_version": expected_version, "digest": candidate_digest,
               "preview_sha256": preview_sha256, "keyword_only": keyword_only}
    operation_key, previous = _start(library, key, payload)
    if previous is not None:
        return previous
    state = _state_at(library, expected_version)
    base = state["active_digest"]
    if candidate_digest == base or any(row["digest"] == candidate_digest and row["activated_at"] for row in state["versions"]):
        raise GenerationConflict("已发布版本须使用回退操作")
    preview = diff_corpora(library.root, base, candidate_digest)
    if preview["preview_id"] != preview_sha256:
        raise GenerationConflict("预览与当前活动基线或候选包不一致")
    path, signature, policy_sha, allowed = _inspect(library, candidate_digest, require_authorized=True)
    index = None if keyword_only else verify_corpus_vectors(library, digest=candidate_digest)
    index_sha = index["index_sha256"] if index else None

    def commit(db):
        _require_unchanged(path, signature, library.root, candidate_digest, index_sha)
        _initialize(db)
        if not state["managed"] and base:
            # Freeze the preexisting environment selection without switching it.
            db.execute("INSERT INTO corpus_versions(digest,keyword_only,activated_at) VALUES (?,0,?) "
                       "ON CONFLICT(digest) DO UPDATE SET activated_at=coalesce(activated_at,excluded.activated_at)",
                       (base, now_iso()))
            db.execute("INSERT INTO corpus_publication(singleton,digest) VALUES (1,?)", (base,))
        db.execute("""
            INSERT INTO corpus_versions (digest,base_digest,preview_sha256,policy_sha256,index_sha256,keyword_only,accepted_at)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(digest) DO UPDATE SET base_digest=excluded.base_digest, preview_sha256=excluded.preview_sha256,
                policy_sha256=excluded.policy_sha256, index_sha256=excluded.index_sha256,
                keyword_only=excluded.keyword_only, accepted_at=excluded.accepted_at
        """, (candidate_digest, base, preview_sha256, policy_sha, index_sha, int(keyword_only), now_iso()))
        return {"digest": candidate_digest, "status": "accepted", "active_digest": base, "index_sha256": index_sha,
                "keyword_only": keyword_only, "authorized_standards": allowed, "preview_sha256": preview_sha256}

    return library.store.mutate(operation_key, payload, commit)


def switch_version(library, candidate_digest: str | None, *, expected_version: int, key: str, rollback: bool = False) -> dict:
    from app.ndt.kb.corpus_ranking import verify_corpus_vectors

    payload = {"operation": "corpus_rollback" if rollback else "corpus_activate",
               "expected_version": expected_version, "digest": candidate_digest}
    operation_key, previous = _start(library, key, payload)
    if previous is not None:
        return previous
    state = _state_at(library, expected_version)
    base = state["active_digest"]
    if candidate_digest is None:
        if not rollback or not state["can_rollback_to_empty"]:
            raise PermissionError("只有从空库启用过的标准规程库可以回退到空库")
        def empty(db):
            db.execute("UPDATE corpus_publication SET digest=NULL WHERE singleton=1")
            return {"active_digest": None, "previous_digest": base, "status": "rolled_back", "retrieval_mode": "disabled"}
        return library.store.mutate(operation_key, payload, empty)
    if rollback and candidate_digest == base:
        raise GenerationConflict("标准规程版本已启用")
    target = next((row for row in state["versions"] if row["digest"] == candidate_digest), None)
    if not target or (rollback and not target["activated_at"]) or (not rollback and not target["accepted_at"]):
        raise PermissionError("只能启用已验收候选或回退到已启用过的版本")
    if not rollback:
        if target["activated_at"]:
            raise GenerationConflict("已发布版本须使用回退操作")
        if target["base_digest"] != base:
            raise GenerationConflict("验收基线已变化，请重新预览和验收")
    path, signature, policy_sha, _ = _inspect(library, candidate_digest, require_authorized=not rollback)
    index_sha = None
    keyword_only = target["live_keyword_only"] if rollback else target["keyword_only"]
    mode = "keyword" if keyword_only else "hybrid_if_permitted"
    index_validation = None
    if not rollback:
        if target["policy_sha256"] != policy_sha:
            raise GenerationConflict("验收后标准授权已变化，请重新验收")
        if not target["keyword_only"]:
            index_sha = target["index_sha256"]
            verify_corpus_vectors(library, digest=candidate_digest, expected_sha256=index_sha)
    elif target["live_index_sha256"]:
        try:
            verify_corpus_vectors(library, digest=candidate_digest, expected_sha256=target["live_index_sha256"])
            index_validation = "verified"
        except (OSError, ValueError, sqlite3.Error):
            index_validation = "requires_recheck"
    elif not keyword_only:
        mode = "legacy"

    def commit(db):
        _require_unchanged(path, signature, library.root, candidate_digest, index_sha)
        if not rollback:
            db.execute("""
                UPDATE corpus_versions SET activated_at=coalesce(activated_at,?),
                    live_index_sha256=index_sha256, live_keyword_only=keyword_only WHERE digest=?
            """, (now_iso(), candidate_digest))
        db.execute("INSERT INTO corpus_publication(singleton,digest,initially_empty) VALUES (1,?,?) "
                   "ON CONFLICT(singleton) DO UPDATE SET digest=excluded.digest", (candidate_digest, int(base is None)))
        return {"active_digest": candidate_digest, "previous_digest": base,
                "status": "rolled_back" if rollback else "activated", "retrieval_mode": mode,
                "index_validation": index_validation}

    return library.store.mutate(operation_key, payload, commit)
